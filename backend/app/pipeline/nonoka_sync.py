"""Nonoka Sub X subtitle & non-destructive video-cut (`videoEdit.pieces`) sync helpers.

Mirrors the exact rules of Nonoka Sub X `desktop/frontend/src/subtitles/pieces.ts` and
`desktop/internal/library/video_edit.go`:
- Subtitles inside Nonoka `document.json` ALWAYS stay in source-media coordinates.
- Video edits (cuts/trims) live inside `<nonoka_data_dir>/library.json` under `entry.videoEdit.pieces`.
- Auto-Yaki remaps timestamps via `src_to_out` ONLY when compiling `final.ass` / `final.srt` / `samples.json`
  and cutting the rendered MP4; it NEVER writes remapped coordinates back to Nonoka `document.json`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

MIN_PIECE_SEC = 0.05
JOIN_FADE_SEC = 0.01
RENDER_SYNC_STATE_FILE = "render_sync_state.json"
RENDER_PLAN_FILE = "render_plan.json"
RECOLOR_REQUEST_FILE = ".recolor_request.json"


def _is_finite(val: float) -> bool:
    return math.isfinite(val)


def normalize_pieces(
    raw_pieces: Sequence[Mapping[str, Any] | Sequence[float]],
    duration_sec: float = 0.0,
) -> list[tuple[float, float]]:
    """Sort, clamp to `[0, duration_sec]`, merge overlaps, and close tiny gaps (< 0.05s)."""
    dur = float(duration_sec or 0.0)
    valid: list[tuple[float, float]] = []
    for item in raw_pieces or ():
        try:
            if isinstance(item, Mapping):
                t0 = float(item.get("t0", 0.0))
                t1 = float(item.get("t1", 0.0))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                t0 = float(item[0])
                t1 = float(item[1])
            else:
                continue
        except (TypeError, ValueError):
            continue
        if not (_is_finite(t0) and _is_finite(t1)):
            continue
        t0 = max(0.0, t0)
        if dur > 0.0:
            t1 = min(dur, t1)
        if (t1 - t0) < MIN_PIECE_SEC:
            continue
        valid.append((round(t0, 3), round(t1, 3)))

    valid.sort(key=lambda p: p[0])
    merged: list[tuple[float, float]] = []
    for t0, t1 in valid:
        if merged and t0 < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], t1))
            continue
        if merged and (t0 - merged[-1][1]) < MIN_PIECE_SEC:
            t0 = merged[-1][1]
        if (t1 - t0) >= MIN_PIECE_SEC:
            merged.append((t0, t1))
    return merged


def join_pieces(
    pieces: Sequence[tuple[float, float]],
    duration_sec: float = 0.0,
) -> list[tuple[float, float]]:
    """Fuse contiguous split points and return `[]` if the result covers the entire untouched video."""
    joined: list[tuple[float, float]] = []
    for t0, t1 in pieces:
        if joined and (t0 - joined[-1][1]) < MIN_PIECE_SEC:
            joined[-1] = (joined[-1][0], max(joined[-1][1], t1))
        else:
            joined.append((round(float(t0), 3), round(float(t1), 3)))
    dur = float(duration_sec or 0.0)
    if (
        len(joined) == 1
        and joined[0][0] <= MIN_PIECE_SEC
        and dur > 0.0
        and joined[0][1] >= (dur - MIN_PIECE_SEC)
    ):
        return []
    return joined


def pieces_duration(pieces: Sequence[tuple[float, float]]) -> float:
    return round(sum(max(0.0, t1 - t0) for t0, t1 in pieces), 3)


def _fmt_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_edit_summary(pieces: Sequence[tuple[float, float]]) -> str:
    if not pieces:
        return ""
    return f"{len(pieces)} 段 · {_fmt_mmss(pieces_duration(pieces))}"


def src_to_out(pieces: Sequence[tuple[float, float]], t: float) -> float:
    """Monotone non-decreasing mapping from source-media time to cut output time."""
    acc = 0.0
    for t0, t1 in pieces:
        if t < t0:
            return acc
        if t < t1:
            return acc + (t - t0)
        acc += t1 - t0
    return acc


def out_to_src(pieces: Sequence[tuple[float, float]], out_t: float) -> float:
    """Inverse mapping from cut output time back to original source-media time."""
    target = max(0.0, float(out_t or 0.0))
    if not pieces:
        return target
    acc = 0.0
    for t0, t1 in pieces:
        span = max(0.0, float(t1) - float(t0))
        if target <= acc + span:
            return round(float(t0) + (target - acc), 3)
        acc += span
    return round(float(pieces[-1][1]), 3)


def remap_document_for_pieces(
    document: Mapping[str, Any],
    pieces: Sequence[tuple[float, float]],
) -> dict[str, Any]:
    """Return a copy of `document` with subtitle timestamps mapped through `pieces`.

    Segments completely inside deleted gaps shrink to <= 0.02s and are dropped.
    Never write this remapped document back to Nonoka `document.json`.
    """
    if not pieces:
        return copy.deepcopy(dict(document))

    def _remap_segs(segs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for seg in segs or ():
            if not isinstance(seg, Mapping):
                continue
            try:
                t0 = float(seg.get("t0", 0.0))
                t1 = float(seg.get("t1", t0))
            except (TypeError, ValueError):
                continue
            if not (_is_finite(t0) and _is_finite(t1)):
                continue
            nt0 = src_to_out(pieces, t0)
            nt1 = src_to_out(pieces, t1)
            if (nt1 - nt0) <= 0.02:
                continue
            item = copy.deepcopy(dict(seg))
            item["t0"] = round(nt0, 3)
            item["t1"] = round(nt1, 3)
            out.append(item)
        return out

    remapped = copy.deepcopy(dict(document))
    remapped["subtitles"] = _remap_segs(document.get("subtitles") or [])
    new_tracks: list[dict[str, Any]] = []
    for track in document.get("tracks") or []:
        t_copy = copy.deepcopy(dict(track))
        t_copy["segs"] = _remap_segs(track.get("segs") or [])
        if t_copy["segs"]:
            new_tracks.append(t_copy)
    remapped["tracks"] = new_tracks
    if isinstance(document.get("effects"), list):
        remapped_effects: list[dict[str, Any]] = []
        for eff in document.get("effects") or []:
            if not isinstance(eff, Mapping):
                continue
            if "t0" in eff or "t1" in eff:
                try:
                    e0 = float(eff.get("t0", 0.0))
                    e1 = float(eff.get("t1", e0))
                except (TypeError, ValueError):
                    continue
                if not (_is_finite(e0) and _is_finite(e1)):
                    continue
                ne0 = src_to_out(pieces, e0)
                ne1 = src_to_out(pieces, e1)
                if "t1" in eff and (ne1 - ne0) <= 0.02:
                    continue
                e_copy = copy.deepcopy(dict(eff))
                if "t0" in e_copy:
                    e_copy["t0"] = round(ne0, 3)
                if "t1" in e_copy:
                    e_copy["t1"] = round(ne1, 3)
                remapped_effects.append(e_copy)
            else:
                remapped_effects.append(copy.deepcopy(dict(eff)))
        remapped["effects"] = remapped_effects
    return remapped


def pieces_to_dicts(pieces: Sequence[tuple[float, float]]) -> list[dict[str, float]]:
    return [{"t0": round(float(t0), 3), "t1": round(float(t1), 3)} for t0, t1 in pieces]


def compute_pieces_hash(pieces: Sequence[tuple[float, float]]) -> str:
    payload = json.dumps(pieces_to_dicts(pieces), separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def compute_document_hash(doc: Mapping[str, Any] | None) -> str:
    """Stable SHA-256 over semantic subtitle fields (ignoring `rev`, `updated_at`, `created_at`)."""
    if not isinstance(doc, Mapping):
        return ""
    canonical = {
        "subtitles": doc.get("subtitles") or [],
        "tracks": doc.get("tracks") or [],
        "track_meta": doc.get("track_meta") or {},
        "styles": doc.get("styles") or "",
        "effects": doc.get("effects") or [],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def read_nonoka_library_entry(nonoka_data_dir: str | Path | None, media_id: str) -> dict[str, Any] | None:
    if not nonoka_data_dir or not media_id:
        return None
    lib_path = Path(nonoka_data_dir) / "library.json"
    try:
        if not lib_path.is_file():
            return None
        entries = json.loads(lib_path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if isinstance(entry, dict) and entry.get("id") == media_id:
                return entry
    except (OSError, json.JSONDecodeError):
        return None
    return None


def read_nonoka_video_edit_pieces(
    nonoka_data_dir: str | Path | None,
    media_id: str,
    *,
    duration_sec: float = 0.0,
) -> list[tuple[float, float]]:
    """Read and normalize Nonoka `videoEdit.pieces` from `library.json`; `[]` means untouched full video."""
    entry = read_nonoka_library_entry(nonoka_data_dir, media_id)
    if not entry:
        return []
    edit = entry.get("videoEdit")
    if not isinstance(edit, Mapping):
        return []
    raw_pieces = edit.get("pieces")
    if not isinstance(raw_pieces, list) or not raw_pieces:
        return []
    # Prefer Nonoka library.json's exact float duration over integer-rounded DB duration_sec
    try:
        lib_dur = float(entry.get("duration") or 0.0)
    except (TypeError, ValueError):
        lib_dur = 0.0
    entry_dur = lib_dur if (math.isfinite(lib_dur) and lib_dur > 0.0) else float(duration_sec or 0.0)
    normalized = normalize_pieces(raw_pieces, entry_dur)
    return join_pieces(normalized, entry_dur)


def read_nonoka_disk_document(nonoka_data_dir: str | Path | None, media_id: str) -> dict[str, Any] | None:
    if not nonoka_data_dir or not media_id:
        return None
    doc_path = Path(nonoka_data_dir) / "documents" / media_id / "document.json"
    if not doc_path.is_file():
        return None
    try:
        data = json.loads(doc_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                tmp.replace(path)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.04 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def load_render_sync_state(work_dir: Path) -> dict[str, Any] | None:
    return _read_json_dict(work_dir / RENDER_SYNC_STATE_FILE)


def save_render_sync_state(work_dir: Path, state: Mapping[str, Any]) -> None:
    _atomic_write_json(work_dir / RENDER_SYNC_STATE_FILE, state)


def load_render_plan(work_dir: Path) -> dict[str, Any] | None:
    return _read_json_dict(work_dir / RENDER_PLAN_FILE)


def save_render_plan(work_dir: Path, plan: Mapping[str, Any]) -> None:
    _atomic_write_json(work_dir / RENDER_PLAN_FILE, plan)


def write_recolor_request(work_dir: Path, mode: str) -> None:
    clean_mode = mode if mode in {"auto", "sync_nonoka", "force_recolor"} else "auto"
    _atomic_write_json(work_dir / RECOLOR_REQUEST_FILE, {"mode": clean_mode})


def read_recolor_request(work_dir: Path) -> str:
    """Non-destructively read the pending recolor mode without deleting `.recolor_request.json`."""
    data = _read_json_dict(work_dir / RECOLOR_REQUEST_FILE)
    if not data:
        return "auto"
    mode = str(data.get("mode") or "auto").strip().lower()
    return mode if mode in {"auto", "sync_nonoka", "force_recolor"} else "auto"


def clear_recolor_request(work_dir: Path) -> None:
    """Remove `.recolor_request.json` once Stage 3 colorization succeeds."""
    try:
        (work_dir / RECOLOR_REQUEST_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def consume_recolor_request(work_dir: Path) -> str:
    mode = read_recolor_request(work_dir)
    clear_recolor_request(work_dir)
    return mode


def inspect_nonoka_sync_status(
    *,
    nonoka_data_dir: str | Path | None,
    media_id: str,
    work_dir: Path,
    source_duration_sec: float = 0.0,
) -> dict[str, Any]:
    """Compare live Nonoka `document.json` + `library.json` (`videoEdit.pieces`) against last rendered output."""
    empty_res: dict[str, Any] = {
        "available": False,
        "has_changes": False,
        "subtitle_changed": False,
        "video_edit_changed": False,
        "doc_rev": None,
        "rendered_doc_rev": None,
        "video_edit_pieces": [],
        "video_edit_summary": "",
        "effective_duration_sec": round(float(source_duration_sec or 0.0), 1),
        "rendered_duration_sec": round(float(source_duration_sec or 0.0), 1),
        "message": "",
    }
    if not nonoka_data_dir or not media_id:
        return empty_res

    lib_entry = read_nonoka_library_entry(nonoka_data_dir, media_id)
    nonoka_doc = read_nonoka_disk_document(nonoka_data_dir, media_id)
    if lib_entry is None and nonoka_doc is None:
        return empty_res

    try:
        lib_dur = float(lib_entry.get("duration") or 0.0) if lib_entry else 0.0
    except (TypeError, ValueError):
        lib_dur = 0.0
    src_dur = lib_dur if (math.isfinite(lib_dur) and lib_dur > 0.0) else float(source_duration_sec or 0.0)
    pieces = read_nonoka_video_edit_pieces(nonoka_data_dir, media_id, duration_sec=src_dur)
    cur_pieces_hash = compute_pieces_hash(pieces)
    cur_doc_hash = compute_document_hash(nonoka_doc)
    cur_doc_rev: int | None = None
    if nonoka_doc and nonoka_doc.get("rev") is not None:
        try:
            cur_doc_rev = int(nonoka_doc["rev"])
        except (TypeError, ValueError):
            cur_doc_rev = None

    state = load_render_sync_state(work_dir)
    rendered_doc_rev: int | None = None
    rendered_dur = src_dur
    subtitle_changed = False
    video_edit_changed = False

    if state is not None:
        if state.get("doc_rev") is not None:
            try:
                rendered_doc_rev = int(state["doc_rev"])
            except (TypeError, ValueError):
                rendered_doc_rev = None
        rendered_doc_hash = str(state.get("doc_hash") or "")
        rendered_pieces_hash = str(state.get("video_edit_hash") or compute_pieces_hash([]))
        if state.get("effective_duration_sec"):
            try:
                rendered_dur = float(state["effective_duration_sec"])
            except (TypeError, ValueError):
                rendered_dur = src_dur
        if nonoka_doc is not None and rendered_doc_hash and cur_doc_hash != rendered_doc_hash:
            subtitle_changed = True
        if cur_pieces_hash != rendered_pieces_hash:
            video_edit_changed = True
    else:
        # Backward-compat for videos rendered before V1.1 `render_sync_state.json` existed
        local_doc = _read_json_dict(work_dir / "nonoka_document.json")
        if local_doc is not None and local_doc.get("rev") is not None:
            try:
                rendered_doc_rev = int(local_doc["rev"])
            except (TypeError, ValueError):
                rendered_doc_rev = None
        if nonoka_doc is not None and local_doc is not None:
            if cur_doc_hash != compute_document_hash(local_doc):
                subtitle_changed = True
        if pieces:
            video_edit_changed = True

    eff_dur = pieces_duration(pieces) if pieces else src_dur
    edit_summary = format_edit_summary(pieces)
    parts: list[str] = []
    if subtitle_changed:
        parts.append("字幕内容或样式已在 Nonoka 中修改")
    if video_edit_changed:
        if edit_summary:
            parts.append(f"视频长度已在 Nonoka 中剪辑（{edit_summary}）")
        else:
            parts.append("视频剪辑已在 Nonoka 中恢复为完整原片")

    return {
        "available": True,
        "has_changes": bool(subtitle_changed or video_edit_changed),
        "subtitle_changed": subtitle_changed,
        "video_edit_changed": video_edit_changed,
        "doc_rev": cur_doc_rev,
        "rendered_doc_rev": rendered_doc_rev,
        "video_edit_pieces": pieces_to_dicts(pieces),
        "video_edit_summary": edit_summary,
        "effective_duration_sec": round(eff_dur, 1),
        "rendered_duration_sec": round(rendered_dur, 1),
        "message": "；".join(parts),
    }
