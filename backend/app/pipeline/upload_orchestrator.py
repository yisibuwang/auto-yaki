"""Shared Bilibili upload orchestrator, timeout/retry policy resolvers, and notification helpers."""

from __future__ import annotations

import inspect
import re
import threading
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..db.models import PublishMode, VideoRecord, VideoStatus
from ..db.repository import Repository, utc_now_iso
from ..system.diagnostics import redact_text
from ..system.proxy import resolve_effective_proxy
from .bilibili_season import add_video_to_bilibili_season
from .chapters import load_timeline_summary
from .cleaner import CLEANUP_PROTECTED_STATUSES, DiskCleaner
from .notifier import NotificationConfig, Notifier
from .tool_installer import resolve_tool_executable
from .uploader import BiliupUploader, UploadCancelledError, UploadRequest

# Serialize actual biliup subprocess execution (concurrency=1) so simultaneous manual/auto
# uploads do not contend for bandwidth, confuse NIC progress estimators, or trigger Bilibili rate limits.
_UPLOAD_EXEC_LOCK = threading.Lock()
_SOURCE_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts")
_COVER_IMAGE_CANDIDATES = (
    "cover_marked.jpg",
    "cover_custom.jpg",
    "source.jpg",
    "source.jpeg",
    "source.png",
    "source.webp",
)

DEFAULT_TIMEOUTS: dict[str, int] = {
    "download_stall_minutes": 15,  # 0 = disable stall check
    "download_max_minutes": 240,   # 0 = unlimited total duration (4h)
    "ai_stall_minutes": 30,        # 0 = disable AI stall check
    "ai_max_minutes": 360,         # 0 = unlimited AI total duration (6h)
    "render_stall_minutes": 15,    # 0 = disable stall check
    "render_max_minutes": 360,     # 0 = unlimited total duration (6h)
    "upload_max_minutes": 360,     # 0 = unlimited total duration (6h; biliup pipe may be quiet)
}

DEFAULT_RETRY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "max_attempts": 2,      # 0..5
    "base_delay_sec": 60,   # 10..3600
    "max_delay_sec": 1800,  # 60..86400
}

_PERMANENT_ERROR_PATTERNS = (
    # Media / platform access errors
    "private video",
    "members-only",
    "subscriber_only",
    "video unavailable",
    "copyright",
    # Auth / quota / billing exhaustion across ALL cloud engines (MOSS Pro / MAI2 / Scribe / Gemini)
    "quotaexhausted",
    "http 402",
    "status 402",
    "balance is empty",
    "free hours",
    "out of credits",
    "insufficient_quota",
    "mossprorefused",
    "scriberefused",
    "unauthorized",
    "invalid api key",
    "missing_key",
    "http 401",
    "status 401",
    "http 403",
    "status 403",
    # Payload / request validation / script mismatch (retrying verbatim will fail 100%)
    "http 400",
    "status 400",
    "http 413",
    "status 413",
    "payload too large",
    "http 422",
    "status 422",
    "use another transcription engine",
    # Local environment / GPU OOM fatal errors
    "jointasrerror",
    "cuda out of memory",
    "outofmemoryerror",
    "no suitable card",
    "mediatoolmissing",
    "executable not found",
    "filenotfounderror",
    "not found in",
    "permissionerror",
    "modulenotfounderror",
    "no module named",
    "已由用户取消",
    "cancelled by user",
    "磁盘剩余空间不足",
)

_CREATED_AT_RE = re.compile(r'"created_at"\s*:\s*(\d+)')
_UPDATED_AT_RE = re.compile(r'"updated_at"\s*:\s*(\d+)')


def is_long_cloud_task_timeout(error_msg: str) -> bool:
    """Detect deterministic server-side long-audio timeout (e.g. MOSS Pro 14001 after >=10 min)."""
    text = error_msg or ""
    if "14001" not in text and "audio transcription model call failed" not in text.lower():
        return False
    m_c = _CREATED_AT_RE.search(text)
    m_u = _UPDATED_AT_RE.search(text)
    if m_c and m_u:
        try:
            elapsed = int(m_u.group(1)) - int(m_c.group(1))
            if elapsed >= 600:
                return True
        except ValueError:
            pass
    return False


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except (TypeError, ValueError):
        return default


def normalize_timeout_config(raw: Any) -> dict[str, int]:
    """Normalize and clamp user-configurable timeout settings (minutes; 0 = unlimited/disabled)."""
    data = raw if isinstance(raw, dict) else {}
    return {
        "download_stall_minutes": _clamp_int(data.get("download_stall_minutes"), DEFAULT_TIMEOUTS["download_stall_minutes"], 0, 720),
        "download_max_minutes": _clamp_int(data.get("download_max_minutes"), DEFAULT_TIMEOUTS["download_max_minutes"], 0, 2880),
        "ai_stall_minutes": _clamp_int(data.get("ai_stall_minutes"), DEFAULT_TIMEOUTS["ai_stall_minutes"], 0, 720),
        "ai_max_minutes": _clamp_int(data.get("ai_max_minutes"), DEFAULT_TIMEOUTS["ai_max_minutes"], 0, 2880),
        "render_stall_minutes": _clamp_int(data.get("render_stall_minutes"), DEFAULT_TIMEOUTS["render_stall_minutes"], 0, 720),
        "render_max_minutes": _clamp_int(data.get("render_max_minutes"), DEFAULT_TIMEOUTS["render_max_minutes"], 0, 2880),
        "upload_max_minutes": _clamp_int(data.get("upload_max_minutes"), DEFAULT_TIMEOUTS["upload_max_minutes"], 0, 2880),
    }


def resolve_timeout_config(repo: Repository) -> dict[str, int]:
    """Read and clamp user-configurable timeout settings (minutes; 0 = unlimited/disabled)."""
    return normalize_timeout_config(repo.get_setting("timeouts", {}) or {})


def normalize_retry_config(raw: Any) -> dict[str, Any]:
    """Normalize and clamp automatic exponential-backoff retry settings."""
    data = raw if isinstance(raw, dict) else {}
    enabled = bool(data.get("enabled", DEFAULT_RETRY_CONFIG["enabled"]))
    max_attempts = _clamp_int(data.get("max_attempts"), DEFAULT_RETRY_CONFIG["max_attempts"], 0, 5)
    base_delay_sec = _clamp_int(data.get("base_delay_sec"), DEFAULT_RETRY_CONFIG["base_delay_sec"], 10, 3600)
    max_delay_sec = _clamp_int(data.get("max_delay_sec"), DEFAULT_RETRY_CONFIG["max_delay_sec"], base_delay_sec, 86400)
    return {
        "enabled": enabled and max_attempts > 0,
        "max_attempts": max_attempts,
        "base_delay_sec": base_delay_sec,
        "max_delay_sec": max_delay_sec,
    }


def resolve_retry_config(repo: Repository) -> dict[str, Any]:
    """Read and clamp automatic exponential-backoff retry settings."""
    return normalize_retry_config(repo.get_setting("retry", {}) or {})


def is_retryable_error(stage: str, error_msg: str) -> bool:
    """Return True when a pipeline failure is likely transient and safe to auto-retry."""
    if stage == "upload":
        # Never blindly auto-retry Bilibili uploads to avoid accidental duplicate submissions.
        return False
    low = (error_msg or "").lower()
    if any(pat in low for pat in _PERMANENT_ERROR_PATTERNS):
        return False
    if stage == "ai" and is_long_cloud_task_timeout(error_msg):
        # Deterministic server-side duration timeout (>=10m): retrying same span burns time/quota;
        # chunked AI mode should be used instead.
        return False
    return True


def compute_backoff_delay_sec(attempt_number: int, *, base_delay_sec: int, max_delay_sec: int) -> int:
    """Compute exponential backoff delay for 1-indexed `attempt_number`."""
    exp = max(0, int(attempt_number) - 1)
    return min(int(max_delay_sec), int(base_delay_sec) * (2**exp))


def _find_source_video(work_dir: Path) -> Path | None:
    """Find a non-empty downloaded raw source video (preferring .mp4) in `work_dir`."""
    if not work_dir.is_dir():
        return None
    for ext in _SOURCE_VIDEO_SUFFIXES:
        cand = work_dir / f"source{ext}"
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    for p in sorted(work_dir.glob("source.*")):
        if p.stem == "source" and p.suffix.lower() in _SOURCE_VIDEO_SUFFIXES:
            try:
                if p.is_file() and p.stat().st_size > 0:
                    return p
            except OSError:
                continue
    return None


def _find_cover_image(work_dir: Path) -> Path | None:
    """Find the highest-priority non-empty cover image in `work_dir`."""
    if not work_dir.is_dir():
        return None
    for name in _COVER_IMAGE_CANDIDATES:
        cand = work_dir / name
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def sanitize_bili_tags(tags: Any) -> list[str]:
    """Normalize Bilibili tags: strip commas/whitespace, max 20 chars each, dedup, max 10 tags."""
    raw_items: list[str] = []
    if isinstance(tags, str):
        raw_items = re.split(r"[,，\r\n]+", tags)
    elif isinstance(tags, (list, tuple, set)):
        for item in tags:
            if item is None:
                continue
            raw_items.extend(re.split(r"[,，\r\n]+", str(item)))

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        tag = re.sub(r"\s+", " ", item).strip()
        if not tag:
            continue
        if len(tag) > 20:
            tag = tag[:20].strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(tag)
        if len(cleaned) >= 10:
            break
    return cleaned or ["VTuber", "AI熟肉"]


def _classify_upload_error(raw_msg: str) -> tuple[str, str]:
    """Classify a biliup failure into `(error_kind, user_friendly_message)` while preserving detail."""
    raw = (raw_msg or "").strip()
    low = raw.lower()
    if any(k in low for k in ("-101", "not login", "cookie", "token", "unauthorized", "401", "未登录", "登录状态", "登录已过期")):
        hint = "B 站登录状态已失效或凭据过期，请前往「B 站投稿」重新扫码登录后重试。"
        return "auth_expired", (raw if hint[:8] in raw else f"{hint}\n原始详情：{raw}")
    if any(k in low for k in ("-799", "-412", "429", "rate limit", "too many", "频繁", "风控", "captcha", "验证码")):
        hint = "触发 B 站接口频控或风控校验，请稍等数分钟后再重试。"
        return "rate_limited", (raw if "频控" in raw else f"{hint}\n原始详情：{raw}")
    if any(k in low for k in ("21070", "21015", "duplicate", "重复稿件", "已存在相同", "请勿重复投稿")):
        hint = "B 站提示可能存在重复稿件，请先到创作中心确认是否已投稿成功，避免重复发布。"
        return "duplicate_archive", (raw if "重复稿件" in raw else f"{hint}\n原始详情：{raw}")
    if any(k in low for k in ("dtime", "21017", "21019", "定时发布", "发布时间")):
        hint = "定时发布时间不符合 B 站要求（需距当前 4～48 小时内），请调整发布模式或延迟小时数后重试。"
        return "invalid_dtime", (raw if "4～48" in raw else f"{hint}\n原始详情：{raw}")
    if any(k in low for k in ("timeout", "超时", "connection", "reset", "broken pipe", "eof", "dns", "proxy", "network")):
        hint = "B 站上传网络连接中断或超时，建议检查网络或切换上传线路（如 bda2 / ws）后重试。"
        return "network_error", (raw if "上传网络连接" in raw else f"{hint}\n原始详情：{raw}")
    return "upload_failed", raw


def _finish_upload_tracking_safe(worker: Any, video_id: int, token: threading.Event | None) -> None:
    """Release upload tracking with token ownership check while staying compatible with 1-arg test doubles."""
    fn = getattr(worker, "finish_upload_tracking", None)
    if not callable(fn):
        return
    try:
        sig = inspect.signature(fn)
        if "token" in sig.parameters:
            fn(video_id, token=token)
            return
    except (TypeError, ValueError):
        pass
    fn(video_id)


def compute_smart_retry_status(repo: Repository, video: VideoRecord, work_dir: Path, *, fresh: bool = False) -> VideoStatus:
    """Pick the furthest safe breakpoint stage based on the latest run and actual on-disk artifacts."""
    has_source = _find_source_video(work_dir) is not None
    has_subtitles = work_dir.is_dir() and any(
        (work_dir / fname).is_file() and (work_dir / fname).stat().st_size > 0
        for fname in ("nonoka_document.json", "final.srt", "final.ass")
    )
    has_ass = work_dir.is_dir() and (work_dir / "final.ass").is_file() and (work_dir / "final.ass").stat().st_size > 0

    runs = repo.list_task_runs(video.id)
    latest_run = runs[0] if runs else None
    latest_failed_stage = (
        latest_run.stage
        if latest_run is not None and latest_run.status in {"failed", "cancelled", "interrupted"}
        else ""
    )

    if latest_failed_stage == "download":
        return VideoStatus.QUEUED_DOWNLOAD
    if has_source and fresh:
        return VideoStatus.QUEUED_AI
    if has_source and latest_failed_stage == "ai":
        return VideoStatus.QUEUED_AI
    if has_source and latest_failed_stage == "colorize":
        return VideoStatus.COLORING_ASS if has_subtitles else VideoStatus.QUEUED_AI
    if has_source and latest_failed_stage == "render":
        if has_ass:
            return VideoStatus.RENDERING
        return VideoStatus.COLORING_ASS if has_subtitles else VideoStatus.QUEUED_AI
    if has_source and latest_failed_stage == "post_process":
        return VideoStatus.POST_PROCESSING
    if has_source and bool(video.nonoka_task_id):
        return VideoStatus.QUEUED_AI
    return VideoStatus.QUEUED_DOWNLOAD


def send_configured_notification(
    repo: Repository,
    events: Any,
    *,
    video_id: int,
    kind: str,  # "review" | "upload_success" | "upload_failure"
    title: str,
    body: str,
    extra: dict[str, Any] | None = None,
    async_dispatch: bool = True,
) -> list[str]:
    """Send a notification across configured channels if the matching event toggle is enabled."""
    notify_raw = repo.get_setting("notify", {}) or {}
    if not isinstance(notify_raw, dict) or not notify_raw:
        return []

    toggle_map = {
        "review": "notify_on_review",
        "upload_success": "notify_on_upload_success",
        "upload_failure": "notify_on_upload_failure",
    }
    toggle_key = toggle_map.get(kind)
    if toggle_key and notify_raw.get(toggle_key) is False:
        return []

    notifier = Notifier(
        NotificationConfig(
            telegram_bot_token=str(notify_raw.get("telegram_bot_token") or ""),
            telegram_chat_id=str(notify_raw.get("telegram_chat_id") or ""),
            discord_webhook_url=str(notify_raw.get("discord_webhook_url") or ""),
            generic_webhook_url=str(notify_raw.get("generic_webhook_url") or ""),
            proxy=resolve_effective_proxy(repo),
        )
    )
    payload_extra = {"video_row_id": video_id, "kind": kind, **(extra or {})}

    def _deliver() -> list[str]:
        try:
            delivered = notifier.send(title, body, extra=payload_extra)
            if delivered:
                events.publish("notify.sent", {"video_id": video_id, "kind": kind, "channels": delivered})
            if getattr(notifier, "last_errors", None):
                events.publish(
                    "notify.failed",
                    {
                        "video_id": video_id,
                        "kind": kind,
                        "partial": True,
                        "error": redact_text("；".join(notifier.last_errors)),
                    },
                )
            return delivered
        except Exception as exc:  # noqa: BLE001 - notification errors never abort the pipeline
            events.publish("notify.failed", {"video_id": video_id, "kind": kind, "error": redact_text(str(exc))})
            return []

    if async_dispatch:
        threading.Thread(
            target=_deliver,
            name=f"notify-{kind}-{video_id}",
            daemon=True,
        ).start()
        return []
    return _deliver()


class UploadPreconditionError(ValueError):
    """Raised when an upload cannot start due to state conflict or missing prerequisites."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def start_bilibili_upload(
    *,
    config: AppConfig,
    repo: Repository,
    worker: Any,
    events: Any,
    video_row_id: int,
    publish_mode: PublishMode | None = None,
    delay_hours: int | None = None,
    tid: int | None = None,
    tags: list[str] | None = None,
    season_id: int | None = None,
    section_id: int | None = None,
    publish_template_id: int | None = None,
    title_zh: str | None = None,
    desc_zh: str | None = None,
    dry_run: bool = False,
    force_reupload: bool = False,
    line: str = "",
    require_rendered_output: bool = False,
    auto_triggered: bool = False,
) -> dict[str, Any]:
    """Validate and launch a tracked background Bilibili upload (shared by Review UI and auto-upload)."""
    video = repo.get_video(video_row_id)
    if video is None:
        raise UploadPreconditionError("Video not found", status_code=404)

    if not dry_run:
        if video.status == VideoStatus.UPLOADING or worker.is_uploading(video_row_id):
            raise UploadPreconditionError("该视频正在投稿上传中，请勿重复提交。", status_code=409)
        if not auto_triggered:
            snap = worker.snapshot() if hasattr(worker, "snapshot") else {}
            is_worker_active = (
                snap.get("active_video_id") == video_row_id
                and str(snap.get("active_stage") or "") != "upload"
            )
            if is_worker_active or video.status in CLEANUP_PROTECTED_STATUSES:
                raise UploadPreconditionError(
                    "该视频正在队列等待或下载、听译、压制处理中，请等待处理完成进入待审片后再投稿。",
                    status_code=409,
                )
        if (video.status == VideoStatus.UPLOADED or bool(video.bvid)) and not force_reupload:
            bvid_hint = f"（{video.bvid}）" if video.bvid else ""
            raise UploadPreconditionError(f"该视频已投稿成功{bvid_hint}，无需重复投稿。", status_code=409)

    vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
    work_dir = Path(video.work_dir) if video.work_dir else (config.videos_dir / f"{video.platform}_{video.video_id}")

    candidate_mp4 = work_dir / "output.mp4"
    has_rendered_output = False
    try:
        has_rendered_output = candidate_mp4.is_file() and candidate_mp4.stat().st_size > 0
    except OSError:
        has_rendered_output = False
    if not has_rendered_output:
        if require_rendered_output:
            raise UploadPreconditionError("当前视频未生成带硬字幕的成品 MP4（可能为仅归档字幕模式），已跳过自动投稿。", status_code=400)
        # Allow raw-video manual upload (including subtitle_only archived videos) across any valid container.
        raw_source = _find_source_video(work_dir)
        candidate_mp4 = raw_source if raw_source is not None else (work_dir / "source.mp4")

    cover_path = _find_cover_image(work_dir)

    raw_title = title_zh if title_zh is not None else video.title_zh
    clean_title = re.sub(r"[\r\n]+", " ", str(raw_title or "")).strip()
    if not clean_title:
        fallback_orig = re.sub(r"[\r\n]+", " ", str(video.title_orig or video.video_id or "")).strip()
        clean_title = f"【AI熟肉】{fallback_orig}"
    title = clean_title
    desc = (desc_zh if desc_zh is not None else video.desc_zh) or (
        f"原视频：{video.source_url}\n"
        f"发布时间：{video.published_at}\n"
        "本视频字幕由 AI 辅助听译生成，仅供学习交流，如有错漏欢迎指正。"
    )
    effective_tpl_id = publish_template_id if publish_template_id is not None else video.publish_template_id
    video_tpl = repo.get_publish_template(effective_tpl_id) if effective_tpl_id else None
    vtuber_tpl = (
        repo.get_publish_template(vtuber.publish_template_id)
        if vtuber and vtuber.publish_template_id
        else None
    )
    default_tpl = repo.get_default_publish_template()
    tpl = video_tpl or vtuber_tpl or default_tpl

    if publish_mode is not None:
        effective_mode = publish_mode
    elif video.publish_mode is not None:
        effective_mode = video.publish_mode
    elif tpl is not None:
        effective_mode = tpl.publish_mode
    else:
        effective_mode = PublishMode.PRIVATE

    if delay_hours is not None:
        raw_delay: Any = delay_hours
    elif video.delay_hours is not None:
        raw_delay = video.delay_hours
    elif tpl is not None:
        raw_delay = tpl.delay_hours
    else:
        raw_delay = 8

    if tid is not None:
        effective_tid = tid
    elif video.bili_tid is not None:
        effective_tid = video.bili_tid
    elif video_tpl is not None:
        effective_tid = video_tpl.bili_tid
    elif vtuber is not None:
        effective_tid = vtuber.bili_tid
    elif tpl is not None:
        effective_tid = tpl.bili_tid
    else:
        effective_tid = 21

    if tags is not None:
        effective_tags = tags
    elif video.bili_tags is not None:
        effective_tags = video.bili_tags
    elif video_tpl is not None:
        effective_tags = video_tpl.bili_tags
    elif vtuber is not None and vtuber.bili_tags:
        effective_tags = vtuber.bili_tags
    elif tpl is not None:
        effective_tags = tpl.bili_tags
    else:
        effective_tags = ["VTuber", "AI熟肉"]

    effective_tags = sanitize_bili_tags(effective_tags)

    # Collection / Season resolution: explicit arg > video override (0 = explicitly none) >
    # video publish template > VTuber profile > VTuber/default template.
    resolved_season_raw: int | None = None
    resolved_section_raw: int | None = None
    if season_id is not None:
        resolved_season_raw = int(season_id)
        resolved_section_raw = int(section_id) if (resolved_season_raw > 0 and section_id and int(section_id) > 0) else None
    elif video.bili_season_id is not None:
        resolved_season_raw = int(video.bili_season_id)
        resolved_section_raw = (
            int(video.bili_section_id)
            if (resolved_season_raw > 0 and video.bili_section_id and int(video.bili_section_id) > 0)
            else None
        )
    elif video_tpl is not None and video_tpl.bili_season_id and int(video_tpl.bili_season_id) > 0:
        resolved_season_raw = int(video_tpl.bili_season_id)
        resolved_section_raw = (
            int(video_tpl.bili_section_id)
            if (video_tpl.bili_section_id and int(video_tpl.bili_section_id) > 0)
            else None
        )
    elif vtuber is not None and vtuber.bili_season_id and int(vtuber.bili_season_id) > 0:
        resolved_season_raw = int(vtuber.bili_season_id)
        resolved_section_raw = (
            int(vtuber.bili_section_id)
            if (vtuber.bili_section_id and int(vtuber.bili_section_id) > 0)
            else None
        )
    elif tpl is not None and tpl.bili_season_id and int(tpl.bili_season_id) > 0:
        resolved_season_raw = int(tpl.bili_season_id)
        resolved_section_raw = (
            int(tpl.bili_section_id)
            if (tpl.bili_section_id and int(tpl.bili_section_id) > 0)
            else None
        )
    effective_season_id = resolved_season_raw if (resolved_season_raw is not None and resolved_season_raw > 0) else None
    effective_section_id = resolved_section_raw if (effective_season_id is not None and resolved_section_raw) else None

    upload_cfg = repo.get_setting("upload", {}) or {}
    biliup_bin = resolve_tool_executable(
        "biliup", config.tools_dir, str(upload_cfg.get("biliup_bin") or "")
    ) or "biliup"
    uploader = BiliupUploader(
        biliup_bin=biliup_bin,
        cookies_path=config.cookies_dir / "biliup_cookies.json",
    )
    if effective_mode == PublishMode.SCHEDULED:
        try:
            parsed_delay = int(raw_delay)
        except (TypeError, ValueError) as exc:
            raise UploadPreconditionError(
                "定时延迟发布小时数必须在 4～48 小时之间（如需立刻公开请选择「立刻公开发布」模式）",
                status_code=400,
            ) from exc
        if parsed_delay < 4 or parsed_delay > 48:
            raise UploadPreconditionError(
                "定时延迟发布小时数必须在 4～48 小时之间（如需立刻公开请选择「立刻公开发布」模式）",
                status_code=400,
            )
        safe_delay_hours = parsed_delay
    else:
        try:
            parsed_delay = int(raw_delay)
        except (TypeError, ValueError):
            parsed_delay = 8
        safe_delay_hours = max(4, min(48, parsed_delay))
    try:
        req = UploadRequest(
            video_path=candidate_mp4,
            cover_path=cover_path,
            title=title[:80],
            desc=desc[:2000],
            source_url=str(video.source_url or "").strip(),
            tid=effective_tid,
            tags=effective_tags,
            season_id=effective_season_id,
            section_id=effective_section_id,
            publish_mode=effective_mode,
            delay_hours=safe_delay_hours,
            line=line.strip() or str(upload_cfg.get("line") or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001
        raise UploadPreconditionError(str(exc), status_code=400) from exc

    if dry_run:
        result = uploader.upload(req, dry_run=True)
        out = result.model_dump()
        out["async_started"] = False
        out["status"] = video.status.value
        return out

    if not uploader.is_available():
        raise UploadPreconditionError(
            f"未检测到 biliup 可执行文件（{biliup_bin}），请前往「环境配置」一键安装。",
            status_code=400,
        )
    if not uploader.has_cookies():
        raise UploadPreconditionError(
            "尚未登录 B 站账号（缺少 biliup_cookies.json），请先前往「B 站投稿」扫码登录。",
            status_code=400,
        )
    if not candidate_mp4.is_file() or candidate_mp4.stat().st_size <= 0:
        raise UploadPreconditionError(f"待投稿视频文件不存在或为空：{candidate_mp4}", status_code=400)

    timeouts = resolve_timeout_config(repo)
    upload_timeout_sec = int(timeouts["upload_max_minutes"]) * 60
    upload_proxy = resolve_effective_proxy(repo) if bool(upload_cfg.get("use_proxy", False)) else "direct"
    file_size = candidate_mp4.stat().st_size
    cmd_preview = uploader.build_command(req)
    prev_status = video.status if video.status != VideoStatus.UPLOADING else VideoStatus.PENDING_REVIEW
    try:
        cancel_event = worker.start_upload_tracking(video.id, file_size_bytes=file_size)
    except RuntimeError as exc:
        raise UploadPreconditionError("该视频正在投稿上传中，请勿重复提交。", status_code=409) from exc
    if cancel_event is None:
        raise UploadPreconditionError("该视频正在投稿上传中，请勿重复提交。", status_code=409)
    try:
        run = repo.create_task_run(video.id, "upload")
        upload_patch: dict[str, Any] = {
            "status": VideoStatus.UPLOADING,
            "error_msg": "",
            "bili_tid": effective_tid,
            "bili_tags": list(effective_tags),
            "bili_section_id": effective_section_id,
            "publish_mode": effective_mode,
            "delay_hours": safe_delay_hours,
        }
        if effective_season_id is not None:
            upload_patch["bili_season_id"] = effective_season_id
        elif season_id == 0 or video.bili_season_id == 0:
            upload_patch["bili_season_id"] = 0
        if not auto_triggered:
            if publish_template_id is not None:
                upload_patch["publish_template_id"] = publish_template_id
            if title_zh is not None:
                upload_patch["title_zh"] = title_zh
            if desc_zh is not None:
                upload_patch["desc_zh"] = desc_zh
        repo.update_video(video.id, **upload_patch)
    except Exception:
        _finish_upload_tracking_safe(worker, video.id, cancel_event)
        raise
    events.publish(
        "task.started",
        {
            "video_id": video.id,
            "stage": "upload",
            "file_size_bytes": file_size,
            "title": req.title,
            "auto_triggered": auto_triggered,
        },
    )

    if req.publish_mode == PublishMode.SCHEDULED:
        mode_desc = f"定时延迟 {req.delay_hours} 小时公开"
    elif req.publish_mode == PublishMode.PUBLIC:
        mode_desc = "立刻公开发布"
    else:
        mode_desc = "仅自己可见（审核缓冲）"

    def _bg_upload() -> None:
        def _on_progress(pct: float, prog_line: str) -> None:
            worker.update_upload_progress(video.id, pct, prog_line)
            events.publish(
                "task.progress",
                {
                    "video_id": video.id,
                    "stage": "upload",
                    "progress_pct": round(pct, 1),
                    "line": prog_line,
                },
            )

        def _on_log(log_line: str) -> None:
            events.publish(
                "task.log",
                {
                    "video_id": video.id,
                    "stage": "upload",
                    "event": {"type": "log", "payload": {"message": log_line}},
                },
            )

        tracking_released = False

        def _release_tracking() -> None:
            nonlocal tracking_released
            if not tracking_released:
                tracking_released = True
                _finish_upload_tracking_safe(worker, video.id, cancel_event)

        try:
            if _UPLOAD_EXEC_LOCK.locked():
                wait_msg = "另一条 B 站投稿正在上传中，当前任务排队等待上传槽位..."
                _on_log(wait_msg)
                _on_progress(1.0, wait_msg)
            with _UPLOAD_EXEC_LOCK:
                if cancel_event.is_set():
                    raise UploadCancelledError("投稿上传已由用户取消")
                result = uploader.upload(
                    req,
                    dry_run=False,
                    timeout_sec=upload_timeout_sec,
                    on_progress=_on_progress,
                    on_log=_on_log,
                    cancel_event=cancel_event,
                    proxy=upload_proxy,
                )

            # Immediately persist UPLOADED + BVID BEFORE post-upload season attachment so
            # a crash or season API error can never roll back or lose an already-submitted BVID.
            resolved_bvid = (result.bvid or video.bvid or "").strip()
            repo.update_video(
                video.id,
                status=VideoStatus.UPLOADED,
                bvid=resolved_bvid,
                error_msg="",
            )

            season_note = ""
            season_added = False
            if effective_season_id and resolved_bvid:
                _on_log(f"正在校验并加入 B 站合集（ID: {effective_season_id}）...")
                try:
                    s_res = add_video_to_bilibili_season(
                        bvid=resolved_bvid,
                        season_id=effective_season_id,
                        section_id=effective_section_id,
                        title=req.title,
                        cookies_path=config.cookies_dir / "biliup_cookies.json",
                        proxy=resolve_effective_proxy(repo),
                    )
                    season_added = bool(s_res.get("ok"))
                    season_note = str(s_res.get("message") or f"已加入合集（ID: {effective_season_id}）")
                    _on_log(season_note)
                except Exception as s_exc:  # noqa: BLE001 - never roll back an already-succeeded upload
                    season_note = f"视频已投稿成功，但自动加入合集失败（可在审片台手动补加）：{s_exc}"
                    _on_log(season_note)
            elif effective_season_id and not resolved_bvid:
                season_note = "视频已投稿成功，但未从 biliup 输出中解析到 BVID，无法自动加入合集（请前往 B 站创作中心手动归入）。"
                _on_log(season_note)

            if season_note and not season_added:
                repo.update_video(video.id, error_msg=season_note)

            # Optional post-upload delayed Bilibili timeline publishing (never affects upload outcome)
            if resolved_bvid:
                try:
                    bvid_changed = bool(video.bvid and video.bvid.strip() != resolved_bvid)
                    tl_patch: dict[str, Any] = {}
                    if bvid_changed:
                        tl_patch["timeline_comment_rpid"] = ""
                        tl_patch["timeline_comment_reply_rpid"] = ""
                        tl_patch["timeline_comment_status"] = ""
                        tl_patch["timeline_comment_error"] = ""
                        tl_patch["timeline_chapters_status"] = ""
                        tl_patch["timeline_chapters_error"] = ""
                    tl_doc = load_timeline_summary(work_dir)
                    if tl_doc is not None:
                        opts = tl_doc.publish_options
                        has_sel_items = any(it.selected for it in tl_doc.items)
                        has_sel_chapters = sum(1 for ch in tl_doc.chapters if ch.selected) >= 2
                        queued_any = False
                        if opts.auto_post_comment and has_sel_items:
                            tl_patch["timeline_comment_status"] = "pending"
                            tl_patch["timeline_comment_error"] = ""
                            queued_any = True
                        if opts.enable_chapters and opts.auto_submit_chapters and has_sel_chapters:
                            tl_patch["timeline_chapters_status"] = "pending"
                            tl_patch["timeline_chapters_error"] = ""
                            queued_any = True
                        if queued_any:
                            tl_patch["timeline_queued_at"] = utc_now_iso()
                    if tl_patch:
                        repo.update_video(video.id, **tl_patch)
                        if tl_patch.get("timeline_comment_status") == "pending" or tl_patch.get("timeline_chapters_status") == "pending":
                            _on_log("已登记 B 站空降目录/看点自动发布队列（待稿件过审公开后由后台自动执行）。")
                except Exception as tl_q_exc:  # noqa: BLE001 - never block upload completion
                    _on_log(f"登记 B 站时间轴自动发布跳过：{redact_text(str(tl_q_exc))}")

            repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            # Release upload tracking BEFORE publishing completion event / notifications / disk cleanup
            # so immediate follow-up UI actions never hit a spurious 409 Conflict.
            _release_tracking()
            events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "upload",
                    "bvid": resolved_bvid,
                    "season_id": effective_season_id,
                    "season_added": season_added,
                    "season_note": season_note,
                    "auto_triggered": auto_triggered,
                },
            )
            bili_url = f"https://www.bilibili.com/video/{resolved_bvid}" if resolved_bvid else "(B 站创作中心查看)"
            season_line = f"\n合集归属：{season_note}" if season_note else ""
            send_configured_notification(
                repo,
                events,
                video_id=video.id,
                kind="upload_success",
                title=f"B 站投稿成功：{req.title}",
                body=(
                    f"触发方式：{'全自动投稿' if auto_triggered else '审片台手动投稿'}\n"
                    f"发布模式：{mode_desc}\n"
                    f"BVID：{resolved_bvid or '(暂未返回)'}\n"
                    f"稿件链接：{bili_url}{season_line}\n"
                    f"原视频：{video.source_url}"
                ),
                extra={"bvid": resolved_bvid, "season_id": effective_season_id, "auto_triggered": auto_triggered},
            )
            try:
                DiskCleaner(repo, config.videos_dir).run_policy()
            except Exception:  # noqa: BLE001
                pass
        except UploadCancelledError as exc:
            repo.update_video(video.id, status=prev_status, error_msg=str(exc))
            repo.finish_task_run(run.id, status="cancelled", progress_pct=0.0, error_detail=str(exc))
            _release_tracking()
            events.publish("task.cancelled", {"video_id": video.id, "stage": "upload", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            error_kind, friendly_msg = _classify_upload_error(str(exc))
            repo.update_video(video.id, status=prev_status, error_msg=friendly_msg)
            repo.finish_task_run(run.id, status="failed", progress_pct=0.0, error_detail=friendly_msg)
            _release_tracking()
            events.publish(
                "task.failed",
                {
                    "video_id": video.id,
                    "stage": "upload",
                    "error": friendly_msg,
                    "error_kind": error_kind,
                },
            )
            send_configured_notification(
                repo,
                events,
                video_id=video.id,
                kind="upload_failure",
                title=f"B 站投稿失败：{req.title}",
                body=(
                    f"触发方式：{'全自动投稿' if auto_triggered else '审片台手动投稿'}\n"
                    f"失败原因：{friendly_msg[:500]}\n"
                    f"状态已安全退回待审片，请检查网络或 B 站登录状态后重试。"
                ),
                extra={"auto_triggered": auto_triggered, "error_kind": error_kind},
            )
        finally:
            _release_tracking()

    upload_thread = threading.Thread(target=_bg_upload, name=f"upload-video-{video.id}", daemon=True)
    if hasattr(worker, "register_upload_thread"):
        worker.register_upload_thread(video.id, upload_thread)
    upload_thread.start()
    return {
        "bvid": "",
        "stdout_tail": "后台投稿上传已启动，请查看仪表盘或审片台实时进度",
        "command": cmd_preview,
        "dry_run": False,
        "async_started": True,
        "status": VideoStatus.UPLOADING.value,
    }
