"""Cross-engine adaptive AI chunking, silence-aware FFmpeg slicing, and EditDocument stitching.

Protects ALL transcription engines (not only MOSS Pro) against upstream duration/timeout/payload limits:
- moss-pro          : Nonoka slices at 60m -> MOSI server times out ~14m on dense collabs & caps output at 16k tokens.
                      Safe auto chunk ceiling: 20 min.
- mai2              : Nonoka slices at 119m base64 JSON -> OpenRouter/Vercel hit HTTP 413 / 504 on >30m payloads.
                      Safe auto chunk ceiling: 25 min.
- scribe            : Nonoka uploads entire file as 16kHz FLAC over a single sync HTTP POST (1800s timeout).
                      Safe auto chunk ceiling: 30 min.
- moss-local        : Local MOSS 0.9B has no CallCache; chunking adds per-chunk checkpoints & bounds memory.
                      Safe auto chunk ceiling: 30 min.
- gemini-transcribe : Internally windows at 9m; 45m outer chunks provide LLM-correction checkpoints on long streams.
- finesub / CLI     : Local Whisper chunks internally; 60m outer chunks protect 2-6h streams against late-stage loss.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..adapters.nonoka_library import probe_media_info
from ..system.process import hidden_subprocess_kwargs

_NUM_PATTERN = r"[-+]?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?"
_SILENCE_START_RE = re.compile(rf"silence_start:\s*({_NUM_PATTERN})")
_SILENCE_END_RE = re.compile(rf"silence_end:\s*({_NUM_PATTERN})\s*\|\s*silence_duration:\s*({_NUM_PATTERN})")
_MEAN_VOL_RE = re.compile(r"mean_volume:\s*(-?[0-9.]+)\s*dB")
_MAX_VOL_RE = re.compile(r"max_volume:\s*(-?[0-9.]+)\s*dB")
_CHUNK_PREFIX_RE = re.compile(r"^((?:c\d+_)+)")
_CHUNK_MAIN_RE = re.compile(r"^(?:c\d+_)+main$")
MAX_RESCUE_ROUNDS = 4


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default

ENGINE_LIMIT_PROFILES: dict[str, dict[str, Any]] = {
    "moss-pro": {
        "label": "MOSS Pro（云端 API）",
        "recommended_chunk_minutes": 20,
        "paid_cloud": True,
        "risk_note": "云端单任务约 14 分钟服务端超时且输出上限 16K token；自动按 20 分钟分段可规避 14001 超时。",
    },
    "mai2": {
        "label": "MAI-Transcribe-2.5（云端 API）",
        "recommended_chunk_minutes": 25,
        "paid_cloud": True,
        "risk_note": "经 Vercel/OpenRouter 网关传输 base64 JSON 音频，超过 30 分钟易触发 HTTP 413/504；自动按 25 分钟分段。",
    },
    "scribe": {
        "label": "ElevenLabs Scribe v3（云端 API）",
        "recommended_chunk_minutes": 30,
        "paid_cloud": True,
        "risk_note": "单次同步上传整段 FLAC 音频，长视频易受代理断连影响；自动按 30 分钟分段支持分片断点续传。",
    },
    "moss-local": {
        "label": "MOSS Local 0.9B（本机）",
        "recommended_chunk_minutes": 30,
        "paid_cloud": False,
        "risk_note": "本机 MOSS 不保留中间转写缓存，超过 30 分钟自动分段可保留已完成分片并降低显存/内存峰值。",
    },
    "gemini-transcribe": {
        "label": "Gemini 3.5 Transcribe（云端 API）",
        "recommended_chunk_minutes": 45,
        "paid_cloud": False,
        "risk_note": "内置 9 分钟窗口自切片；超过 45 分钟长直播分段可为后续翻译与校对阶段提供分片断点保护。",
    },
    "finesub": {
        "label": "FineSub 本地 Whisper 工程",
        "recommended_chunk_minutes": 60,
        "paid_cloud": False,
        "risk_note": "常规视频整段听译以保持全局说话人一致；超过 60 分钟超长直播自动分段以防中途中断从头重跑。",
    },
    "finesub-cli": {
        "label": "独立 FineSub CLI",
        "recommended_chunk_minutes": 60,
        "paid_cloud": False,
        "risk_note": "超过 60 分钟超长直播自动按独立子目录分段处理，避免输出目录冲突并支持分片断点续跑。",
    },
}


def resolve_effective_engine_key(engine_backend: str, transcription_engine: str | None) -> str:
    """Normalize backend + transcription engine selection into an ENGINE_LIMIT_PROFILES key."""
    if (engine_backend or "").strip().lower() == "finesub":
        return "finesub-cli"
    eng = (transcription_engine or "").strip().lower()
    if eng in ENGINE_LIMIT_PROFILES:
        return eng
    if eng == "gemini-35t":
        return "gemini-transcribe"
    if not eng:
        return "finesub"
    return eng


def resolve_chunk_policy(
    ai_cfg: Mapping[str, Any] | None,
    *,
    engine_backend: str = "nonoka",
    transcription_engine: str | None = None,
) -> dict[str, Any]:
    """Return `{mode, chunk_minutes, engine_key, recommended_minutes, profile}`."""
    cfg = ai_cfg if isinstance(ai_cfg, Mapping) else {}
    engine_key = resolve_effective_engine_key(engine_backend, transcription_engine or str(cfg.get("transcription_engine") or ""))
    profile = ENGINE_LIMIT_PROFILES.get(
        engine_key,
        {
            "label": engine_key or "默认引擎",
            "recommended_chunk_minutes": 30,
            "paid_cloud": False,
            "risk_note": "未知转写引擎默认按 30 分钟分段保护。",
        },
    )
    recommended = int(profile["recommended_chunk_minutes"])
    mode = str(cfg.get("chunk_mode") or "auto").strip().lower()
    if mode not in {"auto", "custom", "off"}:
        mode = "auto"

    if mode == "off":
        effective_min = 0
    elif mode == "custom":
        raw_val = cfg.get("chunk_minutes")
        if raw_val is None or raw_val == "":
            raw_min = recommended
        else:
            try:
                raw_min = int(raw_val)
            except (TypeError, ValueError):
                raw_min = recommended
        effective_min = 0 if raw_min <= 0 else max(5, min(180, raw_min))
    else:
        effective_min = recommended

    return {
        "mode": mode,
        "chunk_minutes": effective_min,
        "engine_key": engine_key,
        "recommended_minutes": recommended,
        "profile": profile,
    }


def detect_silence_midpoint(
    media_path: Path,
    *,
    center_sec: float,
    search_radius_sec: float = 35.0,
    ffmpeg_bin: str = "ffmpeg",
    min_silence_sec: float = 0.35,
    noise_db: int = -35,
) -> float | None:
    """Find the midpoint of the longest quiet pause within `[center - radius, center + radius]`."""
    win_start = max(0.0, center_sec - search_radius_sec)
    win_dur = max(2.0, (center_sec + search_radius_sec) - win_start)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-ss",
        f"{win_start:.3f}",
        "-t",
        f"{win_dur:.3f}",
        "-i",
        str(media_path),
        "-vn",
        "-af",
        f"silencedetect=noise={noise_db}dB:d={min_silence_sec}",
        "-f",
        "null",
        "-",
    ]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None

    best_mid: float | None = None
    best_score = -1.0
    last_start: float | None = None
    for line in (completed.stderr or "").splitlines():
        m_start = _SILENCE_START_RE.search(line)
        if m_start:
            try:
                val_s = float(m_start.group(1))
                last_start = max(0.0, val_s) if math.isfinite(val_s) else None
            except ValueError:
                last_start = None
            continue
        m_end = _SILENCE_END_RE.search(line)
        if m_end:
            try:
                end_rel = float(m_end.group(1))
                dur = float(m_end.group(2))
            except ValueError:
                last_start = None
                continue
            if not (math.isfinite(end_rel) and math.isfinite(dur)) or dur <= 0.0:
                last_start = None
                continue
            start_rel = last_start if last_start is not None else max(0.0, end_rel - dur)
            last_start = None
            mid_abs = win_start + (start_rel + end_rel) / 2.0
            # Prefer longer pauses close to the nominal split point
            dist_penalty = abs(mid_abs - center_sec) / max(1.0, search_radius_sec) * 0.25
            score = min(dur, 3.0) - dist_penalty
            if score > best_score:
                best_score = score
                best_mid = round(mid_abs, 3)
    return best_mid


def plan_chunk_spans(
    total_duration_sec: float,
    chunk_minutes: int,
    *,
    media_path: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
    use_silence_snap: bool = True,
) -> list[tuple[float, float]]:
    """Split `[0, total_duration_sec]` into balanced spans, each safely <= `chunk_minutes * 1.12`.

    Returns a single span `[(0.0, total_duration_sec)]` when chunking is disabled or unnecessary.
    """
    total = max(0.0, float(total_duration_sec or 0.0))
    if chunk_minutes <= 0 or total <= 0.0:
        return [(0.0, total)] if total > 0.0 else []

    target_sec = float(chunk_minutes) * 60.0
    # 12% slack avoids creating tiny awkward tail chunks (e.g. a 22m video with 20m target stays 1 chunk)
    max_single_sec = target_sec * 1.12
    if total <= max_single_sec:
        return [(0.0, round(total, 3))]

    n_chunks = max(2, math.ceil(total / max_single_sec))
    ideal_len = total / n_chunks
    search_radius = min(35.0, ideal_len * 0.12)

    cuts: list[float] = [0.0]
    for idx in range(1, n_chunks):
        nominal = idx * ideal_len
        chosen = nominal
        if use_silence_snap and media_path is not None and media_path.is_file():
            snapped = detect_silence_midpoint(
                media_path,
                center_sec=nominal,
                search_radius_sec=search_radius,
                ffmpeg_bin=ffmpeg_bin,
            )
            if snapped is not None:
                prev_cut = cuts[-1]
                # Ensure snapped cut keeps current chunk within safe bounds and leaves room for remaining chunks
                if (snapped - prev_cut) >= 60.0 and (snapped - prev_cut) <= target_sec * 1.15 and (total - snapped) >= 60.0:
                    chosen = snapped
        cuts.append(round(chosen, 3))
    cuts.append(round(total, 3))

    spans: list[tuple[float, float]] = []
    for i in range(len(cuts) - 1):
        a, b = cuts[i], cuts[i + 1]
        if b > a + 0.5:
            spans.append((a, b))
    return spans


def extract_ai_chunk(
    source_media: Path,
    dest_dir: Path,
    *,
    start_sec: float,
    end_sec: float,
    correction_media: str = "audio",
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> tuple[Path, float]:
    """Extract a sample-accurate chunk for AI transcription/correction.

    - For `correction_media != "video"` (default `"audio"` / `"text"`): extracts lossless `.flac`
      (zero AAC/MP3 priming delay, preserves full fidelity for vocal separation & voiceprints).
    - For `correction_media == "video"`: extracts fast re-encoded `.mp4` so keyframes & audio stay
      sample-aligned with `start_sec`.

    Returns `(chunk_media_path, actual_duration_sec)`.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    dur = max(0.5, end_sec - start_sec)
    needs_video = (correction_media or "audio").strip().lower() == "video"

    if needs_video:
        out_path = dest_dir / "chunk.mp4"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            str(source_media),
            "-t",
            f"{dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(out_path),
        ]
    else:
        out_path = dest_dir / "chunk.flac"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            str(source_media),
            "-t",
            f"{dur:.3f}",
            "-vn",
            "-c:a",
            "flac",
            str(out_path),
        ]

    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg 切片提取失败（exit {completed.returncode}）：{(completed.stderr or '').strip()[-600:]}")

    probed_dur, _, _ = probe_media_info(out_path, ffprobe_bin=ffprobe_bin)
    return out_path, probed_dur if probed_dur > 0 else dur


def make_chunk_media_id(base_video_id: str, chunk_index: int, sig: str) -> str:
    """Create a deterministic Nonoka-compatible `loc_<12hex>` ID for one AI chunk."""
    digest = hashlib.sha256(f"{base_video_id}:{chunk_index}:{sig}".encode("utf-8")).hexdigest()[:12]
    return f"loc_{digest}"


def _shift_segments(segments: Sequence[Mapping[str, Any]], offset_sec: float, max_end: float | None = None) -> list[dict[str, Any]]:
    shifted: list[dict[str, Any]] = []
    for seg in segments:
        if not isinstance(seg, Mapping):
            continue
        raw_t0 = _safe_float(seg.get("t0", 0.0), float("nan"))
        raw_t1 = _safe_float(seg.get("t1", raw_t0), float("nan"))
        if not (math.isfinite(raw_t0) and math.isfinite(raw_t1)):
            continue
        item = copy.deepcopy(dict(seg))
        t0 = max(0.0, raw_t0 + offset_sec)
        t1 = max(t0, raw_t1 + offset_sec)
        if max_end is not None and max_end > 0:
            t0 = min(t0, max_end)
            t1 = min(t1, max_end)
        if t1 <= t0 + 1e-4:
            continue
        item["t0"] = round(t0, 3)
        item["t1"] = round(t1, 3)
        shifted.append(item)
    return shifted


def _merge_styles_text(style_blocks: Sequence[str]) -> str:
    header_lines: list[str] = []
    seen_styles: set[str] = set()
    style_lines: list[str] = []
    for block in style_blocks:
        for raw_ln in str(block or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if ln.startswith("Style:"):
                sname = ln.split(":", 1)[1].split(",", 1)[0].strip()
                if sname and sname not in seen_styles:
                    seen_styles.add(sname)
                    style_lines.append(ln)
            elif not header_lines or ln not in header_lines:
                if ln.startswith("[V4+ Styles]") or ln.startswith("Format:"):
                    if ln not in header_lines:
                        header_lines.append(ln)
    if not style_lines:
        return ""
    return "\n".join([*header_lines, *style_lines]) + "\n"


def stitch_chunk_documents(
    chunk_docs: Sequence[tuple[float, float, Mapping[str, Any]]],
    *,
    video_id: str,
    title: str = "",
    preserve_chunk_main_tracks: bool = False,
) -> dict[str, Any]:
    """Merge per-chunk Nonoka EditDocuments `(start_sec, end_sec, doc)` into one full-timeline EditDocument.

    - Preserves exact timestamps by offsetting each chunk by its `start_sec`.
    - Keeps guest tracks from different chunks namespaced (`c0_<id>`, `c1_<id>`) so unrelated speakers
      who happened to share `S1` in different chunks are never mixed onto one track.
    - When `preserve_chunk_main_tracks=True` (multi-speaker collab with voiceprint bank), each chunk's
      main lane is also exposed as a track `c{i}_main` so Stage 3 voiceprint matching can identify the
      exact VTB in every chunk and consolidate same-VTB tracks cleanly.
    """
    if not chunk_docs:
        return {
            "schema": 1,
            "rev": 0,
            "video_id": video_id,
            "title": title,
            "subtitles": [],
            "track_meta": {
                "name": "主说话人",
                "ja": {"hidden": False, "style": "origin"},
                "zh": {"hidden": False, "style": "cn"},
            },
            "tracks": [],
            "effects": [],
            "styles": "",
        }

    any_guest_tracks = any(
        any(not str(t.get("id") or "").startswith("ocr") and bool(t.get("segs")) for t in (doc.get("tracks") or []))
        for _s, _e, doc in chunk_docs
    )
    split_main_tracks = bool(preserve_chunk_main_tracks and any_guest_tracks and len(chunk_docs) > 1)

    first_doc = chunk_docs[0][2]
    base_meta = copy.deepcopy(first_doc.get("track_meta") or {})
    if not base_meta:
        base_meta = {
            "name": "主说话人",
            "ja": {"hidden": False, "style": "origin"},
            "zh": {"hidden": False, "style": "cn"},
        }

    merged_subtitles: list[dict[str, Any]] = []
    merged_tracks: list[dict[str, Any]] = []
    ocr_tracks_by_id: dict[str, dict[str, Any]] = {}
    merged_effects: list[dict[str, Any]] = []
    style_blocks: list[str] = []

    for idx, (start_sec, end_sec, doc) in enumerate(chunk_docs):
        max_end = end_sec + 1.0 if end_sec > start_sec else None
        style_blocks.append(str(doc.get("styles") or ""))

        shifted_subs = _shift_segments(doc.get("subtitles") or [], start_sec, max_end=max_end)
        if split_main_tracks:
            if shifted_subs:
                doc_meta = doc.get("track_meta") or {}
                merged_tracks.append(
                    {
                        "id": f"c{idx}_main",
                        "name": str(doc_meta.get("name") or f"分片{idx + 1}主说话人"),
                        "zh": copy.deepcopy(doc_meta.get("zh") or {"hidden": False, "style": "Main_CN"}),
                        "ja": copy.deepcopy(doc_meta.get("ja") or {"hidden": False, "style": "Main_JP"}),
                        "segs": shifted_subs,
                        "_chunk_main": True,
                    }
                )
        else:
            merged_subtitles.extend(shifted_subs)

        for t_idx, track in enumerate(doc.get("tracks") or []):
            tid = str(track.get("id") or f"t{t_idx}")
            shifted_segs = _shift_segments(track.get("segs") or [], start_sec, max_end=max_end)
            if not shifted_segs:
                continue
            if tid.startswith("ocr"):
                if tid not in ocr_tracks_by_id:
                    t_copy = copy.deepcopy(dict(track))
                    t_copy["segs"] = shifted_segs
                    ocr_tracks_by_id[tid] = t_copy
                else:
                    ocr_tracks_by_id[tid]["segs"].extend(shifted_segs)
            else:
                t_copy = copy.deepcopy(dict(track))
                t_copy["id"] = f"c{idx}_{tid}"
                t_copy["segs"] = shifted_segs
                merged_tracks.append(t_copy)

        for eff in doc.get("effects") or []:
            if not isinstance(eff, Mapping):
                continue
            e_copy = copy.deepcopy(dict(eff))
            if "t0" in e_copy:
                e_t0 = _safe_float(e_copy["t0"], float("nan"))
                if not math.isfinite(e_t0):
                    continue
                e_copy["t0"] = round(max(0.0, e_t0 + start_sec), 3)
            if "t1" in e_copy:
                e_t1 = _safe_float(e_copy["t1"], float("nan"))
                if not math.isfinite(e_t1):
                    continue
                e_copy["t1"] = round(max(_safe_float(e_copy.get("t0", 0.0)), e_t1 + start_sec), 3)
            merged_effects.append(e_copy)

    merged_subtitles.sort(key=lambda s: (_safe_float(s.get("t0", 0.0)), _safe_float(s.get("t1", 0.0))))
    for ocr_t in ocr_tracks_by_id.values():
        ocr_t["segs"].sort(key=lambda s: (_safe_float(s.get("t0", 0.0)), _safe_float(s.get("t1", 0.0))))
        merged_tracks.append(ocr_t)

    return {
        "schema": int(first_doc.get("schema") or 1),
        "rev": 0,
        "video_id": video_id,
        "title": title or str(first_doc.get("title") or ""),
        "subtitles": merged_subtitles,
        "track_meta": base_meta,
        "tracks": merged_tracks,
        "effects": merged_effects,
        "styles": _merge_styles_text(style_blocks),
    }


@dataclass
class ChunkQualityReport:
    """Quality inspection outcome for one transcribed chunk or single-pass document."""

    ok: bool
    reason: str = ""
    gap_type: str = ""  # "" | "empty" | "tail" | "head" | "internal"
    gap_start: float = 0.0  # chunk-relative seconds
    gap_end: float = 0.0  # chunk-relative seconds
    seg_count: int = 0
    last_t1: float = 0.0
    coverage_ratio: float = 1.0
    had_stall_warning: bool = False


def _collect_speech_intervals(doc: Mapping[str, Any]) -> list[tuple[float, float]]:
    intervals: list[tuple[float, float]] = []
    for seg in doc.get("subtitles") or []:
        if not isinstance(seg, Mapping):
            continue
        t0 = _safe_float(seg.get("t0", 0.0), float("nan"))
        t1 = _safe_float(seg.get("t1", 0.0), float("nan"))
        if math.isfinite(t0) and math.isfinite(t1) and t1 > t0 + 1e-3:
            intervals.append((max(0.0, t0), t1))
    for track in doc.get("tracks") or []:
        if not isinstance(track, Mapping):
            continue
        tid = str(track.get("id") or "")
        if tid.startswith("ocr"):
            continue
        for seg in track.get("segs") or []:
            if not isinstance(seg, Mapping):
                continue
            t0 = _safe_float(seg.get("t0", 0.0), float("nan"))
            t1 = _safe_float(seg.get("t1", 0.0), float("nan"))
            if math.isfinite(t0) and math.isfinite(t1) and t1 > t0 + 1e-3:
                intervals.append((max(0.0, t0), t1))
    intervals.sort(key=lambda iv: (iv[0], iv[1]))
    return intervals


def _is_gap_ignored(g0: float, g1: float, ignore_gaps: Sequence[Sequence[float]]) -> bool:
    span = g1 - g0
    if span <= 1e-3 or not ignore_gaps:
        return False
    for ig in ignore_gaps:
        if len(ig) < 2:
            continue
        ig0, ig1 = float(ig[0]), float(ig[1])
        ov = max(0.0, min(g1, ig1) - max(g0, ig0))
        if ov / span >= 0.70:
            return True
    return False


def inspect_chunk_quality(
    doc: Mapping[str, Any],
    chunk_dur_sec: float,
    *,
    stall_warnings: Sequence[str] = (),
    ignore_gaps: Sequence[Sequence[float]] = (),
) -> ChunkQualityReport:
    """Detect silent truncation / repetition-loop stalls (e.g. `moss-pro-stalled`) in a chunk result.

    Works identically on live responses AND previously cached `chunk_XXX/document.json` files.
    Gaps previously verified as silent or unrecoverable (`ignore_gaps`) are skipped cleanly.
    """
    dur = max(0.0, float(chunk_dur_sec or 0.0))
    intervals = _collect_speech_intervals(doc)
    seg_count = len(intervals)
    had_stall = bool(stall_warnings)

    if dur <= 0.0:
        return ChunkQualityReport(ok=True, seg_count=seg_count, had_stall_warning=had_stall)

    if seg_count == 0:
        if (had_stall or dur >= 120.0) and not _is_gap_ignored(0.0, dur, ignore_gaps):
            return ChunkQualityReport(
                ok=False,
                reason="分片未产出任何有效字幕",
                gap_type="empty",
                gap_start=0.0,
                gap_end=round(dur, 3),
                seg_count=0,
                last_t1=0.0,
                coverage_ratio=0.0,
                had_stall_warning=had_stall,
            )
        return ChunkQualityReport(ok=True, seg_count=0, coverage_ratio=0.0, had_stall_warning=had_stall)

    first_t0 = intervals[0][0]
    last_t1 = max(e for _, e in intervals)
    # Merge overlapping intervals for accurate union speech duration & internal gap detection
    merged: list[tuple[float, float]] = []
    for s, e in intervals:
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        elif e > merged[-1][1]:
            merged[-1] = (merged[-1][0], e)
    covered_sec = sum(e - s for s, e in merged)
    coverage_ratio = min(1.0, covered_sec / max(1.0, dur))
    head_gap = max(0.0, first_t0)
    tail_gap = max(0.0, dur - last_t1)

    max_int_gap = 0.0
    max_int_span = (0.0, 0.0)
    for idx in range(len(merged) - 1):
        g0 = merged[idx][1]
        g1 = merged[idx + 1][0]
        if (g1 - g0) > max_int_gap and not _is_gap_ignored(g0, g1, ignore_gaps):
            max_int_gap = g1 - g0
            max_int_span = (g0, g1)

    # 1) Explicit engine stall/output-cap warning (e.g. `moss-pro-stalled`)
    if had_stall and tail_gap >= 60.0 and not _is_gap_ignored(last_t1, dur, ignore_gaps):
        return ChunkQualityReport(
            ok=False,
            reason=f"引擎触发输出截断/复读卡死告警，仅覆盖至 {last_t1:.0f}s / {dur:.0f}s（缺失 {tail_gap:.0f}s）",
            gap_type="tail",
            gap_start=round(last_t1, 3),
            gap_end=round(dur, 3),
            seg_count=seg_count,
            last_t1=round(last_t1, 3),
            coverage_ratio=round(coverage_ratio, 4),
            had_stall_warning=True,
        )

    # 2) Severe tail blackout (catches unlogged truncation and previously cached broken chunks)
    if dur >= 240.0 and tail_gap >= 180.0 and not _is_gap_ignored(last_t1, dur, ignore_gaps):
        return ChunkQualityReport(
            ok=False,
            reason=f"分片尾部字幕大段缺失（仅覆盖至 {last_t1:.0f}s / {dur:.0f}s，尾部缺口 {tail_gap:.0f}s）",
            gap_type="tail",
            gap_start=round(last_t1, 3),
            gap_end=round(dur, 3),
            seg_count=seg_count,
            last_t1=round(last_t1, 3),
            coverage_ratio=round(coverage_ratio, 4),
            had_stall_warning=had_stall,
        )

    # 3) Large internal blackout (>=3 min continuous missing subtitles inside chunk)
    if dur >= 240.0 and max_int_gap >= 180.0:
        return ChunkQualityReport(
            ok=False,
            reason=f"分片中段字幕大段缺失（{max_int_span[0]:.0f}s–{max_int_span[1]:.0f}s 缺口 {max_int_gap:.0f}s）",
            gap_type="internal",
            gap_start=round(max_int_span[0], 3),
            gap_end=round(max_int_span[1], 3),
            seg_count=seg_count,
            last_t1=round(last_t1, 3),
            coverage_ratio=round(coverage_ratio, 4),
            had_stall_warning=had_stall,
        )

    # 4) Severe head blackout
    if dur >= 300.0 and head_gap >= 210.0 and not _is_gap_ignored(0.0, first_t0, ignore_gaps):
        return ChunkQualityReport(
            ok=False,
            reason=f"分片前段字幕大段缺失（0s–{first_t0:.0f}s 缺口 {head_gap:.0f}s）",
            gap_type="head",
            gap_start=0.0,
            gap_end=round(first_t0, 3),
            seg_count=seg_count,
            last_t1=round(last_t1, 3),
            coverage_ratio=round(coverage_ratio, 4),
            had_stall_warning=had_stall,
        )

    return ChunkQualityReport(
        ok=True,
        seg_count=seg_count,
        last_t1=round(last_t1, 3),
        coverage_ratio=round(coverage_ratio, 4),
        had_stall_warning=had_stall,
    )


def check_span_has_audio_activity(
    media_path: Path,
    start_sec: float,
    end_sec: float,
    *,
    ffmpeg_bin: str = "ffmpeg",
    min_mean_db: float = -54.0,
    min_max_db: float = -36.0,
) -> bool:
    """Verify via fast FFmpeg `volumedetect` that a missing gap actually has sound (avoid wasting API quota on dead air)."""
    dur = max(0.0, float(end_sec) - float(start_sec))
    if dur < 5.0 or not media_path.is_file():
        return False
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-ss",
        f"{max(0.0, start_sec):.3f}",
        "-t",
        f"{dur:.3f}",
        "-i",
        str(media_path),
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    probe_timeout = max(45.0, min(180.0, dur * 0.25 + 30.0))
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=probe_timeout,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        # Fail-open on timeout so real speech is never permanently marked silent
        return True
    except (OSError, subprocess.SubprocessError):
        return False

    if completed.returncode != 0:
        return False
    stderr = completed.stderr or ""
    m_mean = _MEAN_VOL_RE.search(stderr)
    m_max = _MAX_VOL_RE.search(stderr)
    if not m_mean and not m_max:
        return True
    try:
        mean_db = float(m_mean.group(1)) if m_mean else -30.0
        max_db = float(m_max.group(1)) if m_max else -10.0
    except ValueError:
        return True
    return mean_db >= min_mean_db and max_db >= min_max_db


def plan_rescue_subspans(
    chunk_start_sec: float,
    chunk_end_sec: float,
    qa: ChunkQualityReport,
    *,
    base_chunk_minutes: int = 20,
    media_path: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
    use_silence_snap: bool = True,
) -> tuple[list[tuple[float, float]], float, float]:
    """Plan shorter, poison-skipped sub-spans to recover a missing gap inside `[chunk_start_sec, chunk_end_sec]`.

    Returns `(abs_subspans, keep_before_rel, keep_after_rel)`:
    - `abs_subspans`: list of `(abs_start, abs_end)` windows on the original full media to transcribe.
    - `keep_before_rel` / `keep_after_rel`: chunk-relative bounds outside the gap whose existing segments are preserved.
    """
    chunk_dur = max(0.0, chunk_end_sec - chunk_start_sec)
    if chunk_dur < 30.0 or qa.ok:
        return [], chunk_dur, chunk_dur

    # Strictly shorter ceiling (5-8 min) so repetition/timeout loops cannot recur across long spans
    rescue_minutes = max(5, min(8, (int(base_chunk_minutes) or 20) // 2))
    poison_skip_sec = 8.0

    if qa.gap_type == "tail":
        nominal_abs = chunk_start_sec + qa.gap_start + poison_skip_sec
        if use_silence_snap and media_path is not None and media_path.is_file():
            snapped = detect_silence_midpoint(
                media_path,
                center_sec=nominal_abs,
                search_radius_sec=4.5,
                ffmpeg_bin=ffmpeg_bin,
            )
            if snapped is not None and snapped >= (chunk_start_sec + qa.gap_start + 4.0) and snapped < (chunk_end_sec - 25.0):
                nominal_abs = snapped
        r_start = min(chunk_end_sec - 20.0, max(chunk_start_sec, round(nominal_abs, 3)))
        r_end = round(chunk_end_sec, 3)
        keep_before_rel = qa.gap_start + 1.0
        keep_after_rel = chunk_dur + 10.0
    elif qa.gap_type == "head":
        r_start = round(chunk_start_sec, 3)
        r_end = round(min(chunk_end_sec, chunk_start_sec + qa.gap_end), 3)
        keep_before_rel = -1.0
        keep_after_rel = max(0.0, qa.gap_end - 1.0)
    elif qa.gap_type == "internal":
        nominal_abs = chunk_start_sec + qa.gap_start + 7.0
        gap_abs_end = min(chunk_end_sec, chunk_start_sec + qa.gap_end)
        if use_silence_snap and media_path is not None and media_path.is_file():
            snapped = detect_silence_midpoint(
                media_path,
                center_sec=nominal_abs,
                search_radius_sec=4.0,
                ffmpeg_bin=ffmpeg_bin,
            )
            if snapped is not None and snapped >= (chunk_start_sec + qa.gap_start + 3.5) and snapped < (gap_abs_end - 20.0):
                nominal_abs = snapped
        r_start = round(min(gap_abs_end - 15.0, max(chunk_start_sec, nominal_abs)), 3)
        r_end = round(gap_abs_end, 3)
        keep_before_rel = qa.gap_start + 1.0
        keep_after_rel = max(0.0, qa.gap_end - 1.0)
    else:  # "empty"
        skip0 = poison_skip_sec if (qa.had_stall_warning and chunk_dur > 60.0) else 0.0
        r_start = round(chunk_start_sec + skip0, 3)
        r_end = round(chunk_end_sec, 3)
        keep_before_rel = -1.0
        keep_after_rel = chunk_dur + 10.0

    rem = r_end - r_start
    if rem < 20.0:
        return [], keep_before_rel, keep_after_rel

    target_sec = float(rescue_minutes) * 60.0
    max_sub_sec = target_sec * 1.12
    n_sub = max(1, math.ceil(rem / max_sub_sec))
    # Never re-submit an identical un-shortened span when the whole chunk collapsed
    if n_sub == 1 and rem >= max(180.0, chunk_dur * 0.80):
        n_sub = 2

    ideal = rem / n_sub
    radius = min(25.0, ideal * 0.12)
    cuts: list[float] = [r_start]
    for idx in range(1, n_sub):
        nom = r_start + idx * ideal
        chosen = nom
        if use_silence_snap and media_path is not None and media_path.is_file():
            snapped = detect_silence_midpoint(
                media_path,
                center_sec=nom,
                search_radius_sec=radius,
                ffmpeg_bin=ffmpeg_bin,
            )
            if snapped is not None and (snapped - cuts[-1]) >= 45.0 and (r_end - snapped) >= 45.0:
                chosen = snapped
        cuts.append(round(chosen, 3))
    cuts.append(r_end)

    subspans = [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1) if cuts[i + 1] > cuts[i] + 5.0]
    return subspans, keep_before_rel, keep_after_rel


def _filter_doc_outside_gap(
    doc: Mapping[str, Any],
    *,
    keep_before_rel: float,
    keep_after_rel: float,
) -> dict[str, Any]:
    """Keep only segments strictly outside the rescued gap `[keep_before_rel, keep_after_rel]`."""

    def _keep(segs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in segs:
            if not isinstance(s, Mapping):
                continue
            t0 = _safe_float(s.get("t0", 0.0), float("nan"))
            t1 = _safe_float(s.get("t1", t0), float("nan"))
            if not (math.isfinite(t0) and math.isfinite(t1)):
                continue
            if t1 <= keep_before_rel or t0 >= keep_after_rel:
                out.append(copy.deepcopy(dict(s)))
        return out

    kept = copy.deepcopy(dict(doc))
    kept["subtitles"] = _keep(doc.get("subtitles") or [])
    new_tracks: list[dict[str, Any]] = []
    for t in doc.get("tracks") or []:
        tid = str(t.get("id") or "")
        if tid.startswith("ocr"):
            new_tracks.append(copy.deepcopy(dict(t)))
            continue
        t_copy = copy.deepcopy(dict(t))
        t_copy["segs"] = _keep(t.get("segs") or [])
        if t_copy["segs"]:
            new_tracks.append(t_copy)
    kept["tracks"] = new_tracks
    if isinstance(doc.get("effects"), list):
        kept_effects: list[dict[str, Any]] = []
        for eff in doc.get("effects") or []:
            if not isinstance(eff, Mapping):
                continue
            if "t0" in eff or "t1" in eff:
                e0 = _safe_float(eff.get("t0", 0.0), 0.0)
                e1 = _safe_float(eff.get("t1", e0), e0)
                if e1 <= keep_before_rel or e0 >= keep_after_rel:
                    kept_effects.append(copy.deepcopy(dict(eff)))
            else:
                kept_effects.append(copy.deepcopy(dict(eff)))
        kept["effects"] = kept_effects
    return kept


def merge_rescued_chunk_document(
    original_doc: Mapping[str, Any],
    rescued_parts: Sequence[tuple[float, float, Mapping[str, Any]]],
    *,
    chunk_start_sec: float,
    chunk_end_sec: float,
    keep_before_rel: float,
    keep_after_rel: float,
    video_id: str,
    title: str = "",
) -> dict[str, Any]:
    """Stitch preserved pre/post-gap segments from `original_doc` together with rescued sub-chunk docs."""
    chunk_dur = max(0.0, chunk_end_sec - chunk_start_sec)
    preserved = _filter_doc_outside_gap(
        original_doc,
        keep_before_rel=keep_before_rel,
        keep_after_rel=keep_after_rel,
    )
    parts: list[tuple[float, float, Mapping[str, Any]]] = []
    if _collect_speech_intervals(preserved) or preserved.get("tracks") or str(preserved.get("styles") or "").strip():
        parts.append((0.0, chunk_dur, preserved))
    for abs_s, abs_e, rdoc in rescued_parts:
        rel_s = max(0.0, abs_s - chunk_start_sec)
        rel_e = max(rel_s, abs_e - chunk_start_sec)
        parts.append((rel_s, rel_e, rdoc))
    if not parts:
        return copy.deepcopy(dict(original_doc))
    return stitch_chunk_documents(
        parts,
        video_id=video_id,
        title=title,
        preserve_chunk_main_tracks=True,
    )


def _cosine_vec(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if (na > 1e-12 and nb > 1e-12) else 0.0


def _avg_vecs(vecs: Sequence[Sequence[float]]) -> list[float]:
    if not vecs:
        return []
    dim = len(vecs[0])
    acc = [0.0] * dim
    for v in vecs:
        for i in range(dim):
            acc[i] += v[i]
    n = float(len(vecs))
    mean = [x / n for x in acc]
    norm = math.sqrt(sum(x * x for x in mean))
    return [x / norm for x in mean] if norm > 1e-12 else mean


def _chunk_group_prefix(track_id: str) -> str:
    m = _CHUNK_PREFIX_RE.match(track_id or "")
    return m.group(1) if m else ""


def _track_time_bounds(track: Mapping[str, Any]) -> tuple[float, float]:
    segs = track.get("segs") or []
    if not segs:
        return (0.0, 0.0)
    return (
        min(_safe_float(s.get("t0", 0.0)) for s in segs),
        max(_safe_float(s.get("t1", 0.0)) for s in segs),
    )


def _spans_overlap_sec(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _normalize_speaker_key(name: str) -> str:
    """Normalize VTuber display name (strip org brackets like 【にじさんじ】) for host comparison."""
    cleaned = re.sub(r"[【\[（(][^】\]）)]*[】\]）)]", "", name or "")
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _same_host_name(disp_name: str, host_name: str) -> bool:
    if not disp_name or not host_name:
        return False
    a = disp_name.strip().lower()
    b = host_name.strip().lower()
    if a == b:
        return True
    na = _normalize_speaker_key(disp_name)
    nb = _normalize_speaker_key(host_name)
    return bool(na and nb and na == nb)


def consolidate_chunk_tracks(
    document: Mapping[str, Any],
    *,
    track_speaker_colors: dict[str, tuple[str, str]],
    host_vtuber_name: str = "",
    track_embeddings: Mapping[str, Sequence[float]] | None = None,
    cluster_similarity_threshold: float = 0.55,
) -> tuple[dict[str, Any], dict[str, tuple[str, str]]]:
    """Consolidate per-chunk tracks after Stage 3 voiceprint matching.

    1. Tracks matched to the channel host promote cleanly into `document["subtitles"]` (primary color).
    2. Tracks matched to the same enrolled guest VTB across chunks merge into ONE continuous track (`vtb_N`).
    3. Unmatched `_chunk_main` tracks promote into `document["subtitles"]` so the host never turns gray.
    4. Unmatched chunk guest tracks (`c1_diar1..c3_diar2`) are compacted across chunks via cross-chunk
       voiceprint similarity + non-overlapping lane packing so Nonoka's timeline stays clean (typically
       2-3 continuous speaker rows instead of 8+ stacked chunk fragments).
    """
    doc = copy.deepcopy(dict(document))
    tracks = list(doc.get("tracks") or [])
    has_chunk_tracks = any(
        bool(t.get("_chunk_main")) or bool(_CHUNK_PREFIX_RE.match(str(t.get("id") or "")))
        for t in tracks
    )
    # Count how many tracks map to each matched VTB or to the channel host
    vtb_match_counts: dict[tuple[str, str], int] = {}
    has_host_match = False
    for track in tracks:
        tid = str(track.get("id") or "")
        matched = track_speaker_colors.get(tid)
        if matched is None:
            continue
        disp_name, color_hex = matched
        if _same_host_name(disp_name, host_vtuber_name):
            has_host_match = True
        else:
            vtb_match_counts[(disp_name, color_hex)] = vtb_match_counts.get((disp_name, color_hex), 0) + 1
    has_dup_vtb = any(cnt > 1 for cnt in vtb_match_counts.values())

    if not has_chunk_tracks and not has_host_match and not has_dup_vtb:
        return doc, dict(track_speaker_colors)

    subtitles = list(doc.get("subtitles") or [])
    ocr_tracks: list[dict[str, Any]] = []
    plain_nonchunk_tracks: list[dict[str, Any]] = []
    unmatched_chunk_tracks: list[dict[str, Any]] = []
    new_colors: dict[str, tuple[str, str]] = {}
    grouped_by_vtb: dict[tuple[str, str], dict[str, Any]] = {}

    # Track per-chunk prefixes where another track already matched the channel host,
    # so an unmatched `c{i}_main` from the same chunk does not mix a guest speaker into host subtitles.
    host_promoted_prefixes: set[str] = set()
    for track in tracks:
        tid = str(track.get("id") or "")
        matched = track_speaker_colors.get(tid)
        if matched is not None and _same_host_name(matched[0], host_vtuber_name):
            pfx = _chunk_group_prefix(tid)
            if pfx:
                host_promoted_prefixes.add(pfx)

    for track in tracks:
        tid = str(track.get("id") or "")
        is_chunk_main = bool(track.pop("_chunk_main", False)) or bool(_CHUNK_MAIN_RE.match(tid))
        if tid.startswith("ocr"):
            ocr_tracks.append(track)
            continue

        matched = track_speaker_colors.get(tid)
        if matched is not None:
            disp_name, color_hex = matched
            if _same_host_name(disp_name, host_vtuber_name):
                subtitles.extend(track.get("segs") or [])
                continue
            key = (disp_name, color_hex)
            if key not in grouped_by_vtb:
                safe_id = f"vtb_{len(grouped_by_vtb) + 1}" if has_chunk_tracks else (tid or f"vtb_{len(grouped_by_vtb) + 1}")
                t_copy = copy.deepcopy(track)
                t_copy["id"] = safe_id
                t_copy["name"] = disp_name
                t_copy["segs"] = list(track.get("segs") or [])
                grouped_by_vtb[key] = t_copy
                new_colors[safe_id] = (disp_name, color_hex)
            else:
                grouped_by_vtb[key]["segs"].extend(track.get("segs") or [])
        elif is_chunk_main:
            pfx = _chunk_group_prefix(tid)
            if pfx and pfx in host_promoted_prefixes:
                # Another track in this chunk already claimed the host -> keep this main lane as a guest track
                unmatched_chunk_tracks.append(track)
            else:
                # Unmatched chunk main speaker falls back to primary host lane (never degrades to guest gray)
                subtitles.extend(track.get("segs") or [])
        elif _chunk_group_prefix(tid):
            unmatched_chunk_tracks.append(track)
        else:
            plain_nonchunk_tracks.append(track)

    # Compact unmatched chunk guest tracks across chunks via voiceprint clustering + non-overlapping lane packing
    compacted_guest_tracks: list[dict[str, Any]] = []
    if unmatched_chunk_tracks:
        emb_map = track_embeddings or {}
        per_prefix_count: dict[str, int] = {}
        for t in unmatched_chunk_tracks:
            pfx = _chunk_group_prefix(str(t.get("id") or ""))
            per_prefix_count[pfx] = per_prefix_count.get(pfx, 0) + 1
        max_concurrent = max(per_prefix_count.values(), default=1)
        lane_cap = max(max_concurrent, max_concurrent + (1 if emb_map else 0))

        unmatched_chunk_tracks.sort(key=lambda t: _track_time_bounds(t)[0])
        lanes: list[dict[str, Any]] = []
        for t in unmatched_chunk_tracks:
            tid = str(t.get("id") or "")
            pfx = _chunk_group_prefix(tid)
            bounds = _track_time_bounds(t)
            t_emb = emb_map.get(tid)

            # Eligible lanes: from different chunks AND disjoint in time (< 2.0s boundary overlap)
            eligible: list[tuple[int, float]] = []
            for li, lane in enumerate(lanes):
                if pfx and pfx in lane["prefixes"]:
                    continue
                if any(_spans_overlap_sec(bounds, sp) >= 2.0 for sp in lane["spans"]):
                    continue
                sim = _cosine_vec(t_emb, _avg_vecs(lane["embeddings"])) if (t_emb and lane["embeddings"]) else -1.0
                eligible.append((li, sim))

            chosen_idx: int | None = None
            if eligible:
                # 1) Prefer strongest cross-chunk voiceprint match
                best_li, best_sim = max(eligible, key=lambda item: item[1])
                if t_emb and best_sim >= cluster_similarity_threshold:
                    chosen_idx = best_li
                elif not t_emb or len(lanes) >= lane_cap:
                    # 2) Without embeddings (or at lane cap), pack greedily into best / earliest disjoint lane
                    chosen_idx = best_li if best_sim >= 0.0 else eligible[0][0]

            if chosen_idx is None:
                t_copy = copy.deepcopy(t)
                t_copy["segs"] = list(t.get("segs") or [])
                lanes.append(
                    {
                        "track": t_copy,
                        "prefixes": {pfx} if pfx else set(),
                        "spans": [bounds],
                        "embeddings": [list(t_emb)] if t_emb else [],
                    }
                )
            else:
                lane = lanes[chosen_idx]
                lane["track"]["segs"].extend(t.get("segs") or [])
                if pfx:
                    lane["prefixes"].add(pfx)
                lane["spans"].append(bounds)
                if t_emb:
                    lane["embeddings"].append(list(t_emb))

        for gi, lane in enumerate(lanes, start=1):
            gt = lane["track"]
            gt["id"] = f"guest_{gi}"
            gt["name"] = f"联动客串 {gi}"
            gt["segs"].sort(key=lambda s: (float(s.get("t0", 0.0)), float(s.get("t1", 0.0))))
            compacted_guest_tracks.append(gt)

    new_tracks: list[dict[str, Any]] = []
    # Put matched VTB tracks right below main lane (always visible at top of Nonoka timeline!)
    for grp in grouped_by_vtb.values():
        grp["segs"].sort(key=lambda s: (float(s.get("t0", 0.0)), float(s.get("t1", 0.0))))
        new_tracks.append(grp)
    new_tracks.extend(compacted_guest_tracks)
    new_tracks.extend(plain_nonchunk_tracks)
    new_tracks.extend(ocr_tracks)

    subtitles.sort(key=lambda s: (float(s.get("t0", 0.0)), float(s.get("t1", 0.0))))
    doc["subtitles"] = subtitles
    doc["tracks"] = new_tracks
    return doc, new_colors


def load_chunk_manifest(manifest_path: Path) -> dict[str, Any] | None:
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_chunk_manifest(manifest_path: Path, data: Mapping[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(data), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(manifest_path)
