"""Shared Bilibili upload orchestrator, timeout/retry policy resolvers, and notification helpers."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..db.models import PublishMode, VideoRecord, VideoStatus
from ..db.repository import Repository
from ..system.proxy import resolve_effective_proxy
from .cleaner import DiskCleaner
from .notifier import NotificationConfig, Notifier
from .tool_installer import resolve_tool_executable
from .uploader import BiliupUploader, UploadCancelledError, UploadRequest

DEFAULT_TIMEOUTS: dict[str, int] = {
    "download_stall_minutes": 15,  # 0 = disable stall check
    "download_max_minutes": 240,   # 0 = unlimited total duration (4h)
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


def resolve_timeout_config(repo: Repository) -> dict[str, int]:
    """Read and clamp user-configurable timeout settings (minutes; 0 = unlimited/disabled)."""
    raw = repo.get_setting("timeouts", {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "download_stall_minutes": _clamp_int(raw.get("download_stall_minutes"), DEFAULT_TIMEOUTS["download_stall_minutes"], 0, 720),
        "download_max_minutes": _clamp_int(raw.get("download_max_minutes"), DEFAULT_TIMEOUTS["download_max_minutes"], 0, 2880),
        "render_stall_minutes": _clamp_int(raw.get("render_stall_minutes"), DEFAULT_TIMEOUTS["render_stall_minutes"], 0, 720),
        "render_max_minutes": _clamp_int(raw.get("render_max_minutes"), DEFAULT_TIMEOUTS["render_max_minutes"], 0, 2880),
        "upload_max_minutes": _clamp_int(raw.get("upload_max_minutes"), DEFAULT_TIMEOUTS["upload_max_minutes"], 0, 2880),
    }


def resolve_retry_config(repo: Repository) -> dict[str, Any]:
    """Read and clamp automatic exponential-backoff retry settings."""
    raw = repo.get_setting("retry", {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    enabled = bool(raw.get("enabled", DEFAULT_RETRY_CONFIG["enabled"]))
    max_attempts = _clamp_int(raw.get("max_attempts"), DEFAULT_RETRY_CONFIG["max_attempts"], 0, 5)
    base_delay_sec = _clamp_int(raw.get("base_delay_sec"), DEFAULT_RETRY_CONFIG["base_delay_sec"], 10, 3600)
    max_delay_sec = _clamp_int(raw.get("max_delay_sec"), DEFAULT_RETRY_CONFIG["max_delay_sec"], base_delay_sec, 86400)
    return {
        "enabled": enabled and max_attempts > 0,
        "max_attempts": max_attempts,
        "base_delay_sec": base_delay_sec,
        "max_delay_sec": max_delay_sec,
    }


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


def compute_smart_retry_status(repo: Repository, video: VideoRecord, work_dir: Path, *, fresh: bool = False) -> VideoStatus:
    """Pick the furthest safe breakpoint stage so retries keep downloaded media and Nonoka caches."""
    has_source = (
        any(
            p.is_file() and p.stat().st_size > 0
            for p in work_dir.glob("source.*")
            if p.stem == "source" and p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts"}
        )
        if work_dir.is_dir()
        else False
    )
    runs = repo.list_task_runs(video.id)
    last_failed_stage = next((r.stage for r in runs if r.status in {"failed", "cancelled", "interrupted"}), "")
    if has_source and (fresh or last_failed_stage == "ai"):
        return VideoStatus.QUEUED_AI
    if has_source and last_failed_stage == "colorize":
        return VideoStatus.COLORING_ASS
    if has_source and last_failed_stage == "render" and (work_dir / "final.ass").is_file():
        return VideoStatus.RENDERING
    if has_source and last_failed_stage == "post_process":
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
    try:
        delivered = notifier.send(title, body, extra={"video_row_id": video_id, "kind": kind, **(extra or {})})
        if delivered:
            events.publish("notify.sent", {"video_id": video_id, "kind": kind, "channels": delivered})
        return delivered
    except Exception as exc:  # noqa: BLE001 - notification errors never abort the pipeline
        events.publish("notify.failed", {"video_id": video_id, "kind": kind, "error": str(exc)})
        return []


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
        if (video.status == VideoStatus.UPLOADED or bool(video.bvid)) and not force_reupload:
            bvid_hint = f"（{video.bvid}）" if video.bvid else ""
            raise UploadPreconditionError(f"该视频已投稿成功{bvid_hint}，无需重复投稿。", status_code=409)

    vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
    work_dir = Path(video.work_dir) if video.work_dir else (config.videos_dir / f"{video.platform}_{video.video_id}")

    candidate_mp4 = work_dir / "output.mp4"
    if not candidate_mp4.is_file():
        if require_rendered_output:
            raise UploadPreconditionError("当前视频未生成带硬字幕的成品 MP4（可能为仅归档字幕模式），已跳过自动投稿。", status_code=400)
        candidate_mp4 = work_dir / "source.mp4"

    cover_path = work_dir / "cover_marked.jpg"
    if not cover_path.is_file():
        cover_path = work_dir / "source.jpg"

    title = video.title_zh or f"【AI熟肉】{video.title_orig or video.video_id}"
    desc = video.desc_zh or (
        f"原视频：{video.source_url}\n"
        f"发布时间：{video.published_at}\n"
        "本视频字幕由 AI 辅助听译生成，仅供学习交流，如有错漏欢迎指正。"
    )
    tpl = (
        repo.get_publish_template(vtuber.publish_template_id)
        if vtuber and vtuber.publish_template_id
        else repo.get_default_publish_template()
    )
    effective_mode = publish_mode if publish_mode is not None else (tpl.publish_mode if tpl else PublishMode.PRIVATE)
    raw_delay = delay_hours if delay_hours is not None else (tpl.delay_hours if tpl else 8)
    effective_tid = tid if tid is not None else (vtuber.bili_tid if vtuber else (tpl.bili_tid if tpl else 21))
    effective_tags = (
        tags
        if tags is not None
        else (vtuber.bili_tags if (vtuber and vtuber.bili_tags) else (tpl.bili_tags if tpl else ["VTuber", "AI熟肉"]))
    )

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
            cover_path=cover_path if cover_path.is_file() else None,
            title=title[:80],
            desc=desc[:2000],
            source_url=video.source_url,
            tid=effective_tid,
            tags=effective_tags,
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
    if not candidate_mp4.is_file():
        raise UploadPreconditionError(f"待投稿视频文件不存在：{candidate_mp4}", status_code=400)

    timeouts = resolve_timeout_config(repo)
    upload_timeout_sec = int(timeouts["upload_max_minutes"]) * 60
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
        repo.update_video(video.id, status=VideoStatus.UPLOADING, error_msg="")
    except Exception:
        worker.finish_upload_tracking(video.id)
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

        try:
            result = uploader.upload(
                req,
                dry_run=False,
                timeout_sec=upload_timeout_sec,
                on_progress=_on_progress,
                on_log=_on_log,
                cancel_event=cancel_event,
            )
            repo.update_video(video.id, status=VideoStatus.UPLOADED, bvid=result.bvid, error_msg="")
            repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            worker.finish_upload_tracking(video.id)
            events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "upload",
                    "bvid": result.bvid,
                    "auto_triggered": auto_triggered,
                },
            )
            bili_url = f"https://www.bilibili.com/video/{result.bvid}" if result.bvid else "(B 站创作中心查看)"
            send_configured_notification(
                repo,
                events,
                video_id=video.id,
                kind="upload_success",
                title=f"B 站投稿成功：{req.title}",
                body=(
                    f"触发方式：{'全自动投稿' if auto_triggered else '审片台手动投稿'}\n"
                    f"发布模式：{mode_desc}\n"
                    f"BVID：{result.bvid or '(暂未返回)'}\n"
                    f"稿件链接：{bili_url}\n"
                    f"原视频：{video.source_url}"
                ),
                extra={"bvid": result.bvid, "auto_triggered": auto_triggered},
            )
            try:
                DiskCleaner(repo, config.videos_dir).run_policy()
            except Exception:  # noqa: BLE001
                pass
        except UploadCancelledError as exc:
            repo.update_video(video.id, status=prev_status, error_msg=str(exc))
            repo.finish_task_run(run.id, status="cancelled", progress_pct=0.0, error_detail=str(exc))
            events.publish("task.cancelled", {"video_id": video.id, "stage": "upload", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            repo.update_video(video.id, status=prev_status, error_msg=str(exc))
            repo.finish_task_run(run.id, status="failed", progress_pct=0.0, error_detail=str(exc))
            events.publish("task.failed", {"video_id": video.id, "stage": "upload", "error": str(exc)})
            send_configured_notification(
                repo,
                events,
                video_id=video.id,
                kind="upload_failure",
                title=f"B 站投稿失败：{req.title}",
                body=(
                    f"触发方式：{'全自动投稿' if auto_triggered else '审片台手动投稿'}\n"
                    f"失败原因：{str(exc)[:500]}\n"
                    f"状态已安全退回待审片，请检查网络或 B 站登录状态后重试。"
                ),
                extra={"auto_triggered": auto_triggered},
            )
        finally:
            worker.finish_upload_tracking(video.id)

    threading.Thread(target=_bg_upload, name=f"upload-video-{video.id}", daemon=True).start()
    return {
        "bvid": "",
        "stdout_tail": "后台投稿上传已启动，请查看仪表盘或审片台实时进度",
        "command": cmd_preview,
        "dry_run": False,
        "async_started": True,
        "status": VideoStatus.UPLOADING.value,
    }
