"""AI subtitle timeline summarization, progress-bar chapter normalization, and OpenAI-compatible LLM client.

Produces dual-layer jumpable timelines from Auto-Yaki's post-cut remapped subtitles:
1. Fine-grained `items[]` (e.g. all Q1..Q30 questions or collab highlights) -> Bilibili pinned comment.
2. Coarse-grained `chapters[]` (3..12 progress-bar segments, 00:00-aligned) -> Bilibili ViewPoints / copyable chapters.

Strictly opt-in (`enabled=False` by default) and isolated from existing metadata/render/upload flows.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..adapters.base import SubtitleEngineAdapter
from ..adapters.finesub_adapter import parse_srt_to_edit_document
from ..system.diagnostics import redact_text
from ..system.proxy import apply_httpx_proxy_kwargs
from .metadata import extract_json_object, load_info_json
from .nonoka_sync import (
    compute_document_hash,
    compute_pieces_hash,
    load_render_plan,
    remap_document_for_pieces,
    src_to_out,
)

TIMELINE_SUMMARY_FILE = "timeline_summary.json"
MAX_BILI_COMMENT_CHARS = 1000
NONOKA_SAFE_PROMPT_BYTES = 150_000
CUSTOM_OPENAI_SAFE_PROMPT_BYTES = 260_000

_ASS_TAG_RE = re.compile(r"\{[^{}]*\}")
_LEADING_TS_RE = re.compile(r"^(?:\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*[-—–|:：]?\s*)+")
_TS_PARSE_RE = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.,]\d+)?")
_CHAPTER_BAD_CHARS_RE = re.compile(r"[\r\n\t:：]+")
_GENERIC_SPEAKER_NAMES = {"", "主说话人", "说话人", "speaker", "main", "unknown", "未知"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def format_bili_timestamp(seconds: float | int) -> str:
    """Format seconds using strict ASCII half-width `:` (`MM:SS` under 1h, `HH:MM:SS` at >=1h)."""
    total = max(0, int(round(float(seconds or 0))))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh > 0:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def parse_timestamp_sec(raw: Any) -> int | None:
    """Parse `MM:SS`, `HH:MM:SS`, or numeric seconds into non-negative integer seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return max(0, int(round(val))) if math.isfinite(val) else None
    text = str(raw).strip().replace("：", ":")
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return max(0, int(round(float(text))))
    m = _TS_PARSE_RE.search(text)
    if not m:
        return None
    h = int(m.group(1)) if m.group(1) is not None else 0
    mins = int(m.group(2))
    secs = int(m.group(3))
    return max(0, h * 3600 + mins * 60 + secs)


# ------------------------------------------------------------------
# Configuration Models & Override Resolution
# ------------------------------------------------------------------
class TimelineConfig(BaseModel):
    """Global opt-in configuration persisted under `app_settings['timeline']`."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    auto_generate_on_post_process: bool = True
    default_mode: Literal["auto", "qa_list", "highlights"] = "auto"
    min_duration_sec: int = Field(default=300, ge=0, le=7200)
    lead_in_sec: int = Field(default=1, ge=0, le=5)
    use_youtube_chapters: bool = True
    llm_role: Literal["general_capable", "lightweight"] = "general_capable"

    # LLM routing: defaults to Nonoka sidecar, with optional custom OpenAI-compatible endpoint
    # (essential for standalone FineSub CLI users or decoupled long-context models).
    llm_provider_mode: Literal["nonoka_first", "custom_openai", "nonoka_only"] = "nonoka_first"
    custom_llm_base_url: str = ""
    custom_llm_api_key: str = ""
    custom_llm_model: str = ""
    custom_llm_timeout_sec: int = Field(default=180, ge=15, le=600)

    # Channel 1: Bilibili Pinned Comment ("空降目录")
    auto_post_comment: bool = False
    auto_pin_comment: bool = True
    comment_overflow_policy: Literal["split_reply", "compact"] = "split_reply"
    comment_header: str = "📌 本期空降目录（AI 自动整理，点击时间跳转）"
    comment_max_wait_hours: int = Field(default=72, ge=1, le=168)

    # Channel 2: Bilibili Progress-Bar Chapters ("分段看点")
    enable_chapters: bool = False
    auto_submit_chapters: bool = False
    chapters_max_count: int = Field(default=8, ge=2, le=12)
    chapters_min_gap_sec: int = Field(default=30, ge=5, le=300)
    chapters_max_title_len: int = Field(default=12, ge=4, le=20)
    chapters_merge_qa: bool = True

    # Channel 3: Optional Description Outline
    include_in_desc: bool = False


_TEMPLATE_OVERRIDE_KEYS = frozenset(
    {
        "enabled",
        "auto_generate_on_post_process",
        "default_mode",
        "min_duration_sec",
        "auto_post_comment",
        "auto_pin_comment",
        "enable_chapters",
        "auto_submit_chapters",
        "include_in_desc",
    }
)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if val is None or val == "":
        return default
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def normalize_timeline_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize global `app_settings['timeline']` payload."""
    data = dict(raw) if isinstance(raw, Mapping) else {}
    mode = str(data.get("default_mode") or "auto").strip().lower()
    if mode not in {"auto", "qa_list", "highlights"}:
        mode = "auto"
    llm_role = str(data.get("llm_role") or "general_capable").strip().lower()
    if llm_role not in {"general_capable", "lightweight"}:
        llm_role = "general_capable"
    provider_mode = str(data.get("llm_provider_mode") or "nonoka_first").strip().lower()
    if provider_mode not in {"nonoka_first", "custom_openai", "nonoka_only"}:
        provider_mode = "nonoka_first"
    overflow = str(data.get("comment_overflow_policy") or "split_reply").strip().lower()
    if overflow not in {"split_reply", "compact"}:
        overflow = "split_reply"

    base_url = str(data.get("custom_llm_base_url") or "").strip()
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise ValueError("自定义 LLM 接口地址必须以 http:// 或 https:// 开头")

    cfg = TimelineConfig(
        enabled=bool(data.get("enabled", False)),
        auto_generate_on_post_process=bool(data.get("auto_generate_on_post_process", True)),
        default_mode=mode,  # type: ignore[arg-type]
        min_duration_sec=_clamp_int(data.get("min_duration_sec"), 300, 0, 7200),
        lead_in_sec=_clamp_int(data.get("lead_in_sec"), 1, 0, 5),
        use_youtube_chapters=bool(data.get("use_youtube_chapters", True)),
        llm_role=llm_role,  # type: ignore[arg-type]
        llm_provider_mode=provider_mode,  # type: ignore[arg-type]
        custom_llm_base_url=base_url[:500],
        custom_llm_api_key=str(data.get("custom_llm_api_key") or "").strip()[:500],
        custom_llm_model=str(data.get("custom_llm_model") or "").strip()[:200],
        custom_llm_timeout_sec=_clamp_int(data.get("custom_llm_timeout_sec"), 180, 15, 600),
        auto_post_comment=bool(data.get("auto_post_comment", False)),
        auto_pin_comment=bool(data.get("auto_pin_comment", True)),
        comment_overflow_policy=overflow,  # type: ignore[arg-type]
        comment_header=str(
            data["comment_header"]
            if "comment_header" in data and data["comment_header"] is not None
            else "📌 本期空降目录（AI 自动整理，点击时间跳转）"
        ).strip()[:120],
        comment_max_wait_hours=_clamp_int(data.get("comment_max_wait_hours"), 72, 1, 168),
        enable_chapters=bool(data.get("enable_chapters", False)),
        auto_submit_chapters=bool(data.get("auto_submit_chapters", False)),
        chapters_max_count=_clamp_int(data.get("chapters_max_count"), 8, 2, 12),
        chapters_min_gap_sec=_clamp_int(data.get("chapters_min_gap_sec"), 30, 5, 300),
        chapters_max_title_len=_clamp_int(data.get("chapters_max_title_len"), 12, 4, 20),
        chapters_merge_qa=bool(data.get("chapters_merge_qa", True)),
        include_in_desc=bool(data.get("include_in_desc", False)),
    )
    return cfg.model_dump()


def normalize_timeline_override(raw: Any) -> dict[str, Any] | None:
    """Validate optional per-template override dict (returns None if empty)."""
    if raw is None or not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if k not in _TEMPLATE_OVERRIDE_KEYS or v is None:
            continue
        if k == "default_mode":
            m = str(v).strip().lower()
            if m in {"auto", "qa_list", "highlights"}:
                out[k] = m
        elif k == "min_duration_sec":
            out[k] = _clamp_int(v, 300, 0, 7200)
        else:
            out[k] = bool(v)
    return out or None


def resolve_effective_timeline_config(
    global_raw: Any,
    template_override: Mapping[str, Any] | None = None,
) -> TimelineConfig:
    """Merge global `timeline` setting with an optional publish-template override."""
    merged = normalize_timeline_config(global_raw)
    clean_ov = normalize_timeline_override(template_override)
    if clean_ov:
        merged.update(clean_ov)
    # Guard dependent toggles so disabled parent features never auto-fire sub-actions
    if not merged.get("enable_chapters"):
        merged["auto_submit_chapters"] = False
    return TimelineConfig(**merged)


# ------------------------------------------------------------------
# Structured Timeline Output Models
# ------------------------------------------------------------------
class TimelineItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    seg_id: int | None = None
    start_sec: int = Field(default=0, ge=0)
    end_sec: int | None = Field(default=None, ge=0)
    label: str = Field(min_length=1, max_length=120)
    detail: str = Field(default="", max_length=160)
    importance: int = Field(default=3, ge=1, le=5)
    selected: bool = True


class TimelineChapter(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    from_sec: int = Field(default=0, ge=0)
    to_sec: int = Field(default=0, ge=0)
    title: str = Field(min_length=1, max_length=40)
    selected: bool = True


class TimelinePublishOptions(BaseModel):
    model_config = ConfigDict(extra="ignore")

    auto_post_comment: bool = False
    auto_pin_comment: bool = True
    enable_chapters: bool = False
    auto_submit_chapters: bool = False
    comment_header: str = "📌 本期空降目录（AI 自动整理，点击时间跳转）"
    comment_overflow_policy: Literal["split_reply", "compact"] = "split_reply"


class TimelineSummaryDocument(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    mode: Literal["auto", "qa_list", "highlights"] = "auto"
    resolved_mode: Literal["qa_list", "highlights"] = "highlights"
    detected_type: str = ""
    custom_prompt: str = ""
    model_used: str = ""
    provider_used: str = ""
    doc_hash: str = ""
    video_edit_hash: str = ""
    effective_duration_sec: float = 0.0
    used_youtube_chapters: bool = False
    warnings: list[str] = Field(default_factory=list)
    items: list[TimelineItem] = Field(default_factory=list)
    chapters: list[TimelineChapter] = Field(default_factory=list)
    publish_options: TimelinePublishOptions = Field(default_factory=TimelinePublishOptions)
    generated_at: str = ""
    updated_at: str = ""


# ------------------------------------------------------------------
# Subtitle Loading, Remapping, and Utterance Compression
# ------------------------------------------------------------------
@dataclass
class Utterance:
    seg_id: int
    t0: float
    t1: float
    speaker: str
    text: str


def _clean_sub_text(raw: str) -> str:
    text = _ASS_TAG_RE.sub("", str(raw or ""))
    text = text.replace(r"\N", " ").replace(r"\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _parse_plan_pieces(plan: Mapping[str, Any] | None) -> list[tuple[float, float]]:
    if not isinstance(plan, Mapping):
        return []
    raw_pieces = plan.get("video_edit_pieces") or []
    pieces: list[tuple[float, float]] = []
    for p in raw_pieces:
        if isinstance(p, Mapping):
            try:
                t0 = float(p.get("t0", 0.0))
                t1 = float(p.get("t1", 0.0))
                if math.isfinite(t0) and math.isfinite(t1) and t1 > t0:
                    pieces.append((t0, t1))
            except (TypeError, ValueError):
                continue
    return pieces


def load_effective_subtitle_context(
    work_dir: Path,
    *,
    fallback_duration_sec: float = 0.0,
) -> dict[str, Any]:
    """Load post-cut remapped subtitle lines, hashes, and effective duration from `work_dir`.

    Always aligns timestamps to the rendered output timeline (remapping through Nonoka
    `video_edit_pieces` when present), never raw pre-cut coordinates.
    """
    plan = load_render_plan(work_dir) or {}
    pieces = _parse_plan_pieces(plan)
    video_edit_hash = str(plan.get("video_edit_hash") or (compute_pieces_hash(pieces) if pieces else ""))
    doc_hash = str(plan.get("doc_hash") or "")
    eff_dur = float(plan.get("effective_duration_sec") or fallback_duration_sec or 0.0)

    raw_entries: list[tuple[float, float, str, str]] = []
    cached_doc_path = work_dir / "nonoka_document.json"
    loaded_doc: dict[str, Any] | None = None
    if cached_doc_path.is_file():
        try:
            parsed = json.loads(cached_doc_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                loaded_doc = parsed
        except (OSError, json.JSONDecodeError):
            loaded_doc = None

    if loaded_doc is not None:
        if not doc_hash:
            doc_hash = compute_document_hash(loaded_doc)
        export_doc = remap_document_for_pieces(loaded_doc, pieces) if pieces else loaded_doc
        main_meta = export_doc.get("track_meta") or {}
        main_speaker = str(main_meta.get("name") or "").strip()
        for seg in export_doc.get("subtitles") or []:
            if not isinstance(seg, Mapping):
                continue
            txt = _clean_sub_text(str(seg.get("zh") or seg.get("ja") or ""))
            if not txt:
                continue
            t0 = max(0.0, float(seg.get("t0", 0.0) or 0.0))
            t1 = max(t0, float(seg.get("t1", t0) or t0))
            raw_entries.append((t0, t1, main_speaker, txt))
        for track in export_doc.get("tracks") or []:
            if not isinstance(track, Mapping):
                continue
            tid = str(track.get("id") or "")
            if tid.startswith("ocr"):
                continue
            spk = str(track.get("name") or tid).strip()
            for seg in track.get("segs") or []:
                if not isinstance(seg, Mapping):
                    continue
                txt = _clean_sub_text(str(seg.get("zh") or seg.get("ja") or ""))
                if not txt:
                    continue
                t0 = max(0.0, float(seg.get("t0", 0.0) or 0.0))
                t1 = max(t0, float(seg.get("t1", t0) or t0))
                raw_entries.append((t0, t1, spk, txt))

    if not raw_entries:
        srt_path = work_dir / "final.srt"
        if srt_path.is_file():
            try:
                srt_text = srt_path.read_text(encoding="utf-8-sig", errors="replace")
                srt_doc = parse_srt_to_edit_document(srt_text, video_id="local")
                if not doc_hash:
                    doc_hash = compute_document_hash(srt_doc)
                for seg in srt_doc.get("subtitles") or []:
                    txt = _clean_sub_text(str(seg.get("zh") or seg.get("ja") or ""))
                    if not txt:
                        continue
                    t0 = max(0.0, float(seg.get("t0", 0.0) or 0.0))
                    t1 = max(t0, float(seg.get("t1", t0) or t0))
                    raw_entries.append((t0, t1, "", txt))
            except OSError:
                pass

    raw_entries.sort(key=lambda r: (r[0], r[1]))
    if eff_dur <= 0.0 and raw_entries:
        eff_dur = max(r[1] for r in raw_entries)

    utterances = compress_subtitle_utterances(raw_entries)
    return {
        "utterances": utterances,
        "doc_hash": doc_hash,
        "video_edit_hash": video_edit_hash,
        "video_edit_pieces": pieces,
        "effective_duration_sec": round(eff_dur, 3),
        "raw_count": len(raw_entries),
    }


def compress_subtitle_utterances(
    raw_entries: Sequence[tuple[float, float, str, str]],
    *,
    max_gap_sec: float = 2.2,
    max_chars: int = 96,
    max_span_sec: float = 18.0,
) -> list[Utterance]:
    """Merge short consecutive utterances from the same speaker and assign 1-based `seg_id`s."""
    merged: list[list[Any]] = []
    distinct_speakers = {
        spk for _, _, spk, _ in raw_entries if spk and spk.lower() not in _GENERIC_SPEAKER_NAMES
    }
    include_speaker = len(distinct_speakers) >= 2

    for t0, t1, spk, txt in raw_entries:
        clean_spk = spk if (include_speaker and spk and spk.lower() not in _GENERIC_SPEAKER_NAMES) else ""
        if (
            merged
            and merged[-1][2] == clean_spk
            and (t0 - merged[-1][1]) <= max_gap_sec
            and (t1 - merged[-1][0]) <= max_span_sec
            and (len(merged[-1][3]) + 1 + len(txt)) <= max_chars
        ):
            merged[-1][1] = max(merged[-1][1], t1)
            merged[-1][3] = f"{merged[-1][3]} {txt}"
        else:
            merged.append([t0, t1, clean_spk, txt])

    return [
        Utterance(seg_id=idx + 1, t0=float(m[0]), t1=float(m[1]), speaker=str(m[2]), text=str(m[3]))
        for idx, m in enumerate(merged)
    ]


def format_utterance_line(u: Utterance) -> str:
    ts = format_bili_timestamp(u.t0)
    if u.speaker:
        return f"#{u.seg_id} [{ts}] {u.speaker}: {u.text}"
    return f"#{u.seg_id} [{ts}] {u.text}"


def extract_youtube_chapters(
    work_dir: Path,
    *,
    video_edit_pieces: Sequence[tuple[float, float]] = (),
    effective_duration_sec: float = 0.0,
) -> list[dict[str, Any]]:
    """Extract and remap optional YouTube `chapters` from `source.info.json`."""
    info = load_info_json(work_dir / "source.info.json")
    raw_chapters = info.get("chapters")
    if not isinstance(raw_chapters, list) or not raw_chapters:
        return []
    out: list[dict[str, Any]] = []
    for ch in raw_chapters:
        if not isinstance(ch, Mapping):
            continue
        title = str(ch.get("title") or "").strip()
        if not title:
            continue
        try:
            st = float(ch.get("start_time", 0.0) or 0.0)
            et = float(ch.get("end_time", st) or st)
        except (TypeError, ValueError):
            continue
        if video_edit_pieces:
            nst = src_to_out(video_edit_pieces, st)
            net = src_to_out(video_edit_pieces, et)
            if (net - nst) <= 1.0:
                continue
            st, et = nst, net
        if effective_duration_sec > 0 and st >= effective_duration_sec:
            continue
        out.append({"start_sec": int(round(max(0.0, st))), "end_sec": int(round(max(st, et))), "title": title})
    return out


# ------------------------------------------------------------------
# OpenAI-Compatible Client & LLM Provider Resolution
# ------------------------------------------------------------------
def _normalize_chat_completions_url(base_url: str) -> str:
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned.lower().startswith(("http://", "https://")):
        raise ValueError("自定义 LLM 接口地址必须以 http:// 或 https:// 开头")
    if cleaned.lower().endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def call_openai_compatible_llm(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
    temperature: float = 0.25,
    timeout_sec: float = 180.0,
    proxy: str = "",
) -> dict[str, Any]:
    """Invoke a standard OpenAI-compatible `/chat/completions` endpoint safely."""
    url = _normalize_chat_completions_url(base_url)
    clean_model = (model or "").strip()
    if not clean_model:
        raise ValueError("请填写自定义 LLM 模型名称（如 deepseek-chat / gemini-2.5-flash）")

    headers: dict[str, str] = {"Content-Type": "application/json"}
    clean_key = (api_key or "").strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"

    body: dict[str, Any] = {
        "model": clean_model,
        "messages": messages,
        "max_tokens": max(256, min(16384, int(max_tokens))),
        "temperature": max(0.0, min(1.5, float(temperature))),
    }
    client_kwargs: dict[str, Any] = {"timeout": float(timeout_sec), "follow_redirects": True, "headers": headers}
    apply_httpx_proxy_kwargs(client_kwargs, proxy)

    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.post(url, json=body)
            if resp.status_code >= 400:
                snippet = redact_text((resp.text or "").strip()[:300])
                raise RuntimeError(f"自定义 LLM 请求失败（HTTP {resp.status_code}）：{snippet or resp.reason_phrase}")
            payload = resp.json()
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"自定义 LLM 连接失败：{redact_text(str(exc))}") from exc

    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("自定义 LLM 返回缺少 choices 内容")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content_raw = msg.get("content") if isinstance(msg, dict) else ""
    if isinstance(content_raw, list):
        parts = [str(p.get("text") or "") for p in content_raw if isinstance(p, dict)]
        content = "".join(parts)
    else:
        content = str(content_raw or "")
    return {
        "content": content.strip(),
        "model": str(payload.get("model") or clean_model),
        "provider": "custom_openai",
    }


LlmCallFn = Callable[[list[dict[str, str]], int, float], dict[str, Any]]


def resolve_timeline_llm_caller(
    cfg: TimelineConfig,
    *,
    adapter: SubtitleEngineAdapter | None = None,
    proxy: str = "",
) -> tuple[LlmCallFn, str, int]:
    """Return `(call_fn, provider_label, safe_prompt_bytes)` respecting `cfg.llm_provider_mode`."""
    has_custom = bool(cfg.custom_llm_base_url.strip() and cfg.custom_llm_model.strip())

    def _make_custom() -> tuple[LlmCallFn, str, int]:
        if not has_custom:
            raise RuntimeError(
                "未配置自定义 OpenAI-compatible 接口（需填写 Base URL 与模型名称）。"
                "若使用独立 FineSub CLI 模式，请先在「B 站投稿 → AI 时间轴设置」中填写自定义 LLM 接口。"
            )

        def _call(messages: list[dict[str, str]], max_tokens: int, temperature: float) -> dict[str, Any]:
            return call_openai_compatible_llm(
                base_url=cfg.custom_llm_base_url,
                api_key=cfg.custom_llm_api_key,
                model=cfg.custom_llm_model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_sec=float(cfg.custom_llm_timeout_sec),
                proxy=proxy,
            )

        return _call, "custom_openai", CUSTOM_OPENAI_SAFE_PROMPT_BYTES

    def _make_nonoka() -> tuple[LlmCallFn, str, int]:
        assert adapter is not None

        def _call(messages: list[dict[str, str]], max_tokens: int, temperature: float) -> dict[str, Any]:
            resp = adapter.llm_complete(
                role=cfg.llm_role,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return {
                "content": str(resp.get("content") or "").strip(),
                "model": str(resp.get("model") or cfg.llm_role),
                "provider": "nonoka",
            }

        return _call, "nonoka", NONOKA_SAFE_PROMPT_BYTES

    if cfg.llm_provider_mode == "custom_openai":
        return _make_custom()

    nonoka_usable = adapter is not None and type(adapter).__name__ != "FinesubExternalAdapter"
    if nonoka_usable:
        return _make_nonoka()

    if cfg.llm_provider_mode == "nonoka_first" and has_custom:
        return _make_custom()

    if cfg.llm_provider_mode == "nonoka_only":
        raise RuntimeError("当前未连接可用的 Nonoka Sub X LLM 路由（请检查 Nonoka 就绪状态或关闭 Nonoka 桌面端后重试）")
    raise RuntimeError(
        "当前无法调用 Nonoka LLM（如正在使用独立 FineSub CLI 或打开了 Nonoka 桌面端），"
        "请在「B 站投稿 → AI 时间轴设置」中配置自定义 OpenAI-compatible 接口作为兜底。"
    )


# ------------------------------------------------------------------
# Prompt Builders & Map-Reduce Windowing
# ------------------------------------------------------------------
def _build_window_chunks(
    utterances: Sequence[Utterance],
    *,
    max_bytes: int,
    overlap_sec: float = 150.0,
) -> list[list[Utterance]]:
    """Partition utterances into byte-safe windows with time overlap to preserve cross-boundary topics."""
    if not utterances:
        return []
    total_bytes = sum(len(format_utterance_line(u).encode("utf-8")) + 1 for u in utterances)
    if total_bytes <= max_bytes:
        return [list(utterances)]

    target_bytes = max(20_000, int(max_bytes * 0.72))
    windows: list[list[Utterance]] = []
    start_idx = 0
    n = len(utterances)
    while start_idx < n:
        cur: list[Utterance] = []
        cur_bytes = 0
        idx = start_idx
        while idx < n:
            u = utterances[idx]
            ln_bytes = len(format_utterance_line(u).encode("utf-8")) + 1
            if cur and (cur_bytes + ln_bytes) > target_bytes:
                break
            cur.append(u)
            cur_bytes += ln_bytes
            idx += 1
        windows.append(cur)
        if idx >= n:
            break
        # Backtrack `overlap_sec` for the next window while guaranteeing forward progress
        cutoff_t = cur[-1].t0 - overlap_sec
        next_start = idx
        while next_start > start_idx + 1 and utterances[next_start - 1].t0 >= cutoff_t:
            next_start -= 1
        start_idx = max(start_idx + 1, next_start)
    return windows


_BILI_COMMENT_SAFE_WORDING_RULE = (
    "【B 站评论区合规避敏要求（非常重要，防止被系统静默吞评）】\n"
    "- 严禁使用易触发 B 站评论审核或吞评的字眼：包括「杀、反杀、死、毒、血、枪、炸、暴力、破防、愤怒、辱骂」等激进/暴力/负向词，以及政治历史敏感词、低俗词、外部网址或引流联系方式。\n"
    "- 若直播原话或游戏/杂谈梗中出现这类词，必须自动改写为温和、轻松、口语化的替代词（例如：「反杀」→「拿捏/反制/逆转」，「笑死/社死」→「笑到不行/当场尴尬」，「破防」→「绷不住/心态小崩」，「拼身体/拼命」→「豁出去/硬核挑战」）。\n"
    "- 语言简洁通顺、自然有趣，避免堆砌感叹号或生硬符号。"
)


def _mode_guidance_text(mode: str) -> str:
    if mode == "qa_list":
        return (
            "【提取模式：问答/条目逐项（qa_list）】\n"
            "- 目标是高召回、按顺序完整列出视频中的每一个问题、棉花糖、曲目或明确条目（例如 30 问杂谈需尽量逐题列出 Q1~Q30）。\n"
            "- 时间点必须锚定在「开始念出该问题/切入该条目」的那一行字幕编号 `seg_id`。\n"
            "- 严格忠实于字幕实际出现的内容，禁止编造未出现的题号；若发现明显跳号或漏答，请在 `warnings` 中提示人工核对。\n"
            "- `label` 简洁清晰（例如 `Q1 最喜欢的食物`），`detail` 可选写一句 ≤18 字的趣味亮点或留空。"
        )
    if mode == "highlights":
        return (
            "【提取模式：自由话题/联动高光（highlights）】\n"
            "- 目标是筛选观众最想点击空降的 6~18 个核心话题、搞笑名场面、整活或精彩互动，主动跳过无聊的水话、设备调试和长时间沉默。\n"
            "- 若字幕包含说话人名字，请在标题或亮点中自然体现「谁吐槽了谁 / 谁发起的话题」，保留圈内梗和喜剧效果。\n"
            "- 时间点锚定在该话题/高光正式切入的那一行字幕编号 `seg_id`，并为每条打 1~5 分兴趣度（importance）。"
        )
    return (
        "【提取模式：自动识别（auto）】\n"
        "- 先根据标题、原简介与字幕结构判断内容属于 `qa_list`（如 30 问/50 问/棉花糖读信/歌回/排行榜等明确条目结构）还是 `highlights`（日常杂谈/多人联动/游戏实况）。\n"
        "- 若为 `qa_list`：高召回逐项列出每个问题/曲目，忠实于字幕不臆造跳号，并在 `resolved_mode` 填 `qa_list`。\n"
        "- 若为 `highlights`：提炼 6~18 个观众感兴趣的话题或名场面，过滤水话，并在 `resolved_mode` 填 `highlights`。"
    )


def _build_single_pass_messages(
    *,
    transcript_text: str,
    title: str,
    orig_desc: str,
    vtuber_names: Sequence[str],
    duration_sec: float,
    mode: str,
    custom_prompt: str,
    enable_chapters: bool,
    chapters_max_count: int,
    chapters_max_title_len: int,
    chapters_merge_qa: bool,
    yt_chapters: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    vtb_str = "、".join(n for n in vtuber_names if n) or "(未指定)"
    dur_str = format_bili_timestamp(duration_sec)
    yt_block = ""
    if yt_chapters:
        yt_lines = "\n".join(
            f"- {format_bili_timestamp(c['start_sec'])} {c['title']}" for c in yt_chapters[:40]
        )
        yt_block = f"\n原视频 YouTube 参考章节（可参考并结合字幕翻译/校准时间）：\n{yt_lines}\n"
    custom_block = f"\n用户补充要求：{custom_prompt.strip()[:400]}\n" if custom_prompt.strip() else ""
    chapters_rule = ""
    if enable_chapters:
        merge_hint = (
            "若属于 30 问等多条目内容，请将相邻问题按主题归并为 4~8 个大段（如 `Q1-Q6 个人偏好`）填入 `chapters`，同时在 `items` 中保留逐题明细。"
            if chapters_merge_qa
            else ""
        )
        chapters_rule = (
            f"\n【进度条分段看点（chapters）要求】\n"
            f"- 额外输出 `chapters` 数组（3~{chapters_max_count} 段粗粒度大章节），第一段从视频开头开始。\n"
            f"- 每段 `title` 严格控制在 {chapters_max_title_len} 字以内，不要包含冒号或换行。\n"
            f"- {merge_hint}\n"
        )

    system_msg = (
        "你是专业的 VTuber B 站熟肉空降目录整理助手。"
        "你必须严格只输出一个合法 JSON 对象，不要输出任何额外解释。"
        "文案需简洁易懂、自然有趣、适合 B 站评论区公开展示，并严格避开易触发 B 站静默吞评的敏感词、暴力/激进字眼与外链。"
    )
    user_msg = (
        f"请阅读以下带行号和时间戳的中文字幕，整理可供 B 站观众直接点击空降的话题/事件目录。\n\n"
        f"视频标题：{title}\n"
        f"参与 VTB：{vtb_str}\n"
        f"视频有效总时长：{dur_str}\n"
        f"{yt_block}"
        f"{custom_block}\n"
        f"{_mode_guidance_text(mode)}\n"
        f"{_BILI_COMMENT_SAFE_WORDING_RULE}\n"
        f"{chapters_rule}\n"
        "严格返回如下 JSON 结构：\n"
        "{\n"
        '  "resolved_mode": "qa_list" | "highlights",\n'
        '  "detected_type": "例如：30问杂谈 / 双人联动杂谈 / 棉花糖读信 / 游戏实况",\n'
        '  "items": [\n'
        "    {\n"
        '      "seg_id": 12,\n'
        '      "time": "02:15",\n'
        '      "label": "简洁话题或问题标题（不含时间戳，建议 4~22 字）",\n'
        '      "detail": "可选一句看点/梗补充（≤18字，可留空）",\n'
        '      "importance": 4\n'
        "    }\n"
        "  ],\n"
        '  "chapters": [\n'
        '    {"seg_id": 1, "time": "00:00", "title": "开场闲聊"}\n'
        "  ],\n"
        '  "warnings": []\n'
        "}\n\n"
        "注意：\n"
        "1. `seg_id` 必须严格取自下方字幕中真实存在的 `#编号`（用于代码精确回查时间，切勿编造）。\n"
        "2. `items` 按时间先后升序排列，不要重复相邻同一话题。\n"
        "3. `orig_desc` 仅作背景参考："
        f"{(orig_desc or '')[:500]}\n\n"
        "──────── 字幕内容 ────────\n"
        f"{transcript_text}"
    )
    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]


def _build_map_messages(
    *,
    window_index: int,
    window_total: int,
    transcript_text: str,
    title: str,
    vtuber_names: Sequence[str],
    mode: str,
    custom_prompt: str,
) -> list[dict[str, str]]:
    vtb_str = "、".join(n for n in vtuber_names if n) or "(未指定)"
    custom_block = f"\n用户补充要求：{custom_prompt.strip()[:300]}\n" if custom_prompt.strip() else ""
    return [
        {
            "role": "system",
            "content": (
                "你是 VTuber 直播字幕分段提取助手，只输出合法 JSON，不编造字幕中不存在的编号或问题。"
                "措辞简洁温和，避开易触发 B 站审核吞评的暴力、激进或敏感字眼。"
            ),
        },
        {
            "role": "user",
            "content": (
                f"这是长视频《{title}》（参与 VTB：{vtb_str}）的第 {window_index}/{window_total} 段字幕。\n"
                f"{_mode_guidance_text(mode)}\n"
                f"{_BILI_COMMENT_SAFE_WORDING_RULE}{custom_block}\n"
                "请提取本段内出现的所有明确问答条目或值得空降的话题/高光，严格返回 JSON：\n"
                '{"detected_type": "...", "candidates": [{"seg_id": 12, "time": "02:15", "label": "...", "detail": "...", "importance": 4}]}\n\n'
                "──────── 本段字幕 ────────\n"
                f"{transcript_text}"
            ),
        },
    ]


def _build_reduce_messages(
    *,
    candidates: Sequence[Mapping[str, Any]],
    title: str,
    vtuber_names: Sequence[str],
    duration_sec: float,
    mode: str,
    custom_prompt: str,
    enable_chapters: bool,
    chapters_max_count: int,
    chapters_max_title_len: int,
    chapters_merge_qa: bool,
    yt_chapters: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    vtb_str = "、".join(n for n in vtuber_names if n) or "(未指定)"
    dur_str = format_bili_timestamp(duration_sec)
    yt_block = ""
    if yt_chapters:
        yt_lines = "\n".join(f"- {format_bili_timestamp(c['start_sec'])} {c['title']}" for c in yt_chapters[:40])
        yt_block = f"\n原视频 YouTube 参考章节：\n{yt_lines}\n"
    custom_block = f"\n用户补充要求：{custom_prompt.strip()[:400]}\n" if custom_prompt.strip() else ""
    chapters_rule = ""
    if enable_chapters:
        merge_hint = (
            "若属于 30 问等多条目内容，请将相邻问题按主题归并为 4~8 个大段填入 `chapters`。"
            if chapters_merge_qa
            else ""
        )
        chapters_rule = (
            f"\n同时输出 `chapters`（3~{chapters_max_count} 个粗粒度进度条大章节，每段标题 ≤{chapters_max_title_len} 字，不含冒号）。{merge_hint}\n"
        )
    cand_json = json.dumps(list(candidates), ensure_ascii=False, indent=1)
    return [
        {
            "role": "system",
            "content": (
                "你是 VTuber B 站空降目录汇总整理助手，只输出合法 JSON。"
                "文案需简洁通顺、温和自然，严格避开易触发 B 站审核吞评的暴力/激进字眼、敏感词与外链，并保持原 `seg_id` 不篡改。"
            ),
        },
        {
            "role": "user",
            "content": (
                f"以下是长视频《{title}》（参与 VTB：{vtb_str}，总时长 {dur_str}）各分段提取出的候选事件（相邻窗口存在重叠）。\n"
                "请你完成：\n"
                "1. 去重并合并跨窗口被拆开的同一话题/同一问题（保留更早开始的那个 `seg_id`）；\n"
                "2. 按时间先后排序，若为问答/30问模式保留全部独立问题并检查是否有跳号写入 `warnings`；若为日常联动模式择优保留 8~20 个最有意思的话题/名场面；\n"
                f"3. 保持 `seg_id` 与候选完全一致。{chapters_rule}{yt_block}{custom_block}\n"
                f"{_BILI_COMMENT_SAFE_WORDING_RULE}\n"
                '严格输出 JSON：{"resolved_mode": "qa_list"|"highlights", "detected_type": "...", '
                '"items": [{"seg_id": 12, "time": "02:15", "label": "...", "detail": "...", "importance": 4}], '
                '"chapters": [{"seg_id": 1, "time": "00:00", "title": "..."}], "warnings": []}\n\n'
                f"候选列表：\n{cand_json}"
            ),
        },
    ]


# ------------------------------------------------------------------
# Anchoring, Normalization & Formatting (1000-char Comment + Chapters)
# ------------------------------------------------------------------
def _sanitize_label(raw: str, *, max_len: int = 80) -> str:
    txt = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    txt = _LEADING_TS_RE.sub("", txt).strip()
    txt = re.sub(r"\s+", " ", txt)
    return txt[:max_len].strip()


def _sanitize_chapter_title(raw: str, *, max_len: int = 12) -> str:
    txt = _CHAPTER_BAD_CHARS_RE.sub(" ", str(raw or "")).strip()
    txt = _LEADING_TS_RE.sub("", txt).strip()
    txt = re.sub(r"\s+", " ", txt)
    if len(txt) > max_len:
        txt = txt[:max_len].strip()
    return txt or "精彩片段"


def anchor_and_normalize_items(
    raw_items: Sequence[Mapping[str, Any]],
    *,
    utterances_by_id: Mapping[int, Utterance],
    duration_sec: float,
    lead_in_sec: int = 1,
) -> list[TimelineItem]:
    """Resolve LLM items to exact subtitle timestamps via `seg_id`, clamp, sort, and deduplicate."""
    dur_int = max(0, int(math.floor(duration_sec))) if duration_sec > 0 else 0
    lead = max(0, min(5, int(lead_in_sec)))
    resolved: list[TimelineItem] = []

    for idx, entry in enumerate(raw_items or ()):
        if not isinstance(entry, Mapping):
            continue
        label = _sanitize_label(str(entry.get("label") or entry.get("title") or ""), max_len=90)
        if not label:
            continue
        detail = _sanitize_label(str(entry.get("detail") or ""), max_len=120)
        if detail and detail == label:
            detail = ""

        raw_seg_id = entry.get("seg_id")
        seg_id: int | None = None
        if raw_seg_id is not None and not isinstance(raw_seg_id, bool):
            try:
                cand_id = int(str(raw_seg_id).lstrip("#").strip())
                if cand_id in utterances_by_id:
                    seg_id = cand_id
            except (TypeError, ValueError):
                seg_id = None

        start_sec: int | None = None
        if seg_id is not None:
            u = utterances_by_id[seg_id]
            start_sec = max(0, int(math.floor(u.t0)) - (lead if u.t0 >= lead + 2 else 0))
        else:
            parsed_t = parse_timestamp_sec(entry.get("start_sec") if "start_sec" in entry else entry.get("time"))
            if parsed_t is not None:
                start_sec = max(0, parsed_t)
        if start_sec is None:
            continue
        if dur_int > 0:
            start_sec = min(start_sec, max(0, dur_int - 1))

        imp = _clamp_int(entry.get("importance"), 3, 1, 5)
        selected = bool(entry.get("selected", True))
        item_id = str(entry.get("id") or f"it_{idx + 1}").strip() or f"it_{idx + 1}"
        resolved.append(
            TimelineItem(
                id=item_id,
                seg_id=seg_id,
                start_sec=start_sec,
                end_sec=None,
                label=label,
                detail=detail,
                importance=imp,
                selected=selected,
            )
        )

    resolved.sort(key=lambda x: (x.start_sec, x.seg_id or 0))
    deduped: list[TimelineItem] = []
    for item in resolved:
        if deduped:
            prev = deduped[-1]
            same_window = abs(item.start_sec - prev.start_sec) <= 4
            same_label = item.label.lower() == prev.label.lower()
            if same_label or (same_window and (item.label in prev.label or prev.label in item.label)):
                if item.importance > prev.importance:
                    deduped[-1] = item
                continue
        deduped.append(item)

    # Backfill end_sec from next item's start_sec
    for i, item in enumerate(deduped):
        item.id = f"it_{i + 1}"
        if i + 1 < len(deduped):
            item.end_sec = max(item.start_sec, deduped[i + 1].start_sec)
        elif dur_int > 0:
            item.end_sec = max(item.start_sec, dur_int)
    return deduped


def normalize_chapters(
    raw_chapters: Sequence[Mapping[str, Any] | TimelineChapter],
    *,
    fallback_items: Sequence[TimelineItem] = (),
    utterances_by_id: Mapping[int, Utterance] | None = None,
    duration_sec: float = 0.0,
    max_count: int = 8,
    min_gap_sec: int = 30,
    max_title_len: int = 12,
    resolved_mode: str = "highlights",
    merge_qa: bool = True,
) -> list[TimelineChapter]:
    """Normalize Bilibili progress-bar chapters (`00:00`-aligned, gap-safe, non-overlapping, clamped)."""
    dur_int = max(0, int(math.floor(duration_sec))) if duration_sec > 0 else 0
    if dur_int <= 0 and fallback_items:
        dur_int = max(it.end_sec or (it.start_sec + 60) for it in fallback_items)
    eff_min_gap = max(5, int(min_gap_sec))
    eff_max_count = max(2, min(12, int(max_count)))
    eff_max_title = max(4, min(20, int(max_title_len)))
    u_map = utterances_by_id or {}

    points: list[tuple[int, str, bool]] = []
    for ch in raw_chapters or ():
        if isinstance(ch, TimelineChapter):
            title = _sanitize_chapter_title(ch.title, max_len=eff_max_title)
            points.append((max(0, int(ch.from_sec)), title, bool(ch.selected)))
            continue
        if not isinstance(ch, Mapping):
            continue
        title = _sanitize_chapter_title(str(ch.get("title") or ch.get("content") or ch.get("label") or ""), max_len=eff_max_title)
        if not title:
            continue
        start_sec: int | None = None
        if "from_sec" in ch and ch["from_sec"] is not None:
            start_sec = parse_timestamp_sec(ch["from_sec"])
        elif "from" in ch and ch["from"] is not None:
            start_sec = parse_timestamp_sec(ch["from"])
        if start_sec is None and ch.get("seg_id") is not None:
            try:
                sid = int(str(ch["seg_id"]).lstrip("#").strip())
                if sid in u_map:
                    start_sec = max(0, int(math.floor(u_map[sid].t0)))
            except (TypeError, ValueError):
                pass
        if start_sec is None:
            start_sec = parse_timestamp_sec(ch.get("time") or ch.get("start_sec"))
        if start_sec is None:
            continue
        points.append((max(0, start_sec), title, bool(ch.get("selected", True))))

    # Synthesize chapters from `fallback_items` if LLM did not provide enough chapters
    if len(points) < 2 and fallback_items:
        selected_items = [it for it in fallback_items if it.selected] or list(fallback_items)
        if resolved_mode == "qa_list" and merge_qa and len(selected_items) > eff_max_count:
            # Group dense Q&A items into balanced thematic/range chunks (e.g. Q1-Q5, Q6-Q10...)
            target_groups = max(3, min(eff_max_count - 1, math.ceil(len(selected_items) / 5)))
            group_size = max(2, math.ceil(len(selected_items) / target_groups))
            points = []
            for g_start in range(0, len(selected_items), group_size):
                grp = selected_items[g_start : g_start + group_size]
                if not grp:
                    continue
                first_lbl = grp[0].label
                q_first = re.match(r"^(Q\d+|第\d+[问題题])", first_lbl, re.IGNORECASE)
                q_last = re.match(r"^(Q\d+|第\d+[问題题])", grp[-1].label, re.IGNORECASE)
                if q_first and q_last and len(grp) > 1:
                    raw_t = f"{q_first.group(1)}-{q_last.group(1)}"
                else:
                    raw_t = first_lbl
                points.append((grp[0].start_sec, _sanitize_chapter_title(raw_t, max_len=eff_max_title), True))
        else:
            # Pick up to `eff_max_count` highest-importance items, preserving chronological order
            ranked = sorted(selected_items, key=lambda x: (-x.importance, x.start_sec))[:eff_max_count]
            ranked.sort(key=lambda x: x.start_sec)
            points = [(it.start_sec, _sanitize_chapter_title(it.label, max_len=eff_max_title), True) for it in ranked]

    if not points:
        return []

    if dur_int > 0:
        points = [(min(max(0, t), max(0, dur_int - 5)), title, sel) for t, title, sel in points]
    points.sort(key=lambda p: p[0])

    # Ensure first chapter anchors at 00:00
    if points[0][0] >= max(10, eff_min_gap // 2):
        points.insert(0, (0, _sanitize_chapter_title("开场", max_len=eff_max_title), True))
    else:
        points[0] = (0, points[0][1], points[0][2])

    # Enforce minimum gap between adjacent chapters
    filtered: list[tuple[int, str, bool]] = [points[0]]
    for t, title, sel in points[1:]:
        if (t - filtered[-1][0]) < eff_min_gap:
            continue
        if dur_int > 0 and (dur_int - t) < 5:
            continue
        filtered.append((t, title, sel))

    # Clamp count to `eff_max_count` by keeping chapter 0 and evenly sampling remaining if exceeded
    while len(filtered) > eff_max_count:
        # Merge the two closest adjacent chapters (after index 0)
        best_idx = 1
        smallest_gap = float("inf")
        for i in range(1, len(filtered)):
            gap = filtered[i][0] - filtered[i - 1][0]
            if gap < smallest_gap:
                smallest_gap = gap
                best_idx = i
        filtered.pop(best_idx)

    if len(filtered) < 2:
        return []

    chapters: list[TimelineChapter] = []
    for i, (start_t, title, sel) in enumerate(filtered):
        if i + 1 < len(filtered):
            end_t = filtered[i + 1][0]
        else:
            end_t = max(start_t + 5, dur_int) if dur_int > 0 else (start_t + 60)
        chapters.append(
            TimelineChapter(
                id=f"ch_{i + 1}",
                from_sec=start_t,
                to_sec=end_t,
                title=title,
                selected=sel,
            )
        )
    return chapters


def format_item_line(item: TimelineItem, *, include_detail: bool = True) -> str:
    ts = format_bili_timestamp(item.start_sec)
    if include_detail and item.detail:
        return f"{ts} {item.label}（{item.detail}）"
    return f"{ts} {item.label}"


def render_comment_parts(
    items: Sequence[TimelineItem],
    *,
    header: str = "📌 本期空降目录（AI 自动整理，点击时间跳转）",
    overflow_policy: str = "split_reply",
    max_chars: int = MAX_BILI_COMMENT_CHARS,
) -> list[str]:
    """Render selected timeline items into 1..N Bilibili comment chunks, each strictly `<= max_chars`."""
    selected = [it for it in items if it.selected]
    if not selected:
        return []

    clean_header = (header or "").strip()
    full_lines = [format_item_line(it, include_detail=True) for it in selected]
    full_text = f"{clean_header}\n" + "\n".join(full_lines) if clean_header else "\n".join(full_lines)
    if len(full_text) <= max_chars:
        return [full_text]

    # Try dropping optional `detail` first to see if everything fits cleanly in ONE comment
    concise_lines = [format_item_line(it, include_detail=False) for it in selected]
    concise_text = f"{clean_header}\n" + "\n".join(concise_lines) if clean_header else "\n".join(concise_lines)
    if len(concise_text) <= max_chars:
        return [concise_text]

    if overflow_policy == "compact":
        # Pack as many concise lines as possible into one `<= max_chars` comment
        out_lines: list[str] = [clean_header] if clean_header else []
        used = len(clean_header)
        included = 0
        for line in concise_lines:
            clipped = line[:64]
            extra = (1 if out_lines else 0) + len(clipped)
            # Reserve room for trailing count note if more items remain
            reserve = 20 if included + 1 < len(concise_lines) else 0
            if used + extra + reserve > max_chars:
                break
            out_lines.append(clipped)
            used += extra
            included += 1
        omitted = len(concise_lines) - included
        if omitted > 0:
            tail = f"…（其余 {omitted} 条已精简）"
            if used + 1 + len(tail) <= max_chars:
                out_lines.append(tail)
        return ["\n".join(out_lines)[:max_chars]]

    # Default `split_reply`: split cleanly across root comment + UP continuation replies
    parts: list[str] = []
    cur_lines: list[str] = []
    cur_header = clean_header
    for line in concise_lines:
        safe_line = line[: max(40, max_chars - 40)]
        prefix_len = (len(cur_header) + 1) if cur_header else 0
        body_len = sum(len(x) for x in cur_lines) + max(0, len(cur_lines) - 1)
        next_extra = (1 if cur_lines else 0) + len(safe_line)
        if cur_lines and (prefix_len + body_len + next_extra) > max_chars:
            chunk = f"{cur_header}\n" + "\n".join(cur_lines) if cur_header else "\n".join(cur_lines)
            parts.append(chunk[:max_chars])
            cur_lines = [safe_line]
            cur_header = f"📌 空降目录（续 {len(parts)}）"
        else:
            cur_lines.append(safe_line)
    if cur_lines:
        chunk = f"{cur_header}\n" + "\n".join(cur_lines) if cur_header else "\n".join(cur_lines)
        parts.append(chunk[:max_chars])
    return parts


def render_chapters_copy_text(chapters: Sequence[TimelineChapter]) -> str:
    """Format progress-bar chapters for one-click copy into Bilibili Creator Center."""
    selected = [ch for ch in chapters if ch.selected]
    return "\n".join(f"{format_bili_timestamp(ch.from_sec)} {ch.title}" for ch in selected)


def render_desc_outline(
    items: Sequence[TimelineItem],
    chapters: Sequence[TimelineChapter] = (),
    *,
    max_chars: int = 450,
) -> str:
    """Build a compact outline suitable for optional `{timeline}` video description insertion."""
    lines: list[str] = []
    selected_ch = [ch for ch in chapters if ch.selected]
    if selected_ch:
        lines = [f"{format_bili_timestamp(ch.from_sec)} {ch.title}" for ch in selected_ch]
    else:
        selected_it = [it for it in items if it.selected]
        lines = [format_item_line(it, include_detail=False) for it in selected_it]
    if not lines:
        return ""
    header = "── 本期时间轴 ──"
    out = [header]
    used = len(header)
    for ln in lines:
        if used + 1 + len(ln) > max_chars:
            break
        out.append(ln)
        used += 1 + len(ln)
    return "\n".join(out) if len(out) > 1 else ""


# ------------------------------------------------------------------
# Disk Persistence & Stale Sync Detection
# ------------------------------------------------------------------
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


def load_timeline_summary(work_dir: Path) -> TimelineSummaryDocument | None:
    path = work_dir / TIMELINE_SUMMARY_FILE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return TimelineSummaryDocument(**raw)
    except Exception:  # noqa: BLE001
        return None


def save_timeline_summary(work_dir: Path, doc: TimelineSummaryDocument) -> Path:
    doc.updated_at = _utc_now_iso()
    if not doc.generated_at:
        doc.generated_at = doc.updated_at
    path = work_dir / TIMELINE_SUMMARY_FILE
    _atomic_write_json(path, doc.model_dump())
    return path


def inspect_timeline_staleness(work_dir: Path, doc: TimelineSummaryDocument | None) -> tuple[bool, str]:
    """Check whether subtitles or Nonoka video cuts changed since `timeline_summary.json` was generated."""
    if doc is None:
        return False, ""
    plan = load_render_plan(work_dir)
    if not plan:
        return False, ""
    cur_doc_hash = str(plan.get("doc_hash") or "")
    cur_edit_hash = str(plan.get("video_edit_hash") or "")
    if doc.video_edit_hash != cur_edit_hash and (doc.video_edit_hash or cur_edit_hash):
        return True, "检测到视频剪辑区间已变化，原时间轴可能存在偏移，建议重新生成。"
    if doc.doc_hash and cur_doc_hash and doc.doc_hash != cur_doc_hash:
        return True, "检测到字幕内容已更新，建议按需重新生成时间轴。"
    return False, ""


def serialize_timeline_response(
    doc: TimelineSummaryDocument | None,
    *,
    work_dir: Path,
    cfg: TimelineConfig,
    has_subtitles: bool,
    video_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the unified JSON response returned by `GET/POST/PUT /api/videos/{id}/timeline`."""
    stale, stale_reason = inspect_timeline_staleness(work_dir, doc)
    vf = video_fields or {}
    comment_parts: list[str] = []
    chapters_copy_text = ""
    desc_outline = ""
    if doc is not None:
        comment_parts = render_comment_parts(
            doc.items,
            header=doc.publish_options.comment_header,
            overflow_policy=doc.publish_options.comment_overflow_policy,
        )
        chapters_copy_text = render_chapters_copy_text(doc.chapters)
        desc_outline = render_desc_outline(doc.items, doc.chapters)

    return {
        "exists": doc is not None,
        "has_subtitles": has_subtitles,
        "stale": stale,
        "stale_reason": stale_reason,
        "summary": doc.model_dump() if doc is not None else None,
        "comment_parts": comment_parts,
        "comment_total_chars": sum(len(p) for p in comment_parts),
        "chapters_copy_text": chapters_copy_text,
        "desc_outline": desc_outline,
        "config_effective": {
            "enabled": cfg.enabled,
            "default_mode": cfg.default_mode,
            "auto_post_comment": cfg.auto_post_comment,
            "auto_pin_comment": cfg.auto_pin_comment,
            "enable_chapters": cfg.enable_chapters,
            "auto_submit_chapters": cfg.auto_submit_chapters,
            "chapters_max_count": cfg.chapters_max_count,
            "chapters_min_gap_sec": cfg.chapters_min_gap_sec,
            "chapters_max_title_len": cfg.chapters_max_title_len,
            "include_in_desc": cfg.include_in_desc,
            "llm_provider_mode": cfg.llm_provider_mode,
            "custom_llm_configured": bool(cfg.custom_llm_base_url.strip() and cfg.custom_llm_model.strip()),
        },
        "publish_state": {
            "comment_status": str(vf.get("timeline_comment_status") or ""),
            "comment_rpid": str(vf.get("timeline_comment_rpid") or ""),
            "comment_reply_rpid": str(vf.get("timeline_comment_reply_rpid") or ""),
            "comment_error": str(vf.get("timeline_comment_error") or ""),
            "chapters_status": str(vf.get("timeline_chapters_status") or ""),
            "chapters_error": str(vf.get("timeline_chapters_error") or ""),
            "queued_at": str(vf.get("timeline_queued_at") or ""),
        },
    }


# ------------------------------------------------------------------
# Main AI Generation Entrypoint
# ------------------------------------------------------------------
def generate_timeline_summary(
    *,
    work_dir: Path,
    cfg: TimelineConfig,
    title: str,
    orig_desc: str = "",
    vtuber_names: Sequence[str] = (),
    fallback_duration_sec: float = 0.0,
    mode_override: str | None = None,
    custom_prompt: str = "",
    enable_chapters_override: bool | None = None,
    adapter: SubtitleEngineAdapter | None = None,
    proxy: str = "",
) -> TimelineSummaryDocument:
    """Generate and persist a structured AI timeline summary for one video."""
    ctx = load_effective_subtitle_context(work_dir, fallback_duration_sec=fallback_duration_sec)
    utterances: list[Utterance] = ctx["utterances"]
    if not utterances:
        raise ValueError("当前视频尚未生成可用字幕（缺少 nonoka_document.json 或 final.srt），无法生成时间轴。")

    eff_mode = (mode_override or cfg.default_mode or "auto").strip().lower()
    if eff_mode not in {"auto", "qa_list", "highlights"}:
        eff_mode = "auto"
    eff_enable_chapters = cfg.enable_chapters if enable_chapters_override is None else bool(enable_chapters_override)
    eff_dur = float(ctx["effective_duration_sec"] or fallback_duration_sec or 0.0)

    yt_chapters: list[dict[str, Any]] = []
    if cfg.use_youtube_chapters:
        yt_chapters = extract_youtube_chapters(
            work_dir,
            video_edit_pieces=ctx["video_edit_pieces"],
            effective_duration_sec=eff_dur,
        )

    llm_call, provider_label, safe_prompt_bytes = resolve_timeline_llm_caller(
        cfg,
        adapter=adapter,
        proxy=proxy,
    )
    windows = _build_window_chunks(utterances, max_bytes=safe_prompt_bytes)
    utterances_by_id = {u.seg_id: u for u in utterances}

    model_used = ""
    warnings: list[str] = []
    parsed: dict[str, Any] | None = None

    if len(windows) == 1:
        transcript_text = "\n".join(format_utterance_line(u) for u in windows[0])
        messages = _build_single_pass_messages(
            transcript_text=transcript_text,
            title=title,
            orig_desc=orig_desc,
            vtuber_names=vtuber_names,
            duration_sec=eff_dur,
            mode=eff_mode,
            custom_prompt=custom_prompt,
            enable_chapters=eff_enable_chapters,
            chapters_max_count=cfg.chapters_max_count,
            chapters_max_title_len=cfg.chapters_max_title_len,
            chapters_merge_qa=cfg.chapters_merge_qa,
            yt_chapters=yt_chapters,
        )
        resp = llm_call(messages, 4096, 0.25)
        model_used = str(resp.get("model") or "")
        parsed = extract_json_object(str(resp.get("content") or ""))
    else:
        all_candidates: list[dict[str, Any]] = []
        for idx, win in enumerate(windows, start=1):
            win_text = "\n".join(format_utterance_line(u) for u in win)
            map_msgs = _build_map_messages(
                window_index=idx,
                window_total=len(windows),
                transcript_text=win_text,
                title=title,
                vtuber_names=vtuber_names,
                mode=eff_mode,
                custom_prompt=custom_prompt,
            )
            map_resp = llm_call(map_msgs, 2560, 0.2)
            model_used = str(map_resp.get("model") or model_used)
            map_obj = extract_json_object(str(map_resp.get("content") or ""))
            if isinstance(map_obj, dict) and isinstance(map_obj.get("candidates"), list):
                for c in map_obj["candidates"]:
                    if isinstance(c, dict):
                        all_candidates.append(c)
            else:
                warnings.append(f"第 {idx}/{len(windows)} 段字幕返回格式异常，已跳过该段候选。")

        if not all_candidates:
            raise RuntimeError("长视频分段提取未产出任何有效话题候选，请稍后重试或检查模型输出。")

        reduce_msgs = _build_reduce_messages(
            candidates=all_candidates,
            title=title,
            vtuber_names=vtuber_names,
            duration_sec=eff_dur,
            mode=eff_mode,
            custom_prompt=custom_prompt,
            enable_chapters=eff_enable_chapters,
            chapters_max_count=cfg.chapters_max_count,
            chapters_max_title_len=cfg.chapters_max_title_len,
            chapters_merge_qa=cfg.chapters_merge_qa,
            yt_chapters=yt_chapters,
        )
        red_resp = llm_call(reduce_msgs, 4096, 0.2)
        model_used = str(red_resp.get("model") or model_used)
        parsed = extract_json_object(str(red_resp.get("content") or ""))

    if not isinstance(parsed, dict):
        raise RuntimeError("AI 未返回合法的 JSON 时间轴结构，请重试或切换更强的模型路由。")

    raw_resolved = str(parsed.get("resolved_mode") or "").strip().lower()
    if raw_resolved not in {"qa_list", "highlights"}:
        raw_resolved = "qa_list" if eff_mode == "qa_list" else "highlights"
    detected_type = str(parsed.get("detected_type") or "").strip()[:40]
    raw_warnings = parsed.get("warnings")
    if isinstance(raw_warnings, list):
        for w in raw_warnings:
            ws = str(w or "").strip()
            if ws and ws not in warnings:
                warnings.append(ws[:200])

    raw_items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
    items = anchor_and_normalize_items(
        raw_items,
        utterances_by_id=utterances_by_id,
        duration_sec=eff_dur,
        lead_in_sec=cfg.lead_in_sec,
    )
    if not items:
        raise RuntimeError("AI 未从字幕中提取到有效的时间点条目，请尝试切换模式或补充提示词后重试。")

    chapters: list[TimelineChapter] = []
    if eff_enable_chapters:
        raw_ch = parsed.get("chapters") if isinstance(parsed.get("chapters"), list) else []
        chapters = normalize_chapters(
            raw_ch,
            fallback_items=items,
            utterances_by_id=utterances_by_id,
            duration_sec=eff_dur,
            max_count=cfg.chapters_max_count,
            min_gap_sec=cfg.chapters_min_gap_sec,
            max_title_len=cfg.chapters_max_title_len,
            resolved_mode=raw_resolved,
            merge_qa=cfg.chapters_merge_qa,
        )

    now = _utc_now_iso()
    doc = TimelineSummaryDocument(
        schema_version=1,
        mode=eff_mode,  # type: ignore[arg-type]
        resolved_mode=raw_resolved,  # type: ignore[arg-type]
        detected_type=detected_type,
        custom_prompt=custom_prompt.strip()[:400],
        model_used=model_used,
        provider_used=provider_label,
        doc_hash=str(ctx["doc_hash"] or ""),
        video_edit_hash=str(ctx["video_edit_hash"] or ""),
        effective_duration_sec=eff_dur,
        used_youtube_chapters=bool(yt_chapters),
        warnings=warnings,
        items=items,
        chapters=chapters,
        publish_options=TimelinePublishOptions(
            auto_post_comment=cfg.auto_post_comment,
            auto_pin_comment=cfg.auto_pin_comment,
            enable_chapters=eff_enable_chapters,
            auto_submit_chapters=bool(eff_enable_chapters and cfg.auto_submit_chapters),
            comment_header=cfg.comment_header,
            comment_overflow_policy=cfg.comment_overflow_policy,
        ),
        generated_at=now,
        updated_at=now,
    )
    save_timeline_summary(work_dir, doc)
    return doc
