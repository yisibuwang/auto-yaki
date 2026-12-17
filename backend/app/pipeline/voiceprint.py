"""Multi-VTB voiceprint enrollment and cosine-similarity track matcher.

Strictly decoupled: Auto-Yaki stores 256-dim float32 embeddings in SQLite using
Python's stdlib `struct` module (zero torch/numpy dependency in Auto-Yaki).
When extracting embeddings, it invokes the WeSpeaker ResNet34 model inside the
user's independently installed Nonoka Sub X managed runtime via an isolated
subprocess.
"""

from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from pydantic import BaseModel

from ..adapters.base import EngineDetectionResult, SubtitleEngineAdapter
from ..db.models import VtuberRecord
from ..system.process import hidden_subprocess_kwargs

EMBEDDING_DIM = 256


class VoiceprintEntry(BaseModel):
    vtuber_id: int
    vtuber_name: str
    primary_color: str
    embedding: list[float]


class TrackMatchResult(BaseModel):
    track_id: str
    vtuber_id: int | None = None
    vtuber_name: str = ""
    primary_color: str = ""
    score: float = 0.0
    method: str = "unmatched"  # "voiceprint" | "llm_fallback" | "unmatched"


def pack_embedding(vec: Sequence[float]) -> bytes:
    """Serialize float vector to compact little-endian float32 BLOB."""
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def unpack_embedding(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4 != 0:
        raise ValueError(f"Invalid float32 embedding blob length: {len(blob)}")
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return dot / denom


def average_embeddings(vectors: Sequence[Sequence[float]]) -> list[float]:
    if not vectors:
        return []
    dim = len(vectors[0])
    acc = [0.0] * dim
    for vec in vectors:
        for i in range(dim):
            acc[i] += vec[i]
    n = float(len(vectors))
    mean = [v / n for v in acc]
    norm = math.sqrt(sum(v * v for v in mean))
    return [v / norm for v in mean] if norm > 1e-12 else mean


def _resolve_active_layer_dir(layers_root: Path, layer_name: str) -> Path | None:
    """Resolve `layers/<layer_name>/<version>` from Nonoka's `current.json` pointer when present."""
    layer_base = layers_root / layer_name
    pointer = layer_base / "current.json"
    if pointer.is_file():
        try:
            ver = str(json.loads(pointer.read_text(encoding="utf-8")).get("version") or "").strip()
            if ver:
                cand = layer_base / ver
                if cand.is_dir():
                    return cand
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return layer_base if layer_base.is_dir() else None


def find_nonoka_wespeaker_runtime(detection: EngineDetectionResult) -> tuple[Path | None, Path | None]:
    """Locate Nonoka's managed ASR Python and WeSpeaker checkpoint without bundling them."""
    if not detection.install_dir:
        return None, None
    install_root = Path(detection.install_dir)
    layers_root = install_root / "layers"
    if not layers_root.is_dir():
        return None, None

    def _is_inactive(p: Path) -> bool:
        return any(part.endswith((".retired", ".unpack")) for part in p.parts)

    # Prefer active `layers/python/<current>` first, then fall back to scanning layers_root
    asr_python: Path | None = None
    py_layer = _resolve_active_layer_dir(layers_root, "python")
    for search_root in ([py_layer, layers_root] if py_layer is not None else [layers_root]):
        for candidate in sorted(search_root.glob("**/python.exe"), reverse=True):
            if not _is_inactive(candidate):
                asr_python = candidate
                break
        if asr_python is not None:
            break

    # Prefer active `layers/models/<current>` for WeSpeaker ResNet34 checkpoint.
    # Nonoka packages TorchScript checkpoints (`wespeaker-cuda.ts` / `wespeaker-cpu.ts`) under
    # `huggingface/hub/models--spurtcarl--finesub-speaker-embedding/snapshots/<rev>/`;
    # also keep fallback patterns for legacy `.bin` / `.pt` layouts.
    model_path: Path | None = None
    models_layer = _resolve_active_layer_dir(layers_root, "models")
    patterns = (
        "**/wespeaker-cuda.ts",
        "**/wespeaker-cpu.ts",
        "**/*speaker-embedding*/**/*.ts",
        "**/wespeaker*.ts",
        "**/*speaker-embedding*/**/*.bin",
        "**/*speaker-embedding*/**/*.pt",
        "**/wespeaker*.bin",
        "**/wespeaker*.pt",
    )
    for search_root in ([models_layer, layers_root] if models_layer is not None else [layers_root]):
        for pattern in patterns:
            found = [p for p in search_root.glob(pattern) if p.is_file() and not _is_inactive(p)]
            if found:
                model_path = found[0]
                break
        if model_path is not None:
            break

    return asr_python, model_path


_EXTRACT_HELPER_CODE = r"""
import json, sys, wave
from pathlib import Path

model_path = Path(sys.argv[1])
wav_path = Path(sys.argv[2])
engines_dir = Path(sys.argv[3])
sys.path.insert(0, str(engines_dir / "finesub-transcribe" / "src"))

import numpy as np
import torch
from finesub.speech.diarization.diarizen_embed import embed

device = "cuda" if torch.cuda.is_available() else "cpu"
# Match CUDA/CPU TorchScript checkpoint when Nonoka provides both siblings (`wespeaker-cuda.ts` & `wespeaker-cpu.ts`)
if model_path.suffix.lower() == ".ts":
    preferred = model_path.parent / ("wespeaker-cuda.ts" if device == "cuda" else "wespeaker-cpu.ts")
    if preferred.is_file():
        model_path = preferred
    elif model_path.name == "wespeaker-cuda.ts" and device != "cuda":
        alt = model_path.parent / "wespeaker-cpu.ts"
        if alt.is_file():
            model_path = alt

with wave.open(str(wav_path), "rb") as wf:
    nframes = wf.getnframes()
    raw = wf.readframes(nframes)
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

waveform = torch.from_numpy(samples).unsqueeze(0)
# Single active speaker mask across whole clip
seg = np.ones((1, max(10, int(len(samples) / 256)), 1), dtype=np.float32)
vecs = embed(model_path, waveform, seg, device=device, exclude_overlap=False, only_active=False)
vec = vecs[0, 0]
if np.isnan(vec).any():
    raise RuntimeError("NaN embedding produced for sample")
print(json.dumps(vec.tolist()))
"""


def extract_wav_clip(
    input_media: Path,
    output_wav: Path,
    *,
    start_sec: float = 0.0,
    duration_sec: float = 20.0,
    ffmpeg_bin: str = "ffmpeg",
) -> Path:
    """Extract a 16kHz mono PCM16 WAV clip for WeSpeaker embedding."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, start_sec):.3f}",
        "-t",
        f"{max(1.0, duration_sec):.3f}",
        "-i",
        str(input_media),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "wav",
        "-acodec",
        "pcm_s16le",
        str(output_wav),
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode != 0 or not output_wav.is_file():
        raise RuntimeError(f"FFmpeg WAV clip extraction failed: {completed.stderr.strip()}")
    return output_wav


def extract_embedding_via_nonoka(
    wav_path: Path,
    detection: EngineDetectionResult,
    *,
    timeout_sec: float = 120.0,
) -> list[float]:
    """Compute a 256-dim WeSpeaker ResNet34 vector using the external Nonoka runtime."""
    asr_python, model_path = find_nonoka_wespeaker_runtime(detection)
    if asr_python is None or model_path is None or not detection.engines_dir:
        raise RuntimeError(
            "未在外部 Nonoka Sub X 中检测到 WeSpeaker 声纹模型（speaker-embedding）。"
            "请先在 Nonoka Sub X 的「运行环境」中安装说话人分轨可选模型。"
        )
    completed = subprocess.run(
        [str(asr_python), "-c", _EXTRACT_HELPER_CODE, str(model_path), str(wav_path), detection.engines_dir],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_sec,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise RuntimeError(f"WeSpeaker embedding failed: {completed.stderr[-1000:]}")
    vec = json.loads(completed.stdout.strip().splitlines()[-1])
    if not isinstance(vec, list) or len(vec) != EMBEDDING_DIM:
        raise RuntimeError(f"Unexpected embedding shape: {len(vec) if isinstance(vec, list) else type(vec)}")
    return [float(x) for x in vec]


def pick_best_segment_for_track(segments: Sequence[Mapping[str, Any]], *, max_duration_sec: float = 16.0) -> tuple[float, float] | None:
    """Pick the longest clean utterance in a diarized track for voiceprint extraction."""
    best: tuple[float, float] | None = None
    best_len = 0.0
    for seg in segments:
        t0 = float(seg.get("t0", 0.0))
        t1 = float(seg.get("t1", 0.0))
        dur = t1 - t0
        if dur > best_len:
            best_len = dur
            best = (t0, min(dur, max_duration_sec))
    return best if best_len >= 1.5 else None


def match_tracks_to_vtubers(
    *,
    track_embeddings: Mapping[str, Sequence[float]],
    track_sample_lines: Mapping[str, list[str]],
    voiceprint_bank: Sequence[VoiceprintEntry],
    mentioned_text: str = "",
    threshold: float = 0.62,
    borderline_threshold: float = 0.45,
    mention_boost: float = 0.06,
    adapter: SubtitleEngineAdapter | None = None,
) -> dict[str, TrackMatchResult]:
    """Match diarized tracks to VTuber profiles via cosine similarity + info.json hints + LLM fallback."""
    if not voiceprint_bank or not track_embeddings:
        return {}

    # Aggregate multiple enrolled samples per VTuber into one normalized centroid
    by_vtb: dict[int, tuple[str, str, list[list[float]]]] = {}
    for entry in voiceprint_bank:
        if entry.vtuber_id not in by_vtb:
            by_vtb[entry.vtuber_id] = (entry.vtuber_name, entry.primary_color, [])
        by_vtb[entry.vtuber_id][2].append(list(entry.embedding))

    centroids = [
        (vid, name, color, average_embeddings(vecs))
        for vid, (name, color, vecs) in by_vtb.items()
    ]
    lowered_hint = mentioned_text.lower()

    results: dict[str, TrackMatchResult] = {}
    for track_id, emb in track_embeddings.items():
        scored: list[tuple[float, int, str, str]] = []
        for vid, name, color, centroid in centroids:
            sim = cosine_similarity(emb, centroid)
            if name and name.lower() in lowered_hint:
                sim = min(1.0, sim + mention_boost)
            scored.append((sim, vid, name, color))
        scored.sort(key=lambda item: item[0], reverse=True)
        best_sim, best_vid, best_name, best_color = scored[0]

        if best_sim >= threshold:
            results[track_id] = TrackMatchResult(
                track_id=track_id,
                vtuber_id=best_vid,
                vtuber_name=best_name,
                primary_color=best_color,
                score=round(best_sim, 4),
                method="voiceprint",
            )
            continue

        # Borderline LLM fallback when voiceprint score is ambiguous
        if adapter is not None and best_sim >= borderline_threshold:
            candidates = [{"id": vid, "name": name, "score": round(sim, 3)} for sim, vid, name, _ in scored[:4]]
            lines = track_sample_lines.get(track_id, [])[:6]
            if lines:
                try:
                    resp = adapter.llm_complete(
                        role="lightweight",
                        messages=[
                            {
                                "role": "system",
                                "content": "根据联动视频信息与台词口癖判断说话人，只输出 JSON：{\"vtuber_id\": 数字或null}",
                            },
                            {
                                "role": "user",
                                "content": (
                                    f"视频信息：{mentioned_text[:500]}\n"
                                    f"候选声纹匹配：{json.dumps(candidates, ensure_ascii=False)}\n"
                                    f"该轨道抽样台词：\n" + "\n".join(lines)
                                ),
                            },
                        ],
                        max_tokens=128,
                        temperature=0.0,
                    )
                    content = str(resp.get("content") or "").strip()
                    m_obj = re.search(r"\{[\s\S]*\}", content)
                    picked_id = json.loads(m_obj.group(0) if m_obj else content).get("vtuber_id")
                    for sim, vid, name, color in scored:
                        if vid == picked_id:
                            results[track_id] = TrackMatchResult(
                                track_id=track_id,
                                vtuber_id=vid,
                                vtuber_name=name,
                                primary_color=color,
                                score=round(sim, 4),
                                method="llm_fallback",
                            )
                            break
                except Exception:  # noqa: BLE001
                    pass

        if track_id not in results:
            results[track_id] = TrackMatchResult(
                track_id=track_id,
                score=round(best_sim, 4),
                method="unmatched",
            )

    return results


def resolve_collab_track_colors(
    *,
    document: Mapping[str, Any],
    media_path: Path,
    voiceprint_bank: Sequence[VoiceprintEntry],
    detection: EngineDetectionResult,
    mentioned_text: str = "",
    adapter: SubtitleEngineAdapter | None = None,
    embedding_extractor: Callable[[Path, float, float], list[float]] | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, tuple[str, str]]:
    """Extract per-track voiceprints from `media_path` and map `track_id -> (name, hex_color)`."""
    tracks = list(document.get("tracks") or [])
    if not tracks or not voiceprint_bank or not media_path.is_file():
        return {}

    track_embeddings: dict[str, list[float]] = {}
    track_samples: dict[str, list[str]] = {}

    with tempfile.TemporaryDirectory(prefix="ay_vp_") as tmpdir:
        tmp_root = Path(tmpdir)
        for track in tracks:
            tid = str(track.get("id") or "")
            if tid.startswith("ocr"):
                continue
            segs = list(track.get("segs") or [])
            if not tid or not segs:
                continue
            span = pick_best_segment_for_track(segs)
            if span is None:
                continue
            t0, dur = span
            try:
                if embedding_extractor is not None:
                    vec = embedding_extractor(media_path, t0, dur)
                else:
                    wav = extract_wav_clip(
                        media_path,
                        tmp_root / f"{tid}.wav",
                        start_sec=t0,
                        duration_sec=dur,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    vec = extract_embedding_via_nonoka(wav, detection)
                track_embeddings[tid] = vec
                track_samples[tid] = [
                    str(s.get("zh") or s.get("ja") or "").strip()
                    for s in segs[:6]
                    if str(s.get("zh") or s.get("ja") or "").strip()
                ]
            except Exception:  # noqa: BLE001 - fall back gracefully to secondary color
                continue

    matches = match_tracks_to_vtubers(
        track_embeddings=track_embeddings,
        track_sample_lines=track_samples,
        voiceprint_bank=voiceprint_bank,
        mentioned_text=mentioned_text,
        adapter=adapter,
    )
    return {
        tid: (m.vtuber_name, m.primary_color)
        for tid, m in matches.items()
        if m.vtuber_id is not None and m.primary_color
    }
