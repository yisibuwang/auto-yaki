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
import unicodedata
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
    vtuber_aliases: str = ""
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
import json, math, sys, wave
from pathlib import Path

model_path = Path(sys.argv[1])
wav_path = Path(sys.argv[2])
engines_dir = Path(sys.argv[3])
sys.path.insert(0, str(engines_dir / "finesub-transcribe" / "src"))

import numpy as np
import torch
from finesub.speech.diarization.diarizen_features import compute_fbank
from finesub.speech.diarization.diarizen_runtime import jit_fusion_disabled, loaded_model, tf32_disabled

WIN_SAMPLES = 16 * 16000
HOP_SAMPLES = 8 * 16000
MIN_SAMPLES = 8000
MIN_TAIL_SAMPLES = 4 * 16000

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


def _embed_samples(model, samples, dev):
    if len(samples) < MIN_SAMPLES:
        return None
    windows = []
    if len(samples) <= WIN_SAMPLES:
        windows.append(samples)
    else:
        for st in range(0, len(samples), HOP_SAMPLES):
            piece = samples[st : st + WIN_SAMPLES]
            if st > 0 and len(piece) < MIN_TAIL_SAMPLES:
                continue
            windows.append(piece)
            if st + WIN_SAMPLES >= len(samples):
                break
    vecs = []
    for piece in windows:
        if len(piece) < MIN_SAMPLES:
            continue
        t = torch.from_numpy(piece).unsqueeze(0).unsqueeze(0).to(dev)
        fbank = compute_fbank(t)
        weights = torch.ones((1, fbank.shape[1]), dtype=torch.float32, device=dev)
        v = model(fbank, weights).cpu().numpy()[0]
        if np.isfinite(v).all():
            nrm = float(np.linalg.norm(v))
            if nrm > 1e-12:
                vecs.append((v / nrm).tolist())
    if not vecs:
        return None
    dim = len(vecs[0])
    mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    nrm = math.sqrt(sum(x * x for x in mean))
    return [x / nrm for x in mean] if nrm > 1e-12 else mean


with wave.open(str(wav_path), "rb") as wf:
    nframes = wf.getnframes()
    raw = wf.readframes(nframes)
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

def _run_on_device(dev, mp):
    with (loaded_model(mp, dev) as model, jit_fusion_disabled(), tf32_disabled(), torch.inference_mode()):
        return _embed_samples(model, samples, dev)

try:
    vec = _run_on_device(device, model_path)
except Exception:
    if device == "cuda":
        cpu_mp = model_path.parent / "wespeaker-cpu.ts"
        fallback_mp = cpu_mp if cpu_mp.is_file() else model_path
        vec = _run_on_device("cpu", fallback_mp)
    else:
        raise
if vec is None:
    raise RuntimeError("No valid embedding produced for sample (too short or NaN)")
print(json.dumps(vec))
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
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, start_sec):.3f}",
        "-t",
        f"{max(0.6, duration_sec):.3f}",
        "-i",
        str(input_media),
        "-vn",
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
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode != 0 or not output_wav.is_file() or output_wav.stat().st_size <= 44:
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
        errors="replace",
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


_BATCH_EXTRACT_HELPER_CODE = r"""
import json, math, sys, wave
from pathlib import Path

model_path = Path(sys.argv[1])
manifest_path = Path(sys.argv[2])
engines_dir = Path(sys.argv[3])
sys.path.insert(0, str(engines_dir / "finesub-transcribe" / "src"))

import numpy as np
import torch
from finesub.speech.diarization.diarizen_features import compute_fbank
from finesub.speech.diarization.diarizen_runtime import jit_fusion_disabled, loaded_model, tf32_disabled

WIN_SAMPLES = 16 * 16000
HOP_SAMPLES = 8 * 16000
MIN_SAMPLES = 8000
MIN_TAIL_SAMPLES = 4 * 16000

device = "cuda" if torch.cuda.is_available() else "cpu"
if model_path.suffix.lower() == ".ts":
    preferred = model_path.parent / ("wespeaker-cuda.ts" if device == "cuda" else "wespeaker-cpu.ts")
    if preferred.is_file():
        model_path = preferred
    elif model_path.name == "wespeaker-cuda.ts" and device != "cuda":
        alt = model_path.parent / "wespeaker-cpu.ts"
        if alt.is_file():
            model_path = alt


def _embed_samples(model, samples, dev):
    if len(samples) < MIN_SAMPLES:
        return None
    windows = []
    if len(samples) <= WIN_SAMPLES:
        windows.append(samples)
    else:
        for st in range(0, len(samples), HOP_SAMPLES):
            piece = samples[st : st + WIN_SAMPLES]
            if st > 0 and len(piece) < MIN_TAIL_SAMPLES:
                continue
            windows.append(piece)
            if st + WIN_SAMPLES >= len(samples):
                break
    vecs = []
    for piece in windows:
        if len(piece) < MIN_SAMPLES:
            continue
        t = torch.from_numpy(piece).unsqueeze(0).unsqueeze(0).to(dev)
        fbank = compute_fbank(t)
        weights = torch.ones((1, fbank.shape[1]), dtype=torch.float32, device=dev)
        v = model(fbank, weights).cpu().numpy()[0]
        if np.isfinite(v).all():
            nrm = float(np.linalg.norm(v))
            if nrm > 1e-12:
                vecs.append((v / nrm).tolist())
    if not vecs:
        return None
    dim = len(vecs[0])
    mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    nrm = math.sqrt(sum(x * x for x in mean))
    return [x / nrm for x in mean] if nrm > 1e-12 else mean


groups = json.loads(manifest_path.read_text(encoding="utf-8"))

def _run_batch(dev, mp):
    res = {}
    with (loaded_model(mp, dev) as model, jit_fusion_disabled(), tf32_disabled(), torch.inference_mode()):
        for tid, wav_list in groups.items():
            vecs = []
            for wp in wav_list:
                try:
                    with wave.open(str(wp), "rb") as wf:
                        raw = wf.readframes(wf.getnframes())
                        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    v = _embed_samples(model, samples, dev)
                    if v is not None:
                        vecs.append(v)
                except Exception:
                    continue
            if vecs:
                dim = len(vecs[0])
                mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
                nrm = math.sqrt(sum(x * x for x in mean))
                res[tid] = [x / nrm for x in mean] if nrm > 1e-12 else mean
    return res

try:
    out = _run_batch(device, model_path)
except Exception:
    if device == "cuda":
        cpu_mp = model_path.parent / "wespeaker-cpu.ts"
        fallback_mp = cpu_mp if cpu_mp.is_file() else model_path
        out = _run_batch("cpu", fallback_mp)
    else:
        raise

print(json.dumps(out))
"""


def extract_embeddings_batch_via_nonoka(
    wav_groups: Mapping[str, Sequence[Path]],
    detection: EngineDetectionResult,
    *,
    timeout_sec: float = 180.0,
) -> dict[str, list[float]]:
    """Compute multi-clip averaged 256-dim WeSpeaker embeddings for ALL tracks in one subprocess."""
    if not wav_groups:
        return {}
    asr_python, model_path = find_nonoka_wespeaker_runtime(detection)
    if asr_python is None or model_path is None or not detection.engines_dir:
        return {}
    payload = {tid: [str(p) for p in paths if p.is_file()] for tid, paths in wav_groups.items()}
    payload = {tid: paths for tid, paths in payload.items() if paths}
    if not payload:
        return {}

    try:
        with tempfile.TemporaryDirectory(prefix="ay_vp_batch_") as tmpdir:
            manifest = Path(tmpdir) / "batch.json"
            manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            completed = subprocess.run(
                [str(asr_python), "-c", _BATCH_EXTRACT_HELPER_CODE, str(model_path), str(manifest), detection.engines_dir],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
                **hidden_subprocess_kwargs(),
            )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0 or not completed.stdout.strip():
        return {}
    try:
        parsed = json.loads(completed.stdout.strip().splitlines()[-1])
    except (ValueError, json.JSONDecodeError):
        return {}
    result: dict[str, list[float]] = {}
    if isinstance(parsed, dict):
        for tid, vec in parsed.items():
            if isinstance(vec, list) and len(vec) == EMBEDDING_DIM:
                result[str(tid)] = [float(x) for x in vec]
    return result


_ALIAS_STOPWORDS = {
    "hololive",
    "にじさんじ",
    "nijisanji",
    "official",
    "channel",
    "vtuber",
    "ch",
    "公式",
    "ホロライブ",
    "vspo",
    "ぶいすぽ",
    "チャンネル",
}


def extract_vtuber_aliases(name: str, extra_aliases: str = "") -> list[str]:
    """Extract matchable core aliases from a VTuber channel name and user-defined aliases.

    Example: `'ルンルン / Lunlun【にじさんじ】'` -> `['ルンルン / lunlun【にじさんじ】', 'ルンルン', 'lunlun']`
    Example: `'黒井しば【にじさんじの犬】'` -> `['黒井しば【にじさんじの犬】', '黒井しば']`
    """
    out: list[str] = []

    def _add_token(tok: str) -> None:
        cleaned = unicodedata.normalize("NFKC", tok or "").strip().lower()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned or cleaned in out or cleaned in _ALIAS_STOPWORDS:
            return
        is_ascii = all(ord(ch) < 128 for ch in cleaned)
        if (is_ascii and len(cleaned) >= 3) or (not is_ascii and len(cleaned) >= 2):
            out.append(cleaned)

    raw = unicodedata.normalize("NFKC", name or "").strip()
    if raw:
        _add_token(raw)
        stripped = re.sub(r"[【\[（(][^】\]）)]*[】\]）)]", " ", raw).strip()
        if stripped:
            _add_token(stripped)
            for part in re.split(r"[/|｜・•,，、]+", stripped):
                _add_token(part)
                # Strip channel suffixes like "Suisei Channel" / "Pekora Ch." / "星街チャンネル"
                no_ch = re.sub(r"(?:\s+(?:ch\.?|channel|official|vtuber)|チャンネル)$", "", part.strip(), flags=re.IGNORECASE).strip()
                if no_ch and no_ch != part.strip():
                    _add_token(no_ch)

    for raw_alias in re.split(r"[,，、;；/|｜\r\n]+", extra_aliases or ""):
        _add_token(raw_alias)

    return out


def _extract_channel_handle(channel_url: str) -> str:
    m = re.search(r"youtube\.com/(@[0-9A-Za-z._-]{2,})", channel_url or "", re.IGNORECASE)
    return m.group(1).lower() if m else ""


def _alias_matches_text(alias: str, low_text: str) -> bool:
    if not alias:
        return False
    is_ascii = all(ord(ch) < 128 for ch in alias)
    if is_ascii:
        return re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low_text) is not None
    return alias in low_text


def is_vtuber_mentioned(name: str, mentioned_text: str, *, aliases: str = "", channel_id: str = "", channel_url: str = "") -> bool:
    """Return True if any core alias, custom nickname, channel ID, or @handle appears in `mentioned_text`."""
    if not mentioned_text:
        return False
    low = unicodedata.normalize("NFKC", mentioned_text).lower()
    if channel_id and channel_id.strip().lower() in low:
        return True
    handle = _extract_channel_handle(channel_url)
    if handle and _alias_matches_text(handle, low):
        return True
    if not name and not aliases:
        return False
    return any(_alias_matches_text(alias, low) for alias in extract_vtuber_aliases(name, aliases))


def detect_collab_vtubers(
    text: str,
    vtubers: Sequence[Any],
    *,
    host_vtuber_id: int | None = None,
) -> list[int]:
    """Auto-detect participating VTuber IDs from title/description via channel links, @handles, names, and aliases."""
    detected: list[int] = []
    if host_vtuber_id is not None:
        detected.append(int(host_vtuber_id))

    if not (text or "").strip():
        return detected

    for v in vtubers:
        vid = int(getattr(v, "id", 0) or 0)
        if vid <= 0 or vid in detected:
            continue
        v_name = str(getattr(v, "name", "") or "")
        v_aliases = str(getattr(v, "aliases", "") or "")
        v_cid = str(getattr(v, "channel_id", "") or "")
        v_url = str(getattr(v, "channel_url", "") or "")
        if is_vtuber_mentioned(v_name, text, aliases=v_aliases, channel_id=v_cid, channel_url=v_url):
            detected.append(vid)
    return detected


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


def pick_representative_segments_for_track(
    segments: Sequence[Mapping[str, Any]],
    *,
    other_intervals: Sequence[tuple[float, float]] = (),
    max_clips: int = 4,
    max_duration_sec: float = 12.0,
) -> list[tuple[float, float]]:
    """Pick up to `max_clips` clean, solo (non-overlapping), well-spaced utterances for robust voiceprints."""
    def _collect_scored(min_dur: float) -> list[tuple[float, float, float]]:
        items: list[tuple[float, float, float]] = []
        for seg in segments:
            try:
                t0 = float(seg.get("t0", 0.0))
                t1 = float(seg.get("t1", 0.0))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(t0) and math.isfinite(t1)):
                continue
            dur = t1 - t0
            if dur < min_dur:
                continue
            clip_dur = min(dur, max_duration_sec)
            clip_end = t0 + clip_dur
            overlap = 0.0
            for o0, o1 in other_intervals:
                if o1 <= t0:
                    continue
                if o0 >= clip_end:
                    break
                overlap += max(0.0, min(clip_end, o1) - max(t0, o0))
            solo_ratio = max(0.0, 1.0 - overlap / max(0.1, clip_dur))
            # Prefer clean solo 3.5-10s utterances; heavily penalize cross-talk overlaps
            len_score = min(clip_dur, 9.0) / 9.0
            score = solo_ratio * 2.5 + len_score
            items.append((score, t0, clip_dur))
        return items

    scored = _collect_scored(1.5) or _collect_scored(0.6)

    if not scored:
        return []
    scored.sort(key=lambda item: item[0], reverse=True)

    picked: list[tuple[float, float]] = []
    # First pass: keep clips spaced >= 20s apart so BGM crescendos don't dominate all samples
    for _score, t0, dur in scored:
        if len(picked) >= max_clips:
            break
        if all(abs(t0 - pt0) >= 20.0 for pt0, _ in picked):
            picked.append((t0, dur))
    # Backfill if track is short and fewer than max_clips spaced utterances existed
    if len(picked) < max_clips:
        for _score, t0, dur in scored:
            if len(picked) >= max_clips:
                break
            if all(abs(t0 - pt0) >= 2.0 for pt0, _ in picked):
                picked.append((t0, dur))
    return picked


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
    """Match diarized tracks to VTuber profiles via cosine similarity + core-name cast boost + LLM fallback."""
    if not voiceprint_bank or not track_embeddings:
        return {}

    # Aggregate multiple enrolled samples per VTuber into one normalized centroid
    by_vtb: dict[int, tuple[str, str, str, list[list[float]]]] = {}
    for entry in voiceprint_bank:
        if entry.vtuber_id not in by_vtb:
            by_vtb[entry.vtuber_id] = (entry.vtuber_name, entry.vtuber_aliases, entry.primary_color, [])
        by_vtb[entry.vtuber_id][3].append(list(entry.embedding))

    centroids = [
        (vid, name, color, average_embeddings(vecs), is_vtuber_mentioned(name, mentioned_text, aliases=aliases))
        for vid, (name, aliases, color, vecs) in by_vtb.items()
    ]

    results: dict[str, TrackMatchResult] = {}
    for track_id, emb in track_embeddings.items():
        scored: list[tuple[float, int, str, str, bool]] = []
        for vid, name, color, centroid, mentioned in centroids:
            sim = cosine_similarity(emb, centroid)
            if mentioned:
                sim = min(1.0, sim + mention_boost)
            scored.append((sim, vid, name, color, mentioned))
        scored.sort(key=lambda item: item[0], reverse=True)
        best_sim, best_vid, best_name, best_color, best_mentioned = scored[0]
        second_sim = scored[1][0] if len(scored) >= 2 else 0.0
        margin = best_sim - second_sim

        # 1) Strong cosine match OR cast-confirmed match with clear margin over 2nd-best candidate
        if best_sim >= threshold or (best_mentioned and best_sim >= 0.52 and (len(scored) == 1 or margin >= 0.08)):
            results[track_id] = TrackMatchResult(
                track_id=track_id,
                vtuber_id=best_vid,
                vtuber_name=best_name,
                primary_color=best_color,
                score=round(best_sim, 4),
                method="voiceprint",
            )
            continue

        # 2) Borderline LLM fallback when voiceprint score is ambiguous
        if adapter is not None and best_sim >= borderline_threshold:
            candidates = [{"id": vid, "name": name, "score": round(sim, 3)} for sim, vid, name, _, _ in scored[:4]]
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
                    raw_picked = json.loads(m_obj.group(0) if m_obj else content).get("vtuber_id")
                    picked_id: int | None = None
                    if raw_picked is not None and not isinstance(raw_picked, bool):
                        try:
                            picked_id = int(raw_picked)
                        except (TypeError, ValueError):
                            picked_id = None
                    for sim, vid, name, color, _m in scored:
                        if picked_id is not None and vid == picked_id:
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

        # 3) If LLM was unavailable/inconclusive, still accept a clear-margin multi-candidate match
        if track_id not in results and best_sim >= 0.56 and len(scored) >= 2 and margin >= 0.12:
            results[track_id] = TrackMatchResult(
                track_id=track_id,
                vtuber_id=best_vid,
                vtuber_name=best_name,
                primary_color=best_color,
                score=round(best_sim, 4),
                method="voiceprint",
            )

        if track_id not in results:
            results[track_id] = TrackMatchResult(
                track_id=track_id,
                score=round(best_sim, 4),
                method="unmatched",
            )

    return results


def resolve_collab_track_identities(
    *,
    document: Mapping[str, Any],
    media_path: Path,
    voiceprint_bank: Sequence[VoiceprintEntry],
    detection: EngineDetectionResult,
    mentioned_text: str = "",
    adapter: SubtitleEngineAdapter | None = None,
    embedding_extractor: Callable[[Path, float, float], list[float]] | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[dict[str, tuple[str, str]], dict[str, list[float]]]:
    """Extract multi-utterance track voiceprints and return `(track_speaker_colors, track_embeddings)`."""
    tracks = list(document.get("tracks") or [])
    if not tracks or not media_path.is_file():
        return {}, {}

    # Pre-index non-OCR intervals per track so we pick clean solo segments without cross-talk
    all_track_intervals: dict[str, list[tuple[float, float]]] = {}
    main_ivs = [
        (float(s.get("t0", 0.0)), float(s.get("t1", 0.0)))
        for s in (document.get("subtitles") or [])
        if float(s.get("t1", 0.0)) > float(s.get("t0", 0.0))
    ]
    if main_ivs:
        all_track_intervals["__main__"] = main_ivs
    for track in tracks:
        tid = str(track.get("id") or "")
        if not tid or tid.startswith("ocr"):
            continue
        ivs = [
            (float(s.get("t0", 0.0)), float(s.get("t1", 0.0)))
            for s in (track.get("segs") or [])
            if float(s.get("t1", 0.0)) > float(s.get("t0", 0.0))
        ]
        if ivs:
            all_track_intervals[tid] = ivs

    track_embeddings: dict[str, list[float]] = {}
    track_samples: dict[str, list[str]] = {}

    with tempfile.TemporaryDirectory(prefix="ay_vp_") as tmpdir:
        tmp_root = Path(tmpdir)
        wav_groups: dict[str, list[Path]] = {}
        for t_idx, track in enumerate(tracks):
            tid = str(track.get("id") or "")
            if not tid or tid.startswith("ocr"):
                continue
            segs = list(track.get("segs") or [])
            if not segs:
                continue
            other_ivs: list[tuple[float, float]] = []
            for otid, olist in all_track_intervals.items():
                if otid != tid:
                    other_ivs.extend(olist)
            other_ivs.sort(key=lambda iv: iv[0])

            clips = pick_representative_segments_for_track(segs, other_intervals=other_ivs, max_clips=6)
            if not clips:
                continue
            track_samples[tid] = [
                str(s.get("zh") or s.get("ja") or "").strip()
                for s in segs[:6]
                if str(s.get("zh") or s.get("ja") or "").strip()
            ]
            if embedding_extractor is not None:
                vecs: list[list[float]] = []
                for t0, dur in clips:
                    try:
                        vecs.append(embedding_extractor(media_path, t0, dur))
                    except Exception:  # noqa: BLE001
                        continue
                if vecs:
                    track_embeddings[tid] = average_embeddings(vecs)
            else:
                extracted: list[Path] = []
                for c_idx, (t0, dur) in enumerate(clips):
                    try:
                        wav = extract_wav_clip(
                            media_path,
                            tmp_root / f"trk_{t_idx}_{c_idx}.wav",
                            start_sec=t0,
                            duration_sec=dur,
                            ffmpeg_bin=ffmpeg_bin,
                        )
                        extracted.append(wav)
                    except Exception:  # noqa: BLE001
                        continue
                if extracted:
                    wav_groups[tid] = extracted

        if wav_groups and embedding_extractor is None:
            batch_vecs = extract_embeddings_batch_via_nonoka(wav_groups, detection)
            if batch_vecs:
                track_embeddings.update(batch_vecs)
            else:
                # Fallback to per-clip extraction across all clips if batch subprocess fails
                for tid, wavs in wav_groups.items():
                    fb_vecs: list[list[float]] = []
                    for wp in wavs:
                        try:
                            fb_vecs.append(extract_embedding_via_nonoka(wp, detection))
                        except Exception:  # noqa: BLE001
                            continue
                    if fb_vecs:
                        track_embeddings[tid] = average_embeddings(fb_vecs)

    if not voiceprint_bank:
        return {}, track_embeddings

    matches = match_tracks_to_vtubers(
        track_embeddings=track_embeddings,
        track_sample_lines=track_samples,
        voiceprint_bank=voiceprint_bank,
        mentioned_text=mentioned_text,
        adapter=adapter,
    )
    colors = {
        tid: (m.vtuber_name, m.primary_color)
        for tid, m in matches.items()
        if m.vtuber_id is not None and m.primary_color
    }
    return colors, track_embeddings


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
    colors, _ = resolve_collab_track_identities(
        document=document,
        media_path=media_path,
        voiceprint_bank=voiceprint_bank,
        detection=detection,
        mentioned_text=mentioned_text,
        adapter=adapter,
        embedding_extractor=embedding_extractor,
        ffmpeg_bin=ffmpeg_bin,
    )
    return colors
