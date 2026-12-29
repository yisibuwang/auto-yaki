"""REST API and WebSocket event endpoints for Auto-Yaki Core Daemon."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import io
import json
import math
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from PIL import Image
from pydantic import BaseModel, Field, ValidationError

from ..adapters.finesub_adapter import FinesubDetector
from ..adapters.nonoka_detector import NonokaDetector, is_nonoka_desktop_running
from ..adapters.nonoka_library import (
    find_nonoka_desktop_exe,
    generate_nonoka_media_id,
    is_valid_nonoka_media_id,
    launch_nonoka_desktop,
    open_path_in_explorer,
    probe_media_info,
    register_in_nonoka_library,
    terminate_nonoka_desktop,
    write_nonoka_document,
)
from ..adapters.nonoka_sidecar import NonokaSessionManager, NonokaSidecarError
from ..config import AppConfig
from ..db.models import (
    BILIBILI_PARTITIONS,
    CleanupPolicy,
    NonokaStatus,
    PublishMode,
    PublishTemplateCreate,
    PublishTemplateUpdate,
    SettingsPayload,
    SubtitlePresetCreate,
    SubtitlePresetUpdate,
    VideoStatus,
    VtuberCreate,
    VtuberUpdate,
)
from ..db.repository import Repository
from ..pipeline.ai_chunker import ENGINE_LIMIT_PROFILES
from ..pipeline.ass_colorizer import StyleProfile
from ..pipeline.avatar import (
    avatar_path_for,
    cache_vtuber_avatar,
    download_image_bytes,
)
from ..pipeline.bilibili_auth import inspect_biliup_cookies, poll_tv_qrcode, request_tv_qrcode
from ..pipeline.bilibili_season import add_video_to_bilibili_season, list_bilibili_seasons
from ..pipeline.bilibili_timeline import dispatch_pending_timeline_for_video
from ..pipeline.chapters import (
    TimelineChapter,
    TimelineItem,
    TimelinePublishOptions,
    call_openai_compatible_llm,
    generate_timeline_summary,
    load_timeline_summary,
    normalize_chapters,
    normalize_timeline_config,
    normalize_timeline_override,
    resolve_effective_timeline_config,
    save_timeline_summary,
    serialize_timeline_response,
)
from ..pipeline.cleaner import ACTIVE_CLEANUP_BLOCKED_STATUSES, CLEANUP_PROTECTED_STATUSES, DiskCleaner
from ..pipeline.downloader import normalize_rate_limit, sanitize_ytdlp_extra_args
from ..pipeline.yt_cookies import (
    atomic_write_text,
    inspect_youtube_cookies,
    normalize_youtube_cookies_text,
    resolve_youtube_cookies_file,
)
from ..pipeline.metadata import load_info_json, render_cover_badge
from ..pipeline.monitor import (
    compute_live_recheck_until,
    expand_playlist_video_urls,
    friendly_live_wait_message,
    infer_live_status_from_error,
    is_live_or_upcoming_error,
    parse_youtube_video_id,
    probe_single_video_url,
    probe_youtube_watch_html,
    resolve_youtube_channel,
)
from ..pipeline.nonoka_sync import (
    inspect_nonoka_sync_status,
    load_render_plan,
    out_to_src,
    read_nonoka_disk_document,
    write_recolor_request,
)
from ..pipeline.notifier import NotificationConfig, Notifier
from ..pipeline.renderer import RenderConfig, estimate_output_size
from ..pipeline.tool_installer import (
    TOOL_CATALOG,
    check_tool_latest_version,
    detect_tool_version,
    install_tool,
    is_tool_version_newer,
    resolve_tool_executable,
)
from ..pipeline.upload_orchestrator import (
    UploadPreconditionError,
    compute_smart_retry_status,
    normalize_retry_config,
    normalize_timeout_config,
    resolve_retry_config,
    resolve_timeout_config,
    start_bilibili_upload,
)
from ..pipeline.voiceprint import (
    EMBEDDING_DIM,
    detect_collab_vtubers,
    extract_embedding_via_nonoka,
    extract_wav_clip,
    pack_embedding,
)
from ..system.autostart import AutostartManager
from ..system.diagnostics import build_diagnostics_zip, redact_text
from ..system.file_dialog import pick_local_file
from ..system.fonts import list_system_fonts
from ..system.process import hidden_subprocess_kwargs
from ..system.proxy import (
    DIRECT_PROXY_SENTINEL,
    apply_httpx_proxy_kwargs,
    detect_system_proxy,
    is_valid_proxy_url,
    normalize_proxy_url,
    resolve_effective_proxy,
    resolve_proxy_info,
)
from ..system.updater import (
    APP_VERSION,
    AppUpdateManager,
    check_github_update,
    resolve_auto_update_config,
)
from ..worker.runner import EventHub, SerialWorker
from ..worker.scheduler import PollScheduler

_VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts"}
_ALLOWED_MEDIA_FILES = {
    "cover_marked.jpg",
    "cover_custom.jpg",
    "source.jpg",
    "output.mp4",
    "source.mp4",
    "final.ass",
    "final.srt",
}


_RETRY_TARGET_ALLOWLIST = {
    VideoStatus.QUEUED_DOWNLOAD,
    VideoStatus.QUEUED_AI,
    VideoStatus.COLORING_ASS,
    VideoStatus.RENDERING,
    VideoStatus.POST_PROCESSING,
}
_INFLIGHT_EXEC_STATUSES = {
    VideoStatus.DOWNLOADING,
    VideoStatus.PROCESSING_AI,
    VideoStatus.UPLOADING,
}
_MAX_VOICEPRINT_BYTES = 30 * 1024 * 1024
_MAX_VOICEPRINT_B64_LEN = int(_MAX_VOICEPRINT_BYTES * 4 / 3) + 1024
_MAX_COVER_BYTES = 20 * 1024 * 1024
_MAX_COVER_B64_LEN = int(_MAX_COVER_BYTES * 4 / 3) + 1024
_VALID_RENDER_PRESETS = {
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
}


class VideoReviewUpdate(BaseModel):
    vtuber_id: int | None = None
    collab_vtuber_ids: list[int] | None = None
    title_zh: str | None = Field(default=None, max_length=200)
    desc_zh: str | None = Field(default=None, max_length=4000)
    keep_forever: bool | None = None
    publish_template_id: int | None = None
    bili_tid: int | None = None
    bili_tags: list[str] | None = None
    bili_season_id: int | None = None
    bili_section_id: int | None = None
    publish_mode: PublishMode | None = None
    delay_hours: int | None = Field(default=None, ge=4, le=48)


class VideoCoverUpdatePayload(BaseModel):
    mode: str = Field(default="badge", pattern="^(badge|frame|upload|reset)$")
    badge_text: str | None = None
    accent_hex: str | None = Field(default=None, pattern=r"^(?:|#[0-9A-Fa-f]{6})$")
    position: str | None = Field(default=None, pattern="^(top-left|top-right|bottom-left|bottom-right)$")
    timestamp_sec: float | None = Field(default=None, ge=0.0)
    frame_source: str = Field(default="source", pattern="^(source|output)$")
    image_base64: str | None = None


class DetectCollabPayload(BaseModel):
    apply: bool = True


class ManualUploadPayload(BaseModel):
    publish_mode: PublishMode | None = None
    delay_hours: int | None = None
    tid: int | None = None
    tags: list[str] | None = None
    season_id: int | None = None
    section_id: int | None = None
    publish_template_id: int | None = None
    title_zh: str | None = None
    desc_zh: str | None = None
    dry_run: bool = False
    force_reupload: bool = False
    line: str = ""


class VideoSeasonAttachPayload(BaseModel):
    season_id: int
    section_id: int | None = None
    title: str = ""


class TimelineGeneratePayload(BaseModel):
    mode: str | None = Field(default=None, pattern="^(auto|qa_list|highlights)$")
    custom_prompt: str = Field(default="", max_length=400)
    enable_chapters: bool | None = None


class TimelineUpdatePayload(BaseModel):
    items: list[TimelineItem] | None = None
    chapters: list[TimelineChapter] | None = None
    publish_options: TimelinePublishOptions | None = None
    renormalize_chapters: bool = False


class TimelineTestLlmPayload(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_sec: int = Field(default=30, ge=5, le=120)


class RenderEstimatePayload(BaseModel):
    duration_sec: float = 1800.0
    video_row_id: int | None = None
    source_height: int = 1080
    scale_height: int = 0
    fps: float = 30.0
    crf: int = 21
    prefer_nvenc: bool = True
    preset: str = "medium"
    audio_bitrate: str = "192k"
    max_bitrate_kbps: int = 0
    complexity: str = "medium"
    source_size_bytes: int = 0


class UpdateDownloadPayload(BaseModel):
    auto_apply: bool | None = None


class UpdateApplyPayload(BaseModel):
    force: bool = False


class ResolveChannelPayload(BaseModel):
    input: str


class NonokaSettingsUpdatePayload(BaseModel):
    keys: dict[str, Any]


class ManualCleanupPayload(BaseModel):
    video_row_ids: list[int] | None = None
    force: bool = True
    delete_media: bool = True
    delete_archives: bool = False


class BatchDeleteVideosPayload(BaseModel):
    video_row_ids: list[int] = Field(default_factory=list)
    delete_files: bool = False
    clean_failed_skipped_files: bool = False


class VoiceprintEnrollPayload(BaseModel):
    filename: str = "sample.wav"
    content_base64: str = ""
    sample_path: str = ""
    precomputed_embedding: list[float] | None = None


class TestNotifyPayload(BaseModel):
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    discord_webhook_url: str | None = None
    generic_webhook_url: str | None = None


class AutostartPayload(BaseModel):
    enabled: bool


class CookieTextPayload(BaseModel):
    content: str


class BiliQrPollPayload(BaseModel):
    auth_code: str


class ToolInstallPayload(BaseModel):
    tool_id: str


class DevPickFilePayload(BaseModel):
    kind: str = "video"


class DevImportLocalVideoPayload(BaseModel):
    video_path: str
    title: str = ""
    vtuber_id: int | None = None
    thumbnail_path: str = ""
    source_url: str = ""


class EnqueueVideoUrlPayload(BaseModel):
    url: str
    vtuber_id: int | None = None
    title: str = ""
    force_requeue: bool = False
    allow_live_wait: bool = False
    collab_vtuber_ids: list[int] | None = None


class EnqueueBatchUrlsPayload(BaseModel):
    urls: list[str] = Field(default_factory=list)
    vtuber_id: int | None = None
    force_requeue: bool = False
    allow_live_wait: bool = False
    collab_vtuber_ids: list[int] | None = None


class VideoPriorityPayload(BaseModel):
    pinned: bool = True


class TestProxyPayload(BaseModel):
    proxy_mode: str | None = None
    proxy: str | None = None


class OpenNonokaPayload(BaseModel):
    restart_if_running: bool = False


def _cookie_file_status(path: Path, *, is_json: bool = False) -> dict[str, Any]:
    if not is_json:
        return inspect_youtube_cookies(path)
    empty: dict[str, Any] = {
        "configured": False,
        "line_count": 0,
        "path": str(path),
        "updated_at": "",
        "mid": 0,
        "expires_at": "",
        "expired": False,
        "expiring_soon": False,
        "warning": "",
    }
    if not path.is_file():
        return empty
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        info = inspect_biliup_cookies(path)
        return {
            "configured": bool(info["configured"]),
            "line_count": int(info["line_count"]),
            "path": str(path),
            "updated_at": mtime,
            "mid": int(info["mid"]),
            "expires_at": str(info["expires_at"]),
            "expired": bool(info["expired"]),
            "expiring_soon": bool(info["expiring_soon"]),
            "warning": str(info["warning"]),
        }
    except Exception:  # noqa: BLE001
        return empty


def create_router(
    config: AppConfig,
    repo: Repository,
    worker: SerialWorker,
    scheduler: PollScheduler,
    events: EventHub,
    *,
    autostart: AutostartManager | None = None,
    nonoka_sessions: NonokaSessionManager | None = None,
    updater: AppUpdateManager | None = None,
    enable_background_avatar_sync: bool = True,
) -> APIRouter:
    router = APIRouter()
    autostart_mgr = autostart or AutostartManager()
    session_mgr = nonoka_sessions or NonokaSessionManager()
    update_mgr = updater or AppUpdateManager(
        logs_dir=config.logs_dir,
        events=events,
        is_busy_fn=lambda: bool(
            (snap := worker.snapshot()).get("active_video_id") is not None or snap.get("active_upload") is not None
        ),
    )
    tool_install_state: dict[str, dict[str, Any]] = {}
    tool_latest_versions: dict[str, str] = {}
    tool_install_lock = threading.Lock()

    def _build_detector() -> NonokaDetector:
        nonoka_cfg = repo.get_setting("nonoka", {}) or {}
        return NonokaDetector(
            data_dir_override=nonoka_cfg.get("data_dir") or None,
            source_dir_override=nonoka_cfg.get("source_dir") or None,
            python_override=nonoka_cfg.get("python_path") or None,
            desktop_exe_override=nonoka_cfg.get("desktop_exe") or None,
        )

    def _video_work_dir(video: Any) -> Path:
        if video.work_dir:
            return Path(video.work_dir)
        return config.videos_dir / f"{video.platform}_{video.video_id}"

    def _serialize_video(video: Any) -> dict[str, Any]:
        data = video.model_dump()
        work_dir = _video_work_dir(video)
        has_local_dir = False
        has_video_file = False
        try:
            if work_dir.is_dir():
                has_local_dir = True
                for entry in work_dir.iterdir():
                    if entry.is_file() and entry.suffix.lower() in _VIDEO_EXTENSIONS:
                        has_video_file = True
                        break
        except OSError:
            pass
        data["has_local_dir"] = has_local_dir
        data["has_video_file"] = has_video_file
        return data

    def _delete_video_work_dir(video: Any) -> bool:
        work_dir = _video_work_dir(video)
        try:
            resolved_root = config.videos_dir.resolve()
            resolved_work = work_dir.resolve()
            if resolved_work != resolved_root and resolved_root in resolved_work.parents and resolved_work.is_dir():
                shutil.rmtree(resolved_work, ignore_errors=True)
                return not resolved_work.exists()
        except OSError:
            return False
        return False

    def _find_original_thumbnail(work_dir: Path) -> Path | None:
        direct = work_dir / "source.jpg"
        if direct.is_file():
            return direct
        if work_dir.is_dir():
            for cand in work_dir.glob("source.*"):
                if cand.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    return cand
        return None

    def _resolve_cover_base(work_dir: Path) -> Path | None:
        custom = work_dir / "cover_custom.jpg"
        if custom.is_file():
            return custom
        return _find_original_thumbnail(work_dir)

    def _read_cover_settings(work_dir: Path, vtuber: Any) -> dict[str, Any]:
        default_badge = vtuber.badge_text if vtuber else ""
        default_accent = vtuber.primary_color if vtuber else "#FF7EB6"
        data: dict[str, Any] = {
            "badge_text": default_badge,
            "accent_hex": default_accent,
            "position": "top-left",
        }
        settings_path = work_dir / "cover_settings.json"
        if settings_path.is_file():
            try:
                loaded = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    if isinstance(loaded.get("badge_text"), str):
                        data["badge_text"] = loaded["badge_text"]
                    if isinstance(loaded.get("accent_hex"), str) and loaded["accent_hex"].strip():
                        data["accent_hex"] = loaded["accent_hex"].strip()
                    if loaded.get("position") in {"top-left", "top-right", "bottom-left", "bottom-right"}:
                        data["position"] = loaded["position"]
            except (OSError, json.JSONDecodeError):
                pass
        data["has_custom_base"] = (work_dir / "cover_custom.jpg").is_file()
        return data

    def _write_cover_settings(work_dir: Path, *, badge_text: str, accent_hex: str, position: str) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "cover_settings.json").write_text(
            json.dumps(
                {
                    "badge_text": badge_text,
                    "accent_hex": accent_hex,
                    "position": position,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _ensure_video_not_active(video: Any, action_label: str, *, strict_status: bool = True) -> None:
        snap = worker.snapshot()
        is_running_here = snap.get("active_video_id") == video.id or worker.is_uploading(video.id)
        is_blocked_status = (
            video.status in ACTIVE_CLEANUP_BLOCKED_STATUSES
            if strict_status
            else video.status in _INFLIGHT_EXEC_STATUSES
        )
        if is_running_here or is_blocked_status:
            raise HTTPException(
                status_code=409,
                detail=f"该任务正在执行中，请先点击「取消」等待停止后再{action_label}。",
            )

    # ------------------------------------------------------------------
    # System & External Dependency Gatekeeper
    # ------------------------------------------------------------------
    def _build_finesub_detector() -> FinesubDetector:
        fs_cfg = repo.get_setting("finesub", {}) or {}
        return FinesubDetector(
            cli_override=fs_cfg.get("cli_path") or None,
            work_dir_override=fs_cfg.get("work_dir") or None,
        )

    @router.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        engine_backend = str(repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()
        if engine_backend not in {"nonoka", "finesub"}:
            engine_backend = "nonoka"
        nonoka_det = _build_detector().detect()
        finesub_det = _build_finesub_detector().detect()
        active_det = finesub_det if engine_backend == "finesub" else nonoka_det

        nonoka_cfg = repo.get_setting("nonoka", {}) or {}
        desktop_exe = find_nonoka_desktop_exe(
            str(nonoka_cfg.get("desktop_exe") or ""),
            nonoka_det.data_dir,
        )

        upload_cfg = repo.get_setting("upload", {}) or {}
        dl_cfg = repo.get_setting("download", {}) or {}
        render_cfg = repo.get_setting("render", {}) or {}

        yt_dlp_path = resolve_tool_executable("yt-dlp", config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or ""))
        ffmpeg_path = resolve_tool_executable("ffmpeg", config.tools_dir, str(render_cfg.get("ffmpeg_bin") or ""))
        node_path = resolve_tool_executable("node", config.tools_dir, str(dl_cfg.get("node_bin") or ""))
        biliup_path = resolve_tool_executable("biliup", config.tools_dir, str(upload_cfg.get("biliup_bin") or ""))

        resolved_yt_cookie = resolve_youtube_cookies_file(config.cookies_dir, dl_cfg)
        yt_cookie_path = Path(resolved_yt_cookie) if resolved_yt_cookie else (config.cookies_dir / "youtube_cookies.txt")
        bili_cookie_path = config.cookies_dir / "biliup_cookies.json"
        yt_cookie_st = _cookie_file_status(yt_cookie_path, is_json=False)
        bili_cookie_st = _cookie_file_status(bili_cookie_path, is_json=True)

        cleanup_raw = repo.get_setting("cleanup_policy")
        cleanup_policy = CleanupPolicy(**cleanup_raw) if isinstance(cleanup_raw, dict) else CleanupPolicy()
        onboarding_raw = repo.get_setting("onboarding", {}) or {}
        dep_check_dismissed = bool(onboarding_raw.get("dep_check_dismissed", False)) if isinstance(onboarding_raw, dict) else False
        desktop_running = is_nonoka_desktop_running(str(desktop_exe or "")) or bool(nonoka_det.desktop_running)
        tl_cfg = resolve_effective_timeline_config(repo.get_setting("timeline", {}))

        return {
            "app_version": APP_VERSION,
            "developer_mode": bool(repo.get_setting("developer_mode", False)),
            "engine_backend": engine_backend,
            "nonoka": active_det.model_dump(),
            "nonoka_detection": nonoka_det.model_dump(),
            "finesub_detection": finesub_det.model_dump(),
            "nonoka_desktop_exe": str(desktop_exe) if desktop_exe else "",
            "nonoka_desktop_running": desktop_running,
            "onboarding": {"dep_check_dismissed": dep_check_dismissed},
            "can_run_ai": active_det.can_run_ai,
            "worker": worker.snapshot(),
            "tools": {
                "yt_dlp": yt_dlp_path,
                "ffmpeg": ffmpeg_path,
                "node": node_path,
                "biliup": biliup_path,
                "biliup_available": bool(biliup_path),
                "biliup_logged_in": bili_cookie_st["configured"],
            },
            "cookies": {
                "youtube": yt_cookie_st,
                "bilibili": bili_cookie_st,
            },
            "cleanup_policy": cleanup_policy.model_dump(),
            "monitor": scheduler.get_monitor_config(),
            "proxy": resolve_proxy_info(repo),
            "timeouts": resolve_timeout_config(repo),
            "retry": resolve_retry_config(repo),
            "auto_upload_all": bool(upload_cfg.get("auto_upload_all", False)),
            "timeline": {
                "enabled": tl_cfg.enabled,
                "enable_chapters": tl_cfg.enable_chapters,
                "auto_post_comment": tl_cfg.auto_post_comment,
                "auto_submit_chapters": tl_cfg.auto_submit_chapters,
                "llm_provider_mode": tl_cfg.llm_provider_mode,
                "custom_llm_configured": bool(tl_cfg.custom_llm_base_url.strip() and tl_cfg.custom_llm_model.strip()),
            },
            "auto_update": resolve_auto_update_config(repo.get_setting("auto_update")),
            "update_state": update_mgr.get_status(),
            "ai_engine_profiles": ENGINE_LIMIT_PROFILES,
            "data_dir": str(config.data_dir),
        }

    @router.get("/api/system/diagnostics/export")
    def export_diagnostics() -> Response:
        """Export a redacted diagnostic ZIP bundle (summary, recent tasks/events, desktop.log)."""
        zip_bytes, filename = build_diagnostics_zip(
            config=config,
            repo=repo,
            system_snapshot=system_status(),
            recent_events=events.recent_events(),
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/api/system/fonts")
    def get_system_fonts() -> list[str]:
        return list_system_fonts()

    @router.get("/api/subtitle-presets")
    def list_subtitle_presets() -> list[dict[str, Any]]:
        return [p.model_dump() for p in repo.list_subtitle_presets()]

    @router.post("/api/subtitle-presets", status_code=201)
    def create_subtitle_preset(payload: SubtitlePresetCreate) -> dict[str, Any]:
        try:
            StyleProfile.model_validate(payload.style)
        except (ValidationError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"字幕样式参数无效：{exc}") from exc
        try:
            return repo.create_subtitle_preset(payload).model_dump()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="字幕样式模板名称已存在") from exc

    @router.patch("/api/subtitle-presets/{preset_id}")
    def update_subtitle_preset(preset_id: int, payload: SubtitlePresetUpdate) -> dict[str, Any]:
        if payload.style is not None:
            try:
                StyleProfile.model_validate(payload.style)
            except (ValidationError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"字幕样式参数无效：{exc}") from exc
        try:
            updated = repo.update_subtitle_preset(preset_id, payload)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="字幕样式模板名称已存在") from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="字幕样式模板不存在")
        # Keep active `subtitle_style` setting synchronized when updating the active/default preset
        if payload.style is not None:
            cur_style = repo.get_setting("subtitle_style", {}) or {}
            active_pid = cur_style.get("active_preset_id") if isinstance(cur_style, dict) else None
            if active_pid is None or active_pid == preset_id or updated.is_default:
                synced = dict(updated.style)
                synced["active_preset_id"] = preset_id
                if isinstance(synced.get("ja"), dict) and "visible" in synced["ja"]:
                    synced["show_source_lane"] = bool(synced["ja"]["visible"])
                repo.set_setting("subtitle_style", synced)
        return updated.model_dump()

    @router.delete("/api/subtitle-presets/{preset_id}")
    def delete_subtitle_preset(preset_id: int) -> dict[str, bool]:
        if not repo.delete_subtitle_preset(preset_id):
            raise HTTPException(status_code=404, detail="字幕样式模板不存在")
        return {"deleted": True}

    @router.get("/api/system/check-update")
    def check_update(auto_download: bool = False) -> dict[str, Any]:
        proxy = resolve_effective_proxy(repo)
        res = check_github_update(current_version=APP_VERSION, proxy=proxy)
        auto_cfg = resolve_auto_update_config(repo.get_setting("auto_update"))
        if auto_download and auto_cfg["enabled"] and res.get("has_update") and res.get("can_auto_update") and res.get("asset_url"):
            try:
                update_mgr.start_download(
                    version=str(res.get("latest_version") or ""),
                    asset_url=str(res.get("asset_url") or ""),
                    asset_name=str(res.get("asset_name") or ""),
                    asset_size=int(res.get("asset_size") or 0),
                    asset_sha256=str(res.get("asset_sha256") or ""),
                    proxy=proxy,
                    auto_apply=auto_cfg["auto_apply_when_idle"],
                )
            except Exception:  # noqa: BLE001
                pass
        res["update_state"] = update_mgr.get_status()
        return res

    @router.get("/api/system/update/status")
    def get_update_status() -> dict[str, Any]:
        return update_mgr.get_status()

    @router.post("/api/system/update/download")
    def start_update_download(payload: UpdateDownloadPayload | None = None) -> dict[str, Any]:
        proxy = resolve_effective_proxy(repo)
        info = check_github_update(current_version=APP_VERSION, proxy=proxy)
        if info.get("status") == "error":
            raise HTTPException(status_code=502, detail=str(info.get("message") or "检查更新失败"))
        if not info.get("has_update"):
            raise HTTPException(status_code=400, detail=f"当前已是最新版本（{APP_VERSION}），无需更新。")
        asset_url = str(info.get("asset_url") or "")
        if not asset_url:
            raise HTTPException(
                status_code=400,
                detail="最新 Release 中未找到 Windows 压缩包附件，请前往 GitHub 页面手动下载。",
            )
        auto_cfg = resolve_auto_update_config(repo.get_setting("auto_update"))
        effective_auto_apply = (
            payload.auto_apply
            if (payload is not None and payload.auto_apply is not None)
            else auto_cfg["auto_apply_when_idle"]
        )
        try:
            return update_mgr.start_download(
                version=str(info.get("latest_version") or ""),
                asset_url=asset_url,
                asset_name=str(info.get("asset_name") or ""),
                asset_size=int(info.get("asset_size") or 0),
                asset_sha256=str(info.get("asset_sha256") or ""),
                proxy=proxy,
                auto_apply=effective_auto_apply,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/system/update/apply")
    def apply_staged_update(payload: UpdateApplyPayload | None = None) -> dict[str, Any]:
        force = bool(payload.force) if payload is not None else False
        try:
            return update_mgr.apply_update(force=force)
        except RuntimeError as exc:
            msg = str(exc)
            code = 409 if "正在执行" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc

    @router.post("/api/system/update/cancel")
    def cancel_update() -> dict[str, Any]:
        return update_mgr.cancel()

    _UNAVAILABLE_NONOKA_CODES = {
        NonokaStatus.NOT_INSTALLED.value,
        NonokaStatus.RUNTIME_INCOMPLETE.value,
        NonokaStatus.CONFLICT_DESKTOP_RUNNING.value,
    }

    @router.get("/api/system/nonoka-settings")
    def get_nonoka_settings() -> dict[str, Any]:
        """Strictly read Nonoka Sub X live global LLM provider/model routing settings (sharing active sidecar)."""
        try:
            with session_mgr.lease(_build_detector(), startup_timeout_sec=20.0, refresh_caps=False) as (adapter, _caps):
                return adapter.get_settings()
        except NonokaSidecarError as exc:
            status_code = 503 if exc.code in _UNAVAILABLE_NONOKA_CODES else 502
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.put("/api/system/nonoka-settings")
    def update_nonoka_settings(payload: NonokaSettingsUpdatePayload) -> dict[str, Any]:
        """Strictly write LLM provider/model route & key changes back to Nonoka Sub X (sharing active sidecar)."""
        try:
            with session_mgr.lease(_build_detector(), startup_timeout_sec=20.0, refresh_caps=False) as (adapter, _caps):
                return adapter.update_settings_keys(payload.keys)
        except NonokaSidecarError as exc:
            status_code = 503 if exc.code in _UNAVAILABLE_NONOKA_CODES else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/system/nonoka-capabilities")
    def nonoka_capabilities() -> dict[str, Any]:
        """Query the user's installed external Nonoka Sub X for live ASR engines & LLM models (sharing active sidecar)."""
        try:
            with session_mgr.lease(_build_detector(), startup_timeout_sec=20.0, refresh_caps=True) as (adapter, caps):
                settings_data = {}
                try:
                    settings_data = adapter.get_settings()
                except Exception:  # noqa: BLE001
                    settings_data = {}
                return {
                    "transcription_engines": caps.get("transcription_engines") or [],
                    "correction_engines": caps.get("correction_engines") or [],
                    "devices": caps.get("devices") or [],
                    "settings": settings_data,
                }
        except NonokaSidecarError as exc:
            status_code = 503 if exc.code in _UNAVAILABLE_NONOKA_CODES else 502
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/system/nonoka-knowledge")
    def get_nonoka_knowledge() -> dict[str, Any]:
        """List existing Nonoka Sub X knowledge-base subjects (sharing active sidecar)."""
        try:
            with session_mgr.lease(_build_detector(), startup_timeout_sec=20.0, refresh_caps=False) as (adapter, _caps):
                entries = adapter.list_knowledge_entries()
                return {"entries": entries}
        except NonokaSidecarError as exc:
            status_code = 503 if exc.code in _UNAVAILABLE_NONOKA_CODES else 502
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/system/test-proxy")
    def test_proxy_connectivity(payload: TestProxyPayload | None = None) -> dict[str, Any]:
        """Test reachability and latency to YouTube & Bilibili using saved or draft proxy settings."""
        if payload is not None and payload.proxy_mode in {"system", "custom", "none"}:
            mode = payload.proxy_mode
            if mode == "none":
                eff_proxy = DIRECT_PROXY_SENTINEL
                display_proxy = ""
            elif mode == "custom":
                display_proxy = normalize_proxy_url(payload.proxy or "")
                eff_proxy = display_proxy
            else:
                display_proxy = detect_system_proxy()
                eff_proxy = display_proxy
        else:
            eff_proxy = resolve_effective_proxy(repo)
            display_proxy = "" if eff_proxy == DIRECT_PROXY_SENTINEL else eff_proxy

        def _probe(target_url: str) -> dict[str, Any]:
            t0 = time.perf_counter()
            kwargs: dict[str, Any] = {
                "timeout": 8.0,
                "follow_redirects": True,
                "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Auto-Yaki/1.4"},
            }
            apply_httpx_proxy_kwargs(kwargs, eff_proxy)
            try:
                with httpx.Client(**kwargs) as client:
                    resp = client.get(target_url)
                ms = int(round((time.perf_counter() - t0) * 1000))
                ok = 200 <= resp.status_code < 400
                return {
                    "ok": ok,
                    "status_code": resp.status_code,
                    "latency_ms": ms,
                    "error": "" if ok else f"HTTP {resp.status_code}",
                }
            except Exception as exc:  # noqa: BLE001
                ms = int(round((time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "status_code": 0,
                    "latency_ms": ms,
                    "error": str(exc).splitlines()[0][:180],
                }

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_yt = pool.submit(_probe, "https://www.youtube.com/generate_204")
            f_bili = pool.submit(_probe, "https://api.bilibili.com/x/web-interface/nav")
            yt_res = f_yt.result()
            bili_res = f_bili.result()

        return {
            "effective_proxy": display_proxy,
            "youtube": yt_res,
            "bilibili": bili_res,
        }

    # ------------------------------------------------------------------
    # Tool Catalog & One-Click Downloader
    # ------------------------------------------------------------------
    @router.get("/api/tools/catalog")
    def get_tools_catalog() -> list[dict[str, Any]]:
        dl_cfg = repo.get_setting("download", {}) or {}
        render_cfg = repo.get_setting("render", {}) or {}
        upload_cfg = repo.get_setting("upload", {}) or {}
        configured_map = {
            "yt-dlp": str(dl_cfg.get("yt_dlp_bin") or ""),
            "ffmpeg": str(render_cfg.get("ffmpeg_bin") or ""),
            "node": str(dl_cfg.get("node_bin") or ""),
            "biliup": str(upload_cfg.get("biliup_bin") or ""),
        }
        items: list[dict[str, Any]] = []
        with tool_install_lock:
            states = {k: dict(v) for k, v in tool_install_state.items()}
            latest_map = dict(tool_latest_versions)
        for entry in TOOL_CATALOG:
            tid = entry["id"]
            resolved = resolve_tool_executable(tid, config.tools_dir, configured_map.get(tid, ""))
            installed_ver = detect_tool_version(tid, resolved) if resolved else ""
            latest_ver = latest_map.get(tid, "")
            has_update = is_tool_version_newer(latest_ver, installed_ver)
            items.append(
                {
                    **entry,
                    "installed": bool(resolved),
                    "resolved_path": resolved,
                    "version": installed_ver,
                    "latest_version": latest_ver,
                    "has_update": has_update,
                    "install_state": states.get(tid, {"running": False, "progress": 0.0, "message": "", "error": ""}),
                }
            )
        return items

    @router.post("/api/tools/check-updates")
    def check_tools_updates() -> dict[str, Any]:
        """Check upstream latest versions for yt-dlp / biliup / node and return updated catalog."""
        proxy = resolve_effective_proxy(repo)
        check_ids = ["yt-dlp", "biliup", "node"]
        found: dict[str, str] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futs = {pool.submit(check_tool_latest_version, tid, proxy=proxy): tid for tid in check_ids}
            for fut, tid in futs.items():
                try:
                    ver = fut.result()
                except Exception:  # noqa: BLE001
                    ver = ""
                if ver:
                    found[tid] = ver
        with tool_install_lock:
            tool_latest_versions.update(found)
        return {"latest": found, "catalog": get_tools_catalog()}

    @router.post("/api/tools/install", status_code=202)
    def trigger_tool_install(payload: ToolInstallPayload) -> dict[str, Any]:
        valid_ids = {item["id"] for item in TOOL_CATALOG}
        if payload.tool_id not in valid_ids:
            raise HTTPException(status_code=400, detail=f"Unknown tool_id: {payload.tool_id}")
        with tool_install_lock:
            cur = tool_install_state.get(payload.tool_id)
            if cur and cur.get("running"):
                return {"tool_id": payload.tool_id, "status": "already_running"}
            tool_install_state[payload.tool_id] = {
                "running": True,
                "progress": 1.0,
                "message": "准备下载...",
                "error": "",
            }

        proxy = resolve_effective_proxy(repo)

        def _worker() -> None:
            def _prog(pct: float, msg: str) -> None:
                with tool_install_lock:
                    tool_install_state[payload.tool_id] = {
                        "running": True,
                        "progress": round(pct, 1),
                        "message": msg,
                        "error": "",
                    }
                events.publish("tools.install", {"tool_id": payload.tool_id, "progress": round(pct, 1), "message": msg})

            try:
                exe_path = install_tool(payload.tool_id, config.tools_dir, proxy=proxy, on_progress=_prog)
                with tool_install_lock:
                    tool_install_state[payload.tool_id] = {
                        "running": False,
                        "progress": 100.0,
                        "message": f"安装完成：{exe_path}",
                        "error": "",
                    }
                events.publish("tools.installed", {"tool_id": payload.tool_id, "path": exe_path})
            except Exception as exc:  # noqa: BLE001
                with tool_install_lock:
                    tool_install_state[payload.tool_id] = {
                        "running": False,
                        "progress": 0.0,
                        "message": "",
                        "error": str(exc),
                    }
                events.publish("tools.install_failed", {"tool_id": payload.tool_id, "error": str(exc)})

        threading.Thread(target=_worker, name=f"install-{payload.tool_id}", daemon=True).start()
        return {"tool_id": payload.tool_id, "status": "started"}

    # ------------------------------------------------------------------
    # In-App Cookies Management (YouTube Netscape & Bilibili JSON)
    # ------------------------------------------------------------------
    @router.get("/api/settings/cookies/status")
    def cookies_status() -> dict[str, Any]:
        dl_cfg = repo.get_setting("download", {}) or {}
        resolved_yt = resolve_youtube_cookies_file(config.cookies_dir, dl_cfg)
        yt_path = Path(resolved_yt) if resolved_yt else (config.cookies_dir / "youtube_cookies.txt")
        bili_path = config.cookies_dir / "biliup_cookies.json"
        return {
            "youtube": _cookie_file_status(yt_path, is_json=False),
            "bilibili": _cookie_file_status(bili_path, is_json=True),
        }

    @router.put("/api/settings/cookies/youtube")
    def save_youtube_cookies(payload: CookieTextPayload) -> dict[str, Any]:
        try:
            normalized_text, _ = normalize_youtube_cookies_text(payload.content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        config.cookies_dir.mkdir(parents=True, exist_ok=True)
        dest = config.cookies_dir / "youtube_cookies.txt"
        atomic_write_text(dest, normalized_text)
        dl_cfg = dict(repo.get_setting("download", {}) or {})
        dl_cfg["cookies_file"] = str(dest)
        repo.set_setting("download", dl_cfg)
        return _cookie_file_status(dest, is_json=False)

    @router.delete("/api/settings/cookies/youtube")
    def clear_youtube_cookies() -> dict[str, Any]:
        dest = config.cookies_dir / "youtube_cookies.txt"
        dest.unlink(missing_ok=True)
        dl_cfg = dict(repo.get_setting("download", {}) or {})
        if dl_cfg.get("cookies_file"):
            dl_cfg["cookies_file"] = ""
            repo.set_setting("download", dl_cfg)
        return _cookie_file_status(dest, is_json=False)

    @router.put("/api/settings/cookies/bilibili")
    def save_bilibili_cookies(payload: CookieTextPayload) -> dict[str, Any]:
        content = payload.content.lstrip("\ufeff").strip()
        if not content:
            raise HTTPException(status_code=400, detail="B 站 cookies.json 内容不能为空")
        try:
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError("JSON 顶层必须是对象")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"B 站 Cookies JSON 格式无效：{exc}") from exc
        config.cookies_dir.mkdir(parents=True, exist_ok=True)
        dest = config.cookies_dir / "biliup_cookies.json"
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return _cookie_file_status(dest, is_json=True)

    @router.delete("/api/settings/cookies/bilibili")
    def clear_bilibili_cookies() -> dict[str, Any]:
        dest = config.cookies_dir / "biliup_cookies.json"
        dest.unlink(missing_ok=True)
        return _cookie_file_status(dest, is_json=True)

    @router.post("/api/bilibili/qr/start")
    def start_bilibili_qr() -> dict[str, str]:
        proxy = resolve_effective_proxy(repo)
        try:
            return request_tv_qrcode(proxy=proxy)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/bilibili/qr/poll")
    def poll_bilibili_qr(payload: BiliQrPollPayload) -> dict[str, Any]:
        proxy = resolve_effective_proxy(repo)
        dest = config.cookies_dir / "biliup_cookies.json"
        try:
            res = poll_tv_qrcode(payload.auth_code, dest, proxy=proxy)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if res.get("status") == "confirmed":
            res["cookie_status"] = _cookie_file_status(dest, is_json=True)
        return res

    @router.post("/api/youtube/resolve-channel")
    def resolve_channel(payload: ResolveChannelPayload) -> dict[str, str]:
        proxy = resolve_effective_proxy(repo)
        dl_cfg = repo.get_setting("download", {}) or {}
        yt_dlp_bin = (
            resolve_tool_executable("yt-dlp", config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or ""))
            or "yt-dlp"
        )
        try:
            return resolve_youtube_channel(payload.input, proxy=proxy, yt_dlp_bin=yt_dlp_bin)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/youtube/avatar-preview")
    def preview_youtube_avatar(url: str = Query(..., min_length=8)) -> Response:
        """Proxy an allow-listed YouTube avatar CDN image so preview works cleanly behind local proxies."""
        proxy = resolve_effective_proxy(repo)
        try:
            data, ctype = download_image_bytes(url, proxy=proxy, timeout=12.0)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"预览头像加载失败：{exc}") from exc
        return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})

    # ------------------------------------------------------------------
    # Bilibili Partitions & Publish Templates
    # ------------------------------------------------------------------
    @router.get("/api/bilibili/partitions")
    def get_bilibili_partitions() -> list[dict[str, object]]:
        return BILIBILI_PARTITIONS

    @router.get("/api/bilibili/seasons")
    def get_bilibili_seasons() -> dict[str, Any]:
        cookies_path = config.cookies_dir / "biliup_cookies.json"
        if not cookies_path.is_file():
            return {"configured": False, "seasons": [], "error": ""}
        try:
            seasons = list_bilibili_seasons(cookies_path, proxy=resolve_effective_proxy(repo))
            return {
                "configured": True,
                "seasons": [s.model_dump() for s in seasons],
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001 - degrade gracefully for UI rendering
            return {"configured": True, "seasons": [], "error": str(exc)}

    @router.get("/api/publish-templates")
    def list_publish_templates() -> list[dict[str, Any]]:
        return [t.model_dump() for t in repo.list_publish_templates()]

    @router.post("/api/publish-templates", status_code=201)
    def create_publish_template(payload: PublishTemplateCreate) -> dict[str, Any]:
        clean_payload = payload.model_copy(
            update={"timeline_override": normalize_timeline_override(payload.timeline_override)}
        )
        try:
            return repo.create_publish_template(clean_payload).model_dump()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="模板名称已存在") from exc

    @router.patch("/api/publish-templates/{template_id}")
    def update_publish_template(template_id: int, payload: PublishTemplateUpdate) -> dict[str, Any]:
        fields_set = payload.model_fields_set
        clean_payload = payload
        if "timeline_override" in fields_set:
            clean_payload = payload.model_copy(
                update={"timeline_override": normalize_timeline_override(payload.timeline_override)}
            )
        try:
            updated = repo.update_publish_template(template_id, clean_payload)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="模板名称已存在") from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="发布模板不存在")
        return updated.model_dump()

    @router.delete("/api/publish-templates/{template_id}")
    def delete_publish_template(template_id: int) -> dict[str, bool]:
        if not repo.delete_publish_template(template_id):
            raise HTTPException(status_code=404, detail="发布模板不存在")
        return {"deleted": True}

    @router.post("/api/videos/{video_row_id}/open-in-nonoka")
    def open_video_in_nonoka(
        video_row_id: int,
        payload: OpenNonokaPayload | None = None,
    ) -> dict[str, Any]:
        """Ensure the video is synced into Nonoka's Home Library and launch (optionally restart) Nonoka Sub X."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        det = _build_detector().detect()
        if not det.data_dir:
            raise HTTPException(status_code=400, detail="未检测到 Nonoka Sub X 数据目录")

        snap = worker.snapshot()
        active_stage = str(snap.get("active_stage") or "")
        if session_mgr.active_leases > 0 or active_stage.startswith("ai"):
            raise HTTPException(
                status_code=409,
                detail="后台正在执行 AI 听译或占用 Nonoka 引擎，请等待当前 AI 任务完成或先暂停/取消后再打开 Nonoka 桌面端。",
            )

        work_dir = _video_work_dir(video)
        source_mp4 = work_dir / "source.mp4"
        if not source_mp4.is_file():
            cands = [
                p
                for p in work_dir.glob("source.*")
                if p.stem == "source" and p.suffix.lower() in _VIDEO_EXTENSIONS and p.is_file() and p.stat().st_size > 0
            ]
            source_mp4 = cands[0] if cands else source_mp4
        if not source_mp4.is_file():
            raise HTTPException(status_code=404, detail="原视频文件不存在（可能已被清理）")

        nonoka_cfg = repo.get_setting("nonoka", {}) or {}
        exe_path = find_nonoka_desktop_exe(str(nonoka_cfg.get("desktop_exe") or ""), det.data_dir)
        exe_str = str(exe_path) if exe_path else str(nonoka_cfg.get("desktop_exe") or "")
        was_running = is_nonoka_desktop_running(exe_str)
        want_restart = bool(payload and payload.restart_if_running)
        restarted = False

        if was_running and want_restart:
            terminate_nonoka_desktop(exe_str, timeout_sec=5.0)
            restarted = True

        media_id = video.nonoka_video_id if is_valid_nonoka_media_id(video.nonoka_video_id) else generate_nonoka_media_id()
        # Ensure Nonoka has the document on disk before launching
        cached_doc_path = work_dir / "nonoka_document.json"
        if cached_doc_path.is_file() and read_nonoka_disk_document(det.data_dir, media_id) is None:
            try:
                cached_doc = json.loads(cached_doc_path.read_text(encoding="utf-8"))
                if isinstance(cached_doc, dict):
                    write_nonoka_document(
                        nonoka_data_dir=Path(det.data_dir),
                        media_id=media_id,
                        document=cached_doc,
                    )
            except Exception:  # noqa: BLE001
                pass

        thumb_src = work_dir / "source.jpg"
        render_cfg = repo.get_setting("render", {}) or {}
        ffmpeg_bin = resolve_tool_executable("ffmpeg", config.tools_dir, str(render_cfg.get("ffmpeg_bin") or ""))
        ffprobe_cand = Path(ffmpeg_bin).with_name("ffprobe.exe") if ffmpeg_bin else None
        ffprobe_exec = str(ffprobe_cand) if (ffprobe_cand and ffprobe_cand.is_file()) else (resolve_tool_executable("ffprobe", config.tools_dir) or "ffprobe")
        entry = register_in_nonoka_library(
            nonoka_data_dir=Path(det.data_dir),
            media_path=source_mp4,
            media_id=media_id,
            title=video.title_zh or video.title_orig or video.video_id,
            duration_sec=float(video.duration_sec or 0),
            thumbnail_source=thumb_src if thumb_src.is_file() else None,
            ffprobe_bin=ffprobe_exec,
        )
        if entry["id"] != video.nonoka_video_id:
            repo.update_video(video.id, nonoka_video_id=entry["id"])

        launched = False
        if exe_path is not None:
            launch_nonoka_desktop(exe_path)
            launched = True

        if restarted and launched:
            msg = "已安全重启 Nonoka Sub X 并刷新首页媒体库"
        elif was_running and not want_restart and launched:
            msg = "已写入媒体库并唤起 Nonoka Sub X（如首页未显示新视频，可选择重启刷新或直接打开原片）"
        elif launched:
            msg = "已同步至 Nonoka 首页媒体库并拉起 Nonoka Sub X"
        else:
            msg = "已写入 Nonoka 首页媒体库；未自动定位到 Nonoka 桌面程序，请在「环境配置」填写 Nonoka Sub X.exe 路径后即可一键拉起。"

        return {
            "registered": True,
            "nonoka_media_id": entry["id"],
            "launched": launched,
            "was_running": was_running,
            "restarted": restarted,
            "desktop_exe": str(exe_path) if exe_path else "",
            "message": msg,
        }

    @router.post("/api/videos/{video_row_id}/open-folder")
    def open_video_folder(video_row_id: int) -> dict[str, Any]:
        """Open the video's local workspace folder safely (restricted strictly to config.videos_dir)."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        work_dir = _video_work_dir(video)
        resolved_root = config.videos_dir.resolve()
        resolved_work = work_dir.resolve()
        if resolved_work != resolved_root and resolved_root not in resolved_work.parents:
            raise HTTPException(status_code=403, detail="禁止访问工作目录以外的路径")
        if not resolved_work.is_dir():
            raise HTTPException(status_code=404, detail="本地视频目录不存在（可能已被清理）")
        target: Path = resolved_work
        for candidate in ("output.mp4", "source.mp4"):
            cand_p = resolved_work / candidate
            if cand_p.is_file():
                target = cand_p
                break
        if target == resolved_work:
            for p in resolved_work.glob("source.*"):
                if p.suffix.lower() in _VIDEO_EXTENSIONS:
                    target = p
                    break
        try:
            open_path_in_explorer(target)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"打开文件夹失败：{exc}") from exc
        return {"opened": True, "path": str(target)}

    @router.get("/api/videos/{video_row_id}/nonoka-sync-status")
    def get_video_nonoka_sync_status(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        det = _build_detector().detect()
        engine_backend = str(repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()
        if engine_backend != "nonoka" or not det.data_dir or not video.nonoka_video_id:
            return inspect_nonoka_sync_status(
                nonoka_data_dir=None,
                media_id="",
                work_dir=_video_work_dir(video),
                source_duration_sec=float(video.duration_sec or 0.0),
            )
        return inspect_nonoka_sync_status(
            nonoka_data_dir=det.data_dir,
            media_id=video.nonoka_video_id,
            work_dir=_video_work_dir(video),
            source_duration_sec=float(video.duration_sec or 0.0),
        )

    # ------------------------------------------------------------------
    # VTubers CRUD & Channel Avatars
    # ------------------------------------------------------------------
    def _serialize_vtuber(v: Any) -> dict[str, Any]:
        data = v.model_dump()
        path = avatar_path_for(config.avatars_dir, v.id)
        if path.is_file():
            try:
                mtime = int(path.stat().st_mtime_ns // 1_000_000)
            except OSError:
                mtime = 0
            data["avatar_cached"] = True
            data["avatar_version"] = mtime
        else:
            data["avatar_cached"] = False
            data["avatar_version"] = 0
        return data

    def _yt_dlp_for_avatar() -> str:
        dl_cfg = repo.get_setting("download", {}) or {}
        return resolve_tool_executable("yt-dlp", config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or "")) or ""

    def _cache_avatar_async(vtuber_id: int, avatar_url: str = "") -> None:
        if not enable_background_avatar_sync:
            return

        def _worker() -> None:
            res = cache_vtuber_avatar(
                repo=repo,
                avatars_dir=config.avatars_dir,
                vtuber_id=vtuber_id,
                proxy=resolve_effective_proxy(repo),
                yt_dlp_bin=_yt_dlp_for_avatar(),
                avatar_url=avatar_url,
            )
            if res.get("ok"):
                events.publish("vtuber.avatar_updated", {"vtuber_id": vtuber_id})

        threading.Thread(target=_worker, name=f"avatar-cache-{vtuber_id}", daemon=True).start()

    @router.get("/api/vtubers")
    def list_vtubers() -> list[dict[str, Any]]:
        return [_serialize_vtuber(v) for v in repo.list_vtubers()]

    @router.post("/api/vtubers", status_code=201)
    def create_vtuber(payload: VtuberCreate) -> dict[str, Any]:
        try:
            created = repo.create_vtuber(payload)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="VTuber channel already exists") from exc
        _cache_avatar_async(created.id, avatar_url=created.avatar_url)
        return _serialize_vtuber(created)

    @router.patch("/api/vtubers/{vtuber_id}")
    def update_vtuber(vtuber_id: int, payload: VtuberUpdate) -> dict[str, Any]:
        before = repo.get_vtuber(vtuber_id)
        if before is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        eff_min = (
            payload.min_auto_duration_sec
            if payload.min_auto_duration_sec is not None
            else before.min_auto_duration_sec
        )
        eff_max = (
            payload.max_auto_duration_sec
            if payload.max_auto_duration_sec is not None
            else before.max_auto_duration_sec
        )
        if eff_min > 0 and eff_min > eff_max:
            raise HTTPException(
                status_code=400,
                detail="最短自动收录时长（秒）不能大于自动压制时长上限（秒）",
            )
        try:
            updated = repo.update_vtuber(vtuber_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        url_changed = (payload.channel_url is not None and payload.channel_url != before.channel_url) or (
            payload.avatar_url is not None and payload.avatar_url != before.avatar_url
        )
        if url_changed or not avatar_path_for(config.avatars_dir, vtuber_id).is_file():
            _cache_avatar_async(
                vtuber_id,
                avatar_url=updated.avatar_url if payload.avatar_url is not None else ("" if payload.channel_url is not None else updated.avatar_url),
            )
        return _serialize_vtuber(updated)

    @router.delete("/api/vtubers/{vtuber_id}")
    def delete_vtuber(vtuber_id: int) -> dict[str, bool]:
        if not repo.delete_vtuber(vtuber_id):
            raise HTTPException(status_code=404, detail="VTuber not found")
        avatar_path_for(config.avatars_dir, vtuber_id).unlink(missing_ok=True)
        vp_dir = config.voiceprints_dir / f"vtb_{int(vtuber_id)}"
        try:
            vp_root = config.voiceprints_dir.resolve()
            resolved_vp_dir = vp_dir.resolve()
            if vp_root in resolved_vp_dir.parents and resolved_vp_dir.is_dir():
                shutil.rmtree(resolved_vp_dir, ignore_errors=True)
        except OSError:
            pass
        return {"deleted": True}

    @router.get("/api/vtubers/{vtuber_id}/avatar")
    def get_vtuber_avatar(vtuber_id: int) -> FileResponse:
        if repo.get_vtuber(vtuber_id) is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        path = avatar_path_for(config.avatars_dir, vtuber_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Avatar not cached yet")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})

    @router.post("/api/vtubers/{vtuber_id}/avatar/refresh")
    def refresh_vtuber_avatar(vtuber_id: int) -> dict[str, Any]:
        """Re-fetch a VTuber's avatar from their channel homepage and refresh local cache."""
        if repo.get_vtuber(vtuber_id) is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        res = cache_vtuber_avatar(
            repo=repo,
            avatars_dir=config.avatars_dir,
            vtuber_id=vtuber_id,
            proxy=resolve_effective_proxy(repo),
            yt_dlp_bin=_yt_dlp_for_avatar(),
            avatar_url="",
        )
        if not res["ok"]:
            raise HTTPException(status_code=502, detail=res["error"] or "刷新头像失败")
        events.publish("vtuber.avatar_updated", {"vtuber_id": vtuber_id})
        latest = repo.get_vtuber(vtuber_id)
        return {
            "ok": True,
            "avatar_url": res["avatar_url"],
            "vtuber": _serialize_vtuber(latest) if latest else None,
        }

    @router.post("/api/vtubers/{vtuber_id}/poll")
    def poll_single_vtuber(vtuber_id: int) -> dict[str, Any]:
        """Trigger immediate polling for a single VTuber channel and return updated poll health."""
        if repo.get_vtuber(vtuber_id) is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        try:
            discovered = scheduler.trigger_poll_vtuber(vtuber_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="VTuber not found") from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"单频道追更失败：{exc}") from exc
        latest = repo.get_vtuber(vtuber_id)
        return {
            "ok": True,
            "discovered": discovered,
            "vtuber": _serialize_vtuber(latest) if latest else None,
        }

    # ------------------------------------------------------------------
    # Multi-VTB Voiceprint Bank (WeSpeaker ResNet34 256-dim)
    # ------------------------------------------------------------------
    @router.get("/api/vtubers/{vtuber_id}/voiceprints")
    def list_vtuber_voiceprints(vtuber_id: int) -> list[dict[str, Any]]:
        if repo.get_vtuber(vtuber_id) is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        return [vp.model_dump() for vp in repo.list_voiceprints(vtuber_id)]

    @router.post("/api/vtubers/{vtuber_id}/voiceprints", status_code=201)
    def enroll_voiceprint(vtuber_id: int, payload: VoiceprintEnrollPayload) -> dict[str, Any]:
        if repo.get_vtuber(vtuber_id) is None:
            raise HTTPException(status_code=404, detail="VTuber not found")

        vtb_dir = config.voiceprints_dir / f"vtb_{vtuber_id}"
        vtb_dir.mkdir(parents=True, exist_ok=True)

        wrote_upload_file = False
        if payload.content_base64:
            raw_b64 = payload.content_base64.strip()
            if len(raw_b64) > _MAX_VOICEPRINT_B64_LEN:
                raise HTTPException(status_code=400, detail="声纹音频样本过大（请控制在 30 MB 以内）")
            raw_stem = Path(payload.filename or "sample.wav").name
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("._") or "sample.wav"
            dest = vtb_dir / f"{uuid.uuid4().hex[:8]}_{safe_name[:80]}"
            try:
                decoded = base64.b64decode(raw_b64)
                if len(decoded) > _MAX_VOICEPRINT_BYTES:
                    raise HTTPException(status_code=400, detail="声纹音频样本过大（请控制在 30 MB 以内）")
                dest.write_bytes(decoded)
            except HTTPException:
                dest.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail=f"Invalid base64 audio payload: {exc}") from exc
            source_audio = dest
            wrote_upload_file = True
        elif payload.sample_path:
            raw_sample = Path(payload.sample_path).expanduser()
            try:
                data_root = config.data_dir.resolve()
                source_audio = raw_sample.resolve()
                if data_root not in source_audio.parents or raw_sample.is_symlink():
                    raise HTTPException(status_code=403, detail="禁止从应用数据目录以外读取声纹样本路径")
            except HTTPException:
                raise
            except OSError as exc:
                raise HTTPException(status_code=400, detail=f"无效的样本路径：{exc}") from exc
            if not source_audio.is_file():
                raise HTTPException(status_code=404, detail="Audio sample file not found")
        else:
            raise HTTPException(status_code=400, detail="Either content_base64 or sample_path is required")

        if payload.precomputed_embedding is not None:
            vec = payload.precomputed_embedding
            if len(vec) != EMBEDDING_DIM or not all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in vec
            ):
                if wrote_upload_file:
                    source_audio.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=400,
                    detail=f"precomputed_embedding 必须是长度为 {EMBEDDING_DIM} 的有效浮点数数组",
                )
        else:
            nonoka_cfg = repo.get_setting("nonoka", {}) or {}
            detector = NonokaDetector(
                data_dir_override=nonoka_cfg.get("data_dir") or None,
                source_dir_override=nonoka_cfg.get("source_dir") or None,
                python_override=nonoka_cfg.get("python_path") or None,
                skip_process_check=True,
            )
            detection = detector.detect()
            if not detection.can_run_ai:
                if wrote_upload_file:
                    source_audio.unlink(missing_ok=True)
                raise HTTPException(status_code=503, detail=detection.message)
            render_cfg = repo.get_setting("render", {}) or {}
            ffmpeg_bin = resolve_tool_executable(
                "ffmpeg", config.tools_dir, str(render_cfg.get("ffmpeg_bin") or "")
            ) or "ffmpeg"
            wav_clip = vtb_dir / f"{uuid.uuid4().hex[:8]}_16k.wav"
            try:
                extract_wav_clip(source_audio, wav_clip, start_sec=0.0, duration_sec=30.0, ffmpeg_bin=ffmpeg_bin)
                vec = extract_embedding_via_nonoka(wav_clip, detection)
            except Exception as exc:  # noqa: BLE001
                if wrote_upload_file:
                    source_audio.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                wav_clip.unlink(missing_ok=True)

        record = repo.create_voiceprint(
            vtuber_id=vtuber_id,
            sample_path=str(source_audio),
            embedding_blob=pack_embedding(vec),
        )
        return record.model_dump()

    @router.delete("/api/voiceprints/{voiceprint_id}")
    def delete_voiceprint(voiceprint_id: int) -> dict[str, bool]:
        existing_vp = repo.get_voiceprint(voiceprint_id)
        if not repo.delete_voiceprint(voiceprint_id):
            raise HTTPException(status_code=404, detail="Voiceprint not found")
        if existing_vp and existing_vp.sample_path:
            try:
                vp_root = config.voiceprints_dir.resolve()
                sp = Path(existing_vp.sample_path).resolve()
                if vp_root in sp.parents and sp.is_file():
                    sp.unlink(missing_ok=True)
            except OSError:
                pass
        return {"deleted": True}

    @router.get("/api/system/autostart")
    def get_autostart() -> dict[str, bool]:
        return {"supported": autostart_mgr.supported, "enabled": autostart_mgr.is_enabled()}

    @router.put("/api/system/autostart")
    def set_autostart(payload: AutostartPayload) -> dict[str, bool]:
        try:
            enabled = autostart_mgr.set_enabled(payload.enabled)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"supported": autostart_mgr.supported, "enabled": enabled}

    # ------------------------------------------------------------------
    # Videos, Review Workbench & Queue Management
    # ------------------------------------------------------------------
    @router.get("/api/videos")
    def list_videos(status: VideoStatus | None = None, limit: int = Query(500, ge=1, le=5000)) -> list[dict[str, Any]]:
        return [_serialize_video(v) for v in repo.list_videos(status=status, limit=limit)]

    @router.post("/api/videos/batch-delete")
    def batch_delete_videos(payload: BatchDeleteVideosPayload) -> dict[str, Any]:
        """Batch-delete multiple non-active video records (optionally removing their local folders)."""
        seen: set[int] = set()
        unique_ids: list[int] = []
        for raw_id in payload.video_row_ids:
            vid = int(raw_id)
            if vid not in seen:
                seen.add(vid)
                unique_ids.append(vid)

        snap = worker.snapshot()
        active_vid = snap.get("active_video_id")
        deleted_ids: list[int] = []
        files_deleted_ids: list[int] = []
        skipped_active_ids: list[int] = []

        for vid in unique_ids:
            video = repo.get_video(vid)
            if video is None:
                continue
            is_running_here = active_vid == vid or worker.is_uploading(vid)
            if is_running_here or video.status in ACTIVE_CLEANUP_BLOCKED_STATUSES:
                skipped_active_ids.append(vid)
                continue
            should_clean_files = payload.delete_files or (
                payload.clean_failed_skipped_files
                and video.status in {VideoStatus.FAILED, VideoStatus.SKIPPED}
                and not video.keep_forever
            )
            if should_clean_files and _delete_video_work_dir(video):
                files_deleted_ids.append(vid)
            if repo.delete_video(vid):
                deleted_ids.append(vid)

        if unique_ids and not deleted_ids and skipped_active_ids:
            raise HTTPException(
                status_code=409,
                detail="所选任务均正在执行中，请先取消等待停止后再批量删除。",
            )
        return {
            "deleted_ids": deleted_ids,
            "files_deleted_ids": files_deleted_ids,
            "skipped_active_ids": skipped_active_ids,
        }

    def _read_safe_log_tail(log_path_raw: str, max_lines: int = 40, max_bytes: int = 4096) -> str:
        if not (log_path_raw or "").strip():
            return ""
        try:
            p = Path(log_path_raw).resolve()
            data_root = config.data_dir.resolve()
            if p != data_root and data_root not in p.parents:
                return ""
            if not p.is_file():
                return ""
            raw_text = p.read_text(encoding="utf-8", errors="replace")
            tail = "\n".join(raw_text.splitlines()[-max_lines:])
            if len(tail) > max_bytes:
                tail = tail[-max_bytes:]
            return tail.strip()
        except OSError:
            return ""

    @router.get("/api/videos/{video_row_id}")
    def get_video(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        runs_payload: list[dict[str, Any]] = []
        for r in repo.list_task_runs(video_row_id):
            item = r.model_dump()
            item["log_tail"] = _read_safe_log_tail(r.log_path)
            runs_payload.append(item)
        return {
            "video": _serialize_video(video),
            "runs": runs_payload,
        }

    @router.post("/api/videos/{video_row_id}/priority")
    def set_video_priority(video_row_id: int, payload: VideoPriorityPayload) -> dict[str, Any]:
        """Promote a queued video ahead of other waiting tasks or clear its priority boost."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        updated = repo.set_video_priority(video_row_id, pinned=payload.pinned)
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        events.publish(
            "worker.state",
            {"video_id": updated.id, "priority": updated.priority, "action": "priority"},
        )
        return _serialize_video(updated)

    @router.get("/api/videos/{video_row_id}/review")
    def get_video_review(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
        work_dir = _video_work_dir(video)
        samples: list[dict[str, str]] = []
        samples_path = work_dir / "samples.json"
        if samples_path.is_file():
            try:
                samples = json.loads(samples_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                samples = []

        files = {
            name: (work_dir / name).is_file()
            for name in ("cover_marked.jpg", "source.jpg", "output.mp4", "final.ass", "final.srt")
        }
        output_mtime = 0.0
        out_p = work_dir / "output.mp4"
        if out_p.is_file():
            try:
                output_mtime = round(out_p.stat().st_mtime, 3)
            except OSError:
                output_mtime = 0.0
        engine_backend = str(repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()
        det = _build_detector().detect() if (engine_backend == "nonoka" and video.nonoka_video_id) else None
        nonoka_sync = inspect_nonoka_sync_status(
            nonoka_data_dir=det.data_dir if (det and det.data_dir) else None,
            media_id=video.nonoka_video_id or "",
            work_dir=work_dir,
            source_duration_sec=float(video.duration_sec or 0.0),
        )
        return {
            "video": _serialize_video(video),
            "vtuber": _serialize_vtuber(vtuber) if vtuber else None,
            "samples": samples,
            "files": files,
            "output_mtime": output_mtime,
            "nonoka_sync": nonoka_sync,
            "cover_settings": _read_cover_settings(work_dir, vtuber),
        }

    @router.get("/api/videos/{video_row_id}/media/{filename}")
    def get_video_media(video_row_id: int, filename: str) -> FileResponse:
        if filename not in _ALLOWED_MEDIA_FILES:
            raise HTTPException(status_code=403, detail="File access denied")
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        work_dir = _video_work_dir(video)
        target = work_dir / filename
        try:
            resolved_root = config.videos_dir.resolve()
            resolved_target = target.resolve()
            if resolved_root not in resolved_target.parents or target.is_symlink():
                raise HTTPException(status_code=403, detail="禁止访问工作目录以外的路径")
        except HTTPException:
            raise
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Media artifact not found") from exc
        if not resolved_target.is_file():
            raise HTTPException(status_code=404, detail="Media artifact not found")
        return FileResponse(resolved_target, headers={"Cache-Control": "no-cache"})

    @router.patch("/api/videos/{video_row_id}")
    def patch_video(video_row_id: int, payload: VideoReviewUpdate) -> dict[str, Any]:
        existing = repo.get_video(video_row_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Video not found")
        _ensure_video_not_active(existing, "修改审片信息", strict_status=False)
        raw_fields = payload.model_dump(exclude_unset=True)
        nullable_fields = {
            "vtuber_id",
            "collab_vtuber_ids",
            "publish_template_id",
            "bili_tid",
            "bili_tags",
            "bili_season_id",
            "bili_section_id",
            "publish_mode",
            "delay_hours",
        }
        fields: dict[str, Any] = {}
        for key, val in raw_fields.items():
            if val is None and key not in nullable_fields:
                continue
            fields[key] = val

        new_vtuber = None
        if "vtuber_id" in fields and fields["vtuber_id"] is not None:
            new_vtuber = repo.get_vtuber(int(fields["vtuber_id"]))
            if new_vtuber is None:
                raise HTTPException(status_code=404, detail="所选 VTB 档案不存在")
        if "collab_vtuber_ids" in fields and fields["collab_vtuber_ids"] is not None:
            valid_ids = {v.id for v in repo.list_vtubers()}
            deduped: list[int] = []
            for raw_id in fields["collab_vtuber_ids"]:
                cid = int(raw_id)
                if cid in valid_ids and cid not in deduped:
                    deduped.append(cid)
            fields["collab_vtuber_ids"] = deduped
        if "publish_template_id" in fields and fields["publish_template_id"] is not None:
            if repo.get_publish_template(int(fields["publish_template_id"])) is None:
                raise HTTPException(status_code=404, detail="发布模板不存在")

        vtuber_changed = "vtuber_id" in fields and fields["vtuber_id"] != existing.vtuber_id
        updated = repo.update_video(video_row_id, **fields)
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")

        # Refresh cover badge when the associated VTuber profile changes in Review workbench
        # while preserving any user-uploaded / frame-captured `cover_custom.jpg` and badge position.
        if vtuber_changed:
            work_dir = _video_work_dir(updated)
            base_cover = _resolve_cover_base(work_dir)
            if base_cover is not None and base_cover.is_file():
                prev_cover_cfg = _read_cover_settings(work_dir, new_vtuber)
                badge_text = new_vtuber.badge_text if new_vtuber else ""
                accent_hex = new_vtuber.primary_color if new_vtuber else "#FF7EB6"
                position = str(prev_cover_cfg.get("position") or "top-left")
                try:
                    render_cover_badge(
                        base_cover,
                        work_dir / "cover_marked.jpg",
                        badge_text=badge_text,
                        accent_hex=accent_hex,
                        position=position,
                    )
                    _write_cover_settings(
                        work_dir,
                        badge_text=badge_text,
                        accent_hex=accent_hex,
                        position=position,
                    )
                except Exception:  # noqa: BLE001 - non-fatal cover refresh
                    pass
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/cover")
    def update_video_cover(video_row_id: int, payload: VideoCoverUpdatePayload) -> dict[str, Any]:
        """Customize a video's cover via local image upload, video frame capture, badge styling, or reset."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        _ensure_video_not_active(video, "修改封面", strict_status=False)
        vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
        work_dir = _video_work_dir(video)
        work_dir.mkdir(parents=True, exist_ok=True)
        custom_path = work_dir / "cover_custom.jpg"
        prev_cfg = _read_cover_settings(work_dir, vtuber)

        if payload.mode == "upload":
            raw_b64 = (payload.image_base64 or "").strip()
            if not raw_b64:
                raise HTTPException(status_code=400, detail="请提供封面图片数据")
            if "," in raw_b64 and raw_b64[:40].lower().startswith("data:image/"):
                raw_b64 = raw_b64.split(",", 1)[1]
            if len(raw_b64) > _MAX_COVER_B64_LEN:
                raise HTTPException(status_code=400, detail="封面图片过大（请控制在 20 MB 以内）")
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=False)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"封面图片 Base64 解码失败：{exc}") from exc
            if len(raw_bytes) > _MAX_COVER_BYTES:
                raise HTTPException(status_code=400, detail="封面图片过大（请控制在 20 MB 以内）")
            try:
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    im.convert("RGB").save(custom_path, format="JPEG", quality=94)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"无法解析封面图片格式：{exc}") from exc
            base_image = custom_path

        elif payload.mode == "frame":
            render_cfg = repo.get_setting("render", {}) or {}
            ffmpeg_bin = (
                resolve_tool_executable("ffmpeg", config.tools_dir, str(render_cfg.get("ffmpeg_bin") or ""))
                or "ffmpeg"
            )
            source_candidates: list[Path] = []
            output_mp4 = work_dir / "output.mp4"
            source_mp4 = work_dir / "source.mp4"
            extra_sources = [
                p
                for p in work_dir.glob("source.*")
                if p.stem == "source" and p.suffix.lower() in _VIDEO_EXTENSIONS and p != source_mp4
            ]
            if payload.frame_source == "output":
                source_candidates = [output_mp4, source_mp4, *extra_sources]
            else:
                source_candidates = [source_mp4, *extra_sources, output_mp4]
            media_file = next((p for p in source_candidates if p.is_file() and p.stat().st_size > 0), None)
            if media_file is None:
                raise HTTPException(status_code=404, detail="本地未找到可用视频文件，无法截取封面帧")
            ts = max(0.0, float(payload.timestamp_sec or 0.0))
            # If capturing clean frame from source.mp4 on a Nonoka-trimmed video, map preview output time -> source time
            if payload.frame_source == "source" and media_file != output_mp4:
                plan = load_render_plan(work_dir) or {}
                raw_pieces = plan.get("video_edit_pieces") or []
                pieces = [
                    (float(p["t0"]), float(p["t1"]))
                    for p in raw_pieces
                    if isinstance(p, dict) and float(p.get("t1", 0)) > float(p.get("t0", 0))
                ]
                if pieces:
                    ts = out_to_src(pieces, ts)
            if video.duration_sec and video.duration_sec > 1:
                ts = min(ts, max(0.0, float(video.duration_sec) - 0.1))
            tmp_custom = work_dir / f".cover_custom.{uuid.uuid4().hex[:8]}.tmp.jpg"
            tmp_custom.unlink(missing_ok=True)
            try:
                completed = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-nostdin",
                        "-ss",
                        f"{ts:.3f}",
                        "-i",
                        str(media_file),
                        "-frames:v",
                        "1",
                        "-q:v",
                        "2",
                        str(tmp_custom),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                    **hidden_subprocess_kwargs(),
                )
            except Exception as exc:  # noqa: BLE001
                tmp_custom.unlink(missing_ok=True)
                raise HTTPException(status_code=500, detail=f"调用 FFmpeg 截帧失败：{exc}") from exc
            if completed.returncode != 0 or not tmp_custom.is_file() or tmp_custom.stat().st_size <= 0:
                tmp_custom.unlink(missing_ok=True)
                err_tail = (completed.stderr or "").strip().splitlines()[-1:] or ["截帧未生成图像"]
                raise HTTPException(status_code=400, detail=f"截取视频画面失败：{err_tail[0][:200]}")
            tmp_custom.replace(custom_path)
            base_image = custom_path

        elif payload.mode == "reset":
            base_image = _find_original_thumbnail(work_dir)
            if base_image is None:
                raise HTTPException(status_code=404, detail="未找到原始视频封面，无法恢复")

        else:
            base_image = _resolve_cover_base(work_dir)
            if base_image is None:
                raise HTTPException(status_code=404, detail="未找到封面原图，请先上传图片或从视频截取一帧")

        if payload.mode == "reset":
            badge_text = (
                payload.badge_text
                if payload.badge_text is not None
                else (vtuber.badge_text if vtuber else "")
            )
            accent_hex = (
                payload.accent_hex.strip()
                if (payload.accent_hex is not None and payload.accent_hex.strip())
                else (vtuber.primary_color if vtuber else "#FF7EB6")
            )
            position = payload.position or "top-left"
        else:
            badge_text = (
                payload.badge_text
                if payload.badge_text is not None
                else str(prev_cfg.get("badge_text") or "")
            )
            accent_hex = (
                payload.accent_hex.strip()
                if (payload.accent_hex is not None and payload.accent_hex.strip())
                else str(prev_cfg.get("accent_hex") or "#FF7EB6")
            )
            position = payload.position or str(prev_cfg.get("position") or "top-left")

        try:
            render_cover_badge(
                base_image,
                work_dir / "cover_marked.jpg",
                badge_text=badge_text,
                accent_hex=accent_hex,
                position=position,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"生成封面失败：{exc}") from exc

        if payload.mode == "reset":
            custom_path.unlink(missing_ok=True)

        _write_cover_settings(work_dir, badge_text=badge_text, accent_hex=accent_hex, position=position)
        updated = repo.update_video(video.id, work_dir=str(work_dir)) or video
        return {
            "ok": True,
            "cover_settings": {
                "badge_text": badge_text,
                "accent_hex": accent_hex,
                "position": position,
                "has_custom_base": custom_path.is_file(),
            },
            "updated_at": updated.updated_at,
        }

    @router.post("/api/videos/{video_row_id}/detect-collab")
    def detect_video_collab(
        video_row_id: int,
        payload: DetectCollabPayload | None = None,
    ) -> dict[str, Any]:
        """Auto-detect participating VTubers from title, description, aliases, and channel handles."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        all_vtubers = repo.list_vtubers()
        work_dir = _video_work_dir(video)
        info = load_info_json(work_dir / "source.info.json")
        combined_text = "\n".join(
            part
            for part in (
                video.title_orig,
                video.title_zh,
                video.desc_orig,
                video.desc_zh,
                str(info.get("title") or ""),
                str(info.get("description") or ""),
            )
            if part
        )
        detected_ids = detect_collab_vtubers(
            combined_text,
            all_vtubers,
            host_vtuber_id=video.vtuber_id,
        )
        should_apply = True if payload is None else bool(payload.apply)
        updated = (
            repo.update_video(video.id, collab_vtuber_ids=detected_ids)
            if should_apply
            else video
        ) or video
        matched = [
            {"id": v.id, "name": v.name, "primary_color": v.primary_color}
            for v in all_vtubers
            if v.id in detected_ids
        ]
        return {
            "collab_vtuber_ids": detected_ids,
            "matched_vtubers": matched,
            "applied": should_apply,
            "video": updated.model_dump(),
        }

    @router.post("/api/videos/{video_row_id}/retry")
    def retry_video(
        video_row_id: int,
        target_status: VideoStatus | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        _ensure_video_not_active(video, "重试", strict_status=False)
        if target_status is not None and target_status not in _RETRY_TARGET_ALLOWLIST:
            raise HTTPException(status_code=400, detail=f"不支持重试跳转至目标状态：{target_status.value}")
        next_status = target_status
        if next_status is None:
            next_status = compute_smart_retry_status(repo, video, _video_work_dir(video), fresh=fresh)
        patch: dict[str, Any] = {
            "status": next_status,
            "retry_count": 0,
            "next_retry_at": "",
            "error_msg": "",
        }
        if fresh:
            patch["nonoka_task_id"] = ""
            patch["nonoka_task_sig"] = ""
            chunks_dir = _video_work_dir(video) / "ai_chunks"
            if chunks_dir.is_dir():
                shutil.rmtree(chunks_dir, ignore_errors=True)
        updated = repo.update_video(video_row_id, **patch)
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/recolor")
    def recolor_video(
        video_row_id: int,
        mode: str = Query("auto", pattern="^(auto|sync_nonoka|force_recolor)$"),
    ) -> dict[str, Any]:
        """Re-apply colors/Nonoka edits and re-render MP4 without re-running ASR."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        _ensure_video_not_active(video, "重配色压制", strict_status=False)
        work_dir = _video_work_dir(video)
        has_local_subs = work_dir.is_dir() and any(
            (work_dir / fname).is_file()
            for fname in ("nonoka_document.json", "final.ass", "final.srt")
        )
        has_chunk_manifest = (work_dir / "ai_chunks" / "manifest.json").is_file()
        has_nonoka_doc = False
        if not has_local_subs and not has_chunk_manifest and video.nonoka_video_id:
            det = _build_detector().detect()
            if det.data_dir and read_nonoka_disk_document(det.data_dir, video.nonoka_video_id) is not None:
                has_nonoka_doc = True
        if not (has_local_subs or has_chunk_manifest or has_nonoka_doc):
            raise HTTPException(status_code=400, detail="当前视频尚未生成字幕文档，请先执行 AI 听译后再重配色压制。")
        write_recolor_request(work_dir, mode)
        updated = repo.update_video(
            video_row_id,
            status=VideoStatus.COLORING_ASS,
            retry_count=0,
            next_retry_at="",
            error_msg="",
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/cancel")
    def cancel_video(video_row_id: int) -> dict[str, Any]:
        """Cancel a queued or actively running video task safely."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return worker.cancel_video(video_row_id)

    @router.delete("/api/videos/{video_row_id}")
    def delete_video(video_row_id: int, delete_files: bool = False) -> dict[str, Any]:
        """Delete a non-active video record from the queue (optionally deleting its cached files)."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        _ensure_video_not_active(video, "删除")
        files_deleted = _delete_video_work_dir(video) if delete_files else False
        deleted = repo.delete_video(video_row_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Video not found")
        return {"deleted": True, "files_deleted": files_deleted}

    @router.post("/api/render/estimate")
    def estimate_render_size(payload: RenderEstimatePayload) -> dict[str, Any]:
        """Estimate hard-subtitled MP4 output size from encoding parameters (and optional video row)."""
        duration_sec = payload.duration_sec
        source_size_bytes = payload.source_size_bytes
        if payload.video_row_id is not None:
            video = repo.get_video(payload.video_row_id)
            if video is None:
                raise HTTPException(status_code=404, detail="Video not found")
            if video.duration_sec and video.duration_sec > 0:
                duration_sec = float(video.duration_sec)
            work_dir = _video_work_dir(video)
            engine_backend = str(repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()
            if engine_backend == "nonoka" and video.nonoka_video_id:
                det = _build_detector().detect()
                if det.data_dir:
                    sync = inspect_nonoka_sync_status(
                        nonoka_data_dir=det.data_dir,
                        media_id=video.nonoka_video_id,
                        work_dir=work_dir,
                        source_duration_sec=duration_sec,
                    )
                    if sync.get("effective_duration_sec", 0) > 0:
                        duration_sec = float(sync["effective_duration_sec"])
            src = work_dir / "source.mp4"
            if src.is_file():
                try:
                    source_size_bytes = src.stat().st_size
                except OSError:
                    pass
        return estimate_output_size(
            duration_sec=duration_sec,
            source_height=payload.source_height,
            scale_height=payload.scale_height,
            fps=payload.fps,
            crf=payload.crf,
            prefer_nvenc=payload.prefer_nvenc,
            preset=payload.preset,
            audio_bitrate=payload.audio_bitrate,
            max_bitrate_kbps=payload.max_bitrate_kbps,
            complexity=payload.complexity,
            source_size_bytes=source_size_bytes,
        )

    @router.post("/api/videos/{video_row_id}/upload")
    def upload_video(video_row_id: int, payload: ManualUploadPayload) -> dict[str, Any]:
        try:
            return start_bilibili_upload(
                config=config,
                repo=repo,
                worker=worker,
                events=events,
                video_row_id=video_row_id,
                publish_mode=payload.publish_mode,
                delay_hours=payload.delay_hours,
                tid=payload.tid,
                tags=payload.tags,
                season_id=payload.season_id,
                section_id=payload.section_id,
                publish_template_id=payload.publish_template_id,
                title_zh=payload.title_zh,
                desc_zh=payload.desc_zh,
                dry_run=payload.dry_run,
                force_reupload=payload.force_reupload,
                line=payload.line,
                require_rendered_output=False,
                auto_triggered=False,
            )
        except UploadPreconditionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @router.post("/api/videos/{video_row_id}/season")
    def attach_video_to_season(video_row_id: int, payload: VideoSeasonAttachPayload) -> dict[str, Any]:
        """Attach an already-uploaded video (`video.bvid`) to a Bilibili collection/section."""
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        if not (video.bvid or "").strip():
            raise HTTPException(status_code=400, detail="该视频尚未投稿获得 BVID，无法单独加入合集")
        if payload.season_id <= 0:
            raise HTTPException(status_code=400, detail="请选择有效的 B 站合集")
        cookies_path = config.cookies_dir / "biliup_cookies.json"
        try:
            res = add_video_to_bilibili_season(
                bvid=video.bvid,
                season_id=payload.season_id,
                section_id=payload.section_id,
                title=payload.title or video.title_zh or video.title_orig or video.bvid,
                cookies_path=cookies_path,
                proxy=resolve_effective_proxy(repo),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        repo.update_video(
            video.id,
            bili_season_id=payload.season_id,
            bili_section_id=payload.section_id if (payload.section_id and payload.section_id > 0) else None,
            error_msg="",
        )
        return res

    # ------------------------------------------------------------------
    # Optional AI Timeline / Jump-Directory & Progress-Bar Chapters
    # ------------------------------------------------------------------
    def _resolve_video_timeline_cfg(video: Any) -> Any:
        vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
        tpl = (
            (repo.get_publish_template(video.publish_template_id) if video.publish_template_id else None)
            or (repo.get_publish_template(vtuber.publish_template_id) if vtuber and vtuber.publish_template_id else None)
            or repo.get_default_publish_template()
        )
        return resolve_effective_timeline_config(
            repo.get_setting("timeline", {}),
            tpl.timeline_override if tpl else None,
        )

    @router.get("/api/videos/{video_row_id}/timeline")
    def get_video_timeline(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        work_dir = _video_work_dir(video)
        has_subtitles = (work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file()
        cfg = _resolve_video_timeline_cfg(video)
        doc = load_timeline_summary(work_dir)
        return serialize_timeline_response(
            doc,
            work_dir=work_dir,
            cfg=cfg,
            has_subtitles=has_subtitles,
            video_fields=video.model_dump(),
        )

    @router.post("/api/videos/{video_row_id}/timeline/generate")
    def generate_video_timeline(
        video_row_id: int,
        payload: TimelineGeneratePayload | None = None,
    ) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        work_dir = _video_work_dir(video)
        has_subtitles = (work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file()
        if not has_subtitles:
            raise HTTPException(
                status_code=400,
                detail="当前视频尚未生成可用字幕（缺少 nonoka_document.json 或 final.srt），请先完成 AI 听译。",
            )
        cfg = _resolve_video_timeline_cfg(video)
        vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
        vtb_names: list[str] = []
        if vtuber and vtuber.name:
            vtb_names.append(vtuber.name)
        if video.collab_vtuber_ids:
            for cid in video.collab_vtuber_ids:
                cv = repo.get_vtuber(cid)
                if cv and cv.name and cv.name not in vtb_names:
                    vtb_names.append(cv.name)

        info = load_info_json(work_dir / "source.info.json")
        orig_desc = video.desc_orig or str(info.get("description") or "")
        title = video.title_zh or video.title_orig or str(info.get("title") or video.video_id)
        plan = load_render_plan(work_dir) or {}
        eff_dur = float(plan.get("effective_duration_sec") or video.duration_sec or 0.0)
        proxy = resolve_effective_proxy(repo)
        engine_backend = str(repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()

        req_mode = payload.mode if payload else None
        req_prompt = payload.custom_prompt if payload else ""
        req_enable_ch = payload.enable_chapters if payload else None

        # Only lease Nonoka sidecar when allowed & ready; seamlessly fall back to custom OpenAI-compatible LLM
        use_nonoka_lease = (
            cfg.llm_provider_mode != "custom_openai"
            and engine_backend == "nonoka"
            and _build_detector().detect().can_run_ai
        )

        has_custom_llm = bool(cfg.custom_llm_base_url.strip() and cfg.custom_llm_model.strip())
        try:
            if use_nonoka_lease:
                try:
                    with session_mgr.lease(_build_detector(), startup_timeout_sec=25.0) as (adapter_inst, _caps):
                        doc = generate_timeline_summary(
                            work_dir=work_dir,
                            cfg=cfg,
                            title=title,
                            orig_desc=orig_desc,
                            vtuber_names=vtb_names,
                            fallback_duration_sec=eff_dur,
                            mode_override=req_mode,
                            custom_prompt=req_prompt,
                            enable_chapters_override=req_enable_ch,
                            adapter=adapter_inst,
                            proxy=proxy,
                        )
                except NonokaSidecarError:
                    if cfg.llm_provider_mode == "nonoka_first" and has_custom_llm:
                        doc = generate_timeline_summary(
                            work_dir=work_dir,
                            cfg=cfg,
                            title=title,
                            orig_desc=orig_desc,
                            vtuber_names=vtb_names,
                            fallback_duration_sec=eff_dur,
                            mode_override=req_mode,
                            custom_prompt=req_prompt,
                            enable_chapters_override=req_enable_ch,
                            adapter=None,
                            proxy=proxy,
                        )
                    else:
                        raise
            else:
                doc = generate_timeline_summary(
                    work_dir=work_dir,
                    cfg=cfg,
                    title=title,
                    orig_desc=orig_desc,
                    vtuber_names=vtb_names,
                    fallback_duration_sec=eff_dur,
                    mode_override=req_mode,
                    custom_prompt=req_prompt,
                    enable_chapters_override=req_enable_ch,
                    adapter=None,
                    proxy=proxy,
                )
        except (ValueError, RuntimeError, NonokaSidecarError) as exc:
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc

        events.publish(
            "timeline.generated",
            {
                "video_id": video.id,
                "item_count": len(doc.items),
                "chapter_count": len(doc.chapters),
                "provider": doc.provider_used,
            },
        )
        return serialize_timeline_response(
            doc,
            work_dir=work_dir,
            cfg=cfg,
            has_subtitles=has_subtitles,
            video_fields=video.model_dump(),
        )

    @router.put("/api/videos/{video_row_id}/timeline")
    def update_video_timeline(video_row_id: int, payload: TimelineUpdatePayload) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        work_dir = _video_work_dir(video)
        doc = load_timeline_summary(work_dir)
        if doc is None:
            raise HTTPException(status_code=404, detail="当前视频尚未生成时间轴，请先点击「生成 AI 时间轴」")
        cfg = _resolve_video_timeline_cfg(video)
        has_subtitles = (work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file()

        if payload.items is not None:
            sorted_items = sorted(payload.items, key=lambda x: x.start_sec)
            for idx, it in enumerate(sorted_items):
                it.id = f"it_{idx + 1}"
            doc.items = sorted_items

        if payload.publish_options is not None:
            opts = payload.publish_options
            if not opts.enable_chapters:
                opts.auto_submit_chapters = False
            doc.publish_options = opts

        if payload.chapters is not None:
            if payload.renormalize_chapters:
                doc.chapters = normalize_chapters(
                    payload.chapters,
                    fallback_items=doc.items,
                    duration_sec=doc.effective_duration_sec or float(video.duration_sec or 0),
                    max_count=cfg.chapters_max_count,
                    min_gap_sec=5,
                    max_title_len=20,
                    resolved_mode=doc.resolved_mode,
                    merge_qa=cfg.chapters_merge_qa,
                )
            else:
                sorted_ch = sorted(payload.chapters, key=lambda c: c.from_sec)
                dur_int = int(doc.effective_duration_sec or video.duration_sec or 0)
                for idx, ch in enumerate(sorted_ch):
                    ch.id = f"ch_{idx + 1}"
                    if idx + 1 < len(sorted_ch):
                        ch.to_sec = max(ch.from_sec + 1, sorted_ch[idx + 1].from_sec)
                    elif dur_int > 0:
                        ch.to_sec = max(ch.from_sec + 1, dur_int)
                doc.chapters = sorted_ch
        elif payload.renormalize_chapters and doc.publish_options.enable_chapters:
            doc.chapters = normalize_chapters(
                [],
                fallback_items=doc.items,
                duration_sec=doc.effective_duration_sec or float(video.duration_sec or 0),
                max_count=cfg.chapters_max_count,
                min_gap_sec=cfg.chapters_min_gap_sec,
                max_title_len=cfg.chapters_max_title_len,
                resolved_mode=doc.resolved_mode,
                merge_qa=cfg.chapters_merge_qa,
            )

        save_timeline_summary(work_dir, doc)
        return serialize_timeline_response(
            doc,
            work_dir=work_dir,
            cfg=cfg,
            has_subtitles=has_subtitles,
            video_fields=video.model_dump(),
        )

    @router.post("/api/videos/{video_row_id}/timeline/publish-comment")
    def publish_video_timeline_comment(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        if not (video.bvid or "").strip():
            raise HTTPException(status_code=400, detail="该视频尚未投稿获得 BVID，请先投稿成功后再发布空降评论")
        cookies_path = config.cookies_dir / "biliup_cookies.json"
        if not cookies_path.is_file():
            raise HTTPException(status_code=400, detail="尚未登录 B 站账号，请先前往「B 站投稿」扫码登录")
        work_dir = _video_work_dir(video)
        res = dispatch_pending_timeline_for_video(
            repo=repo,
            video=video,
            work_dir=work_dir,
            cookies_path=cookies_path,
            proxy=resolve_effective_proxy(repo),
            events=events,
            force_comment=True,
            force_chapters=False,
        )
        c_res = res.get("comment") or {}
        if not c_res.get("ok"):
            if c_res.get("not_ready"):
                # Keep status pending so background scheduler automatically finishes once video goes public
                raise HTTPException(
                    status_code=409,
                    detail=f"{c_res.get('message') or '稿件暂未公开'}（已自动保留待发队列，稿件公开后后台会自动补发）",
                )
            raise HTTPException(status_code=400, detail=str(c_res.get("message") or "发布空降评论失败"))
        updated_video = repo.get_video(video.id) or video
        cfg = _resolve_video_timeline_cfg(updated_video)
        return {
            "ok": True,
            "result": c_res,
            "timeline": serialize_timeline_response(
                load_timeline_summary(work_dir),
                work_dir=work_dir,
                cfg=cfg,
                has_subtitles=(work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file(),
                video_fields=updated_video.model_dump(),
            ),
        }

    @router.post("/api/videos/{video_row_id}/timeline/publish-chapters")
    def publish_video_timeline_chapters(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        if not (video.bvid or "").strip():
            raise HTTPException(status_code=400, detail="该视频尚未投稿获得 BVID，请先投稿成功后再提交分段看点")
        cookies_path = config.cookies_dir / "biliup_cookies.json"
        if not cookies_path.is_file():
            raise HTTPException(status_code=400, detail="尚未登录 B 站账号，请先前往「B 站投稿」扫码登录")
        work_dir = _video_work_dir(video)
        res = dispatch_pending_timeline_for_video(
            repo=repo,
            video=video,
            work_dir=work_dir,
            cookies_path=cookies_path,
            proxy=resolve_effective_proxy(repo),
            events=events,
            force_comment=False,
            force_chapters=True,
        )
        ch_res = res.get("chapters") or {}
        if not ch_res.get("ok"):
            if ch_res.get("not_ready"):
                raise HTTPException(
                    status_code=409,
                    detail=f"{ch_res.get('message') or '稿件暂未过审转码'}（已保留待提交状态，过审后后台将自动提交）",
                )
            raise HTTPException(status_code=400, detail=str(ch_res.get("message") or "提交分段看点失败"))
        updated_video = repo.get_video(video.id) or video
        cfg = _resolve_video_timeline_cfg(updated_video)
        return {
            "ok": True,
            "result": ch_res,
            "timeline": serialize_timeline_response(
                load_timeline_summary(work_dir),
                work_dir=work_dir,
                cfg=cfg,
                has_subtitles=(work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file(),
                video_fields=updated_video.model_dump(),
            ),
        }

    @router.post("/api/settings/timeline/test-llm")
    def test_timeline_custom_llm(payload: TimelineTestLlmPayload) -> dict[str, Any]:
        """Connectivity check for the optional OpenAI-compatible timeline LLM endpoint."""
        saved = repo.get_setting("timeline", {}) or {}
        base_url = (payload.base_url or str(saved.get("custom_llm_base_url") or "")).strip()
        api_key = (payload.api_key or str(saved.get("custom_llm_api_key") or "")).strip()
        model = (payload.model or str(saved.get("custom_llm_model") or "")).strip()
        t0 = time.monotonic()
        try:
            res = call_openai_compatible_llm(
                base_url=base_url,
                api_key=api_key,
                model=model,
                messages=[{"role": "user", "content": "请仅回复 OK"}],
                max_tokens=16,
                temperature=0.0,
                timeout_sec=float(payload.timeout_sec),
                proxy=resolve_effective_proxy(repo),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": True,
            "model": res.get("model") or model,
            "latency_ms": latency_ms,
            "reply": str(res.get("content") or "")[:60],
        }

    @router.post("/api/queue/pause")
    def pause_queue() -> dict[str, Any]:
        worker.pause()
        return worker.snapshot()

    @router.post("/api/queue/resume")
    def resume_queue() -> dict[str, Any]:
        worker.resume()
        return worker.snapshot()

    @router.post("/api/monitor/poll")
    def trigger_poll() -> dict[str, Any]:
        return {"discovered": scheduler.trigger_poll_now()}

    @router.post("/api/videos/enqueue-batch", status_code=201)
    def enqueue_video_batch(payload: EnqueueBatchUrlsPayload) -> dict[str, Any]:
        """Batch-enqueue multiple video URLs (also expanding YouTube playlist URLs cleanly)."""
        raw_lines: list[str] = []
        for entry in payload.urls:
            for part in str(entry or "").splitlines():
                cleaned = part.strip()
                if cleaned:
                    raw_lines.append(cleaned)
        if not raw_lines:
            raise HTTPException(status_code=400, detail="请粘贴至少一条视频链接")

        dl_cfg = repo.get_setting("download", {}) or {}
        proxy = resolve_effective_proxy(repo)
        cookies_file = resolve_youtube_cookies_file(config.cookies_dir, dl_cfg)
        yt_dlp_bin = resolve_tool_executable("yt-dlp", config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or ""))
        node_bin = resolve_tool_executable("node", config.tools_dir, str(dl_cfg.get("node_bin") or ""))

        expanded_urls: list[str] = []
        seen_urls: set[str] = set()
        expanded_from_playlists = 0
        failed: list[dict[str, str]] = []

        for item in raw_lines:
            low = item.lower()
            is_playlist = ("youtube.com/" in low or "youtu.be/" in low) and "/playlist?" in low and not parse_youtube_video_id(item)
            if is_playlist:
                if not yt_dlp_bin:
                    failed.append({"url": item, "error": "未检测到 yt-dlp，无法展开播放列表"})
                    continue
                pl_urls, pl_err = expand_playlist_video_urls(
                    item,
                    yt_dlp_bin=yt_dlp_bin,
                    proxy=proxy,
                    cookies_file=cookies_file,
                    limit=30,
                )
                if not pl_urls:
                    failed.append({"url": item, "error": pl_err or "未能从播放列表解析出视频链接"})
                    continue
                expanded_from_playlists += len(pl_urls)
                for u in pl_urls:
                    if u not in seen_urls:
                        seen_urls.add(u)
                        expanded_urls.append(u)
            else:
                if item not in seen_urls:
                    seen_urls.add(item)
                    expanded_urls.append(item)

        added: list[dict[str, Any]] = []
        requeued: list[dict[str, Any]] = []
        waiting_live: list[dict[str, Any]] = []

        max_batch = 50
        truncated_count = max(0, len(expanded_urls) - max_batch)
        batch_urls = expanded_urls[:max_batch]
        if truncated_count > 0:
            failed.append(
                {
                    "url": f"（其余 {truncated_count} 条链接）",
                    "error": f"单次批量导入最多处理 {max_batch} 条链接，超出的 {truncated_count} 条未提交，请分批粘贴。",
                }
            )

        # Parallel pre-probe yt-dlp metadata so batches of 10-50 URLs don't stall serially
        prefetched_probes: dict[str, tuple[dict[str, Any], str]] = {}
        if yt_dlp_bin and len(batch_urls) > 1:
            probe_targets: list[tuple[str, str]] = []
            for u in batch_urls:
                if not u.startswith(("http://", "https://")):
                    continue
                low_u = u.lower()
                yv = parse_youtube_video_id(u)
                if ("youtube.com/" in low_u or "youtu.be/" in low_u) and not yv:
                    continue
                canonical = f"https://www.youtube.com/watch?v={yv}" if yv else u
                probe_targets.append((u, canonical))

            def _do_probe(pair: tuple[str, str]) -> tuple[str, dict[str, Any], str]:
                orig_u, canon_u = pair
                try:
                    m, err = probe_single_video_url(
                        canon_u,
                        yt_dlp_bin=yt_dlp_bin,
                        proxy=proxy,
                        cookies_file=cookies_file,
                        node_bin=node_bin,
                    )
                    return orig_u, m, err
                except Exception as exc:  # noqa: BLE001
                    return orig_u, {}, str(exc)

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(probe_targets)))) as pool:
                for orig_u, m, err in pool.map(_do_probe, probe_targets):
                    prefetched_probes[orig_u] = (m, err)

        for single_url in batch_urls:
            try:
                res = _enqueue_single_video_url(
                    EnqueueVideoUrlPayload(
                        url=single_url,
                        vtuber_id=payload.vtuber_id,
                        force_requeue=payload.force_requeue,
                        allow_live_wait=payload.allow_live_wait,
                        collab_vtuber_ids=payload.collab_vtuber_ids,
                    ),
                    prefetched_probe=prefetched_probes.get(single_url),
                )
                if res.get("waiting_live"):
                    waiting_live.append(res["video"])
                elif res.get("requeued"):
                    requeued.append(res["video"])
                else:
                    added.append(res["video"])
            except HTTPException as exc:
                failed.append({"url": single_url, "error": str(exc.detail)})
            except Exception as exc:  # noqa: BLE001
                failed.append({"url": single_url, "error": str(exc)})

        return {
            "added": added,
            "requeued": requeued,
            "waiting_live": waiting_live,
            "failed": failed,
            "expanded_from_playlists": expanded_from_playlists,
            "truncated_count": truncated_count,
            "total_submitted": len(batch_urls),
        }

    def _enqueue_single_video_url(
        payload: EnqueueVideoUrlPayload,
        *,
        prefetched_probe: tuple[dict[str, Any], str] | None = None,
    ) -> dict[str, Any]:
        """Validate, probe, deduplicate, and enqueue a single video URL into the full automated pipeline."""
        raw_url = payload.url.strip()
        if not raw_url or not raw_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="请输入以 http:// 或 https:// 开头的有效视频链接")

        # Reject obvious channel/playlist-only URLs so users aren't confused
        yt_vid = parse_youtube_video_id(raw_url)
        lower_url = raw_url.lower()
        if ("youtube.com/" in lower_url or "youtu.be/" in lower_url) and not yt_vid:
            if any(seg in lower_url for seg in ("/@", "/channel/", "/c/", "/user/")):
                raise HTTPException(
                    status_code=400,
                    detail="检测到这是 YouTube 频道主页链接；请粘贴单个视频链接，或前往「VTB 档案」添加频道自动追更。",
                )
            if "/playlist?" in lower_url:
                raise HTTPException(status_code=400, detail="暂不支持直接导入整个播放列表，请粘贴单个视频链接。")

        vtuber = repo.get_vtuber(payload.vtuber_id) if payload.vtuber_id is not None else None
        if payload.vtuber_id is not None and vtuber is None:
            raise HTTPException(status_code=404, detail="所选 VTB 档案不存在")

        dl_cfg = repo.get_setting("download", {}) or {}
        proxy = resolve_effective_proxy(repo)
        cookies_file = resolve_youtube_cookies_file(config.cookies_dir, dl_cfg)
        yt_dlp_bin = resolve_tool_executable("yt-dlp", config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or ""))
        node_bin = resolve_tool_executable("node", config.tools_dir, str(dl_cfg.get("node_bin") or ""))

        meta: dict[str, Any] = {}
        probe_err = ""
        canonical_url = f"https://www.youtube.com/watch?v={yt_vid}" if yt_vid else raw_url

        if prefetched_probe is not None:
            meta, probe_err = prefetched_probe
        elif yt_dlp_bin:
            try:
                meta, probe_err = probe_single_video_url(
                    canonical_url,
                    yt_dlp_bin=yt_dlp_bin,
                    proxy=proxy,
                    cookies_file=cookies_file,
                    node_bin=node_bin,
                )
            except Exception as exc:  # noqa: BLE001
                probe_err = str(exc)
        elif yt_vid:
            meta = probe_youtube_watch_html(yt_vid, proxy=proxy)
        else:
            raise HTTPException(
                status_code=400,
                detail="未检测到 yt-dlp，无法解析非 YouTube 链接；请先前往「环境配置」一键下载 yt-dlp。",
            )

        # Reject private / unavailable videos; handle live/upcoming streams with optional 1-click waiting queue
        live_status = str(meta.get("live_status") or "")
        availability = str(meta.get("availability") or "")
        if availability in {"subscriber_only", "private", "premium_only"}:
            raise HTTPException(
                status_code=400,
                detail=f"该视频权限受限（{availability}），无法自动下载处理。",
            )

        is_live_stream = live_status in {"is_live", "is_upcoming", "post_live"} or (
            not meta and bool(probe_err) and is_live_or_upcoming_error(probe_err)
        )
        target_status = VideoStatus.QUEUED_DOWNLOAD
        cooldown_until = ""
        wait_msg = ""

        if is_live_stream:
            if not payload.allow_live_wait:
                raise HTTPException(
                    status_code=400,
                    detail="该视频当前尚未开播、正在直播或刚结束转码，请等待直播结束并生成回放后再加入队列。",
                )
            if not live_status:
                live_status = infer_live_status_from_error(probe_err)
            mon = scheduler.get_monitor_config()
            recheck_min = min(15, max(5, int(mon.get("poll_interval_minutes", 15))))
            target_status = VideoStatus.WAITING_COOLDOWN
            cooldown_until = compute_live_recheck_until(recheck_min)
            wait_msg = friendly_live_wait_message(live_status)
        elif not meta and probe_err:
            low_err = probe_err.lower()
            if any(k in low_err for k in ("private video", "members-only", "video unavailable")):
                raise HTTPException(status_code=400, detail=f"无法获取该视频：{probe_err.splitlines()[-1][:200]}")

        if yt_vid:
            platform = "youtube"
            video_id = yt_vid
        elif meta.get("id"):
            platform = str(meta.get("extractor_key") or meta.get("extractor") or "web").strip().lower() or "web"
            video_id = str(meta["id"]).strip()
            canonical_url = str(meta.get("webpage_url") or raw_url)
        else:
            detail = probe_err.splitlines()[-1][:200] if probe_err else "未能识别该视频链接，请确认链接有效且网络/代理可用。"
            raise HTTPException(status_code=400, detail=f"视频链接解析失败：{detail}")

        all_vtubers = repo.list_vtubers()
        # Auto-match VTuber profile by YouTube channel_id when user did not explicitly select one
        if vtuber is None and meta.get("channel_id"):
            meta_cid = str(meta["channel_id"]).strip()
            for candidate_vtb in all_vtubers:
                if candidate_vtb.channel_id == meta_cid:
                    vtuber = candidate_vtb
                    break

        # Normalize published_at cleanly
        published_at = ""
        if meta.get("timestamp"):
            try:
                published_at = (
                    datetime.fromtimestamp(float(meta["timestamp"]), tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            except (ValueError, TypeError, OSError):
                published_at = ""
        elif meta.get("upload_date") and len(str(meta["upload_date"])) == 8:
            ud = str(meta["upload_date"])
            published_at = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}"

        title_orig = payload.title.strip() or str(meta.get("title") or "").strip() or video_id
        desc_orig = str(meta.get("description") or "")
        duration_sec = int(round(float(meta.get("duration") or 0)))

        # Resolve participating collab VTubers (explicit selection or auto-detect from title + description)
        resolved_collab_ids: list[int] | None = None
        if payload.collab_vtuber_ids is not None:
            valid_vtb_ids = {v.id for v in all_vtubers}
            deduped_collab: list[int] = []
            for raw_cid in payload.collab_vtuber_ids:
                cid = int(raw_cid)
                if cid in valid_vtb_ids and cid not in deduped_collab:
                    deduped_collab.append(cid)
            resolved_collab_ids = deduped_collab
        else:
            detected_collab = detect_collab_vtubers(
                f"{title_orig}\n{desc_orig}",
                all_vtubers,
                host_vtuber_id=vtuber.id if vtuber else None,
            )
            if len(detected_collab) >= 2 or (vtuber is None and len(detected_collab) >= 1):
                resolved_collab_ids = detected_collab

        # Deduplication & safe re-queue handling
        existing = repo.get_video_by_external_id(platform, video_id)
        if existing is not None:
            can_requeue = existing.status in {VideoStatus.FAILED, VideoStatus.SKIPPED, VideoStatus.CLEANED}
            if not can_requeue and not payload.force_requeue:
                raise HTTPException(
                    status_code=409,
                    detail=f"该视频已在队列中（当前状态：{existing.status.value}），无需重复添加。",
                )
            if payload.force_requeue:
                _ensure_video_not_active(existing, "重新入队")
            update_kwargs: dict[str, Any] = {
                "vtuber_id": vtuber.id if vtuber else existing.vtuber_id,
                "title_orig": title_orig or existing.title_orig,
                "desc_orig": desc_orig or existing.desc_orig,
                "published_at": published_at or existing.published_at,
                "duration_sec": duration_sec or existing.duration_sec,
                "live_status": live_status or existing.live_status,
                "status": target_status,
                "cooldown_until": cooldown_until,
                "retry_count": 0,
                "next_retry_at": "",
                "error_msg": wait_msg,
            }
            if payload.force_requeue:
                update_kwargs["nonoka_task_id"] = ""
                update_kwargs["nonoka_task_sig"] = ""
            if resolved_collab_ids is not None:
                update_kwargs["collab_vtuber_ids"] = resolved_collab_ids
            updated = repo.update_video(existing.id, **update_kwargs) or existing
            events.publish(
                "monitor.polled",
                {"source": "manual_url_requeue", "video_id": updated.video_id, "row_id": updated.id},
            )
            return {
                "video": updated.model_dump(),
                "requeued": True,
                "matched_vtuber": vtuber.name if vtuber else "",
                "waiting_live": target_status == VideoStatus.WAITING_COOLDOWN,
                "collab_vtuber_ids": updated.collab_vtuber_ids,
            }

        rec, _ = repo.upsert_discovered_video(
            platform=platform,
            video_id=video_id,
            source_url=canonical_url,
            vtuber_id=vtuber.id if vtuber else None,
            title_orig=title_orig,
            desc_orig=desc_orig,
            published_at=published_at,
            duration_sec=duration_sec,
            live_status=live_status,
            status=target_status,
            cooldown_until=cooldown_until,
            keep_forever=vtuber.keep_forever if vtuber else False,
        )
        patch_extra: dict[str, Any] = {}
        if wait_msg:
            patch_extra["error_msg"] = wait_msg
        if resolved_collab_ids is not None:
            patch_extra["collab_vtuber_ids"] = resolved_collab_ids
        if patch_extra:
            rec = repo.update_video(rec.id, **patch_extra) or rec
        events.publish(
            "monitor.polled",
            {"source": "manual_url", "video_id": rec.video_id, "row_id": rec.id},
        )
        return {
            "video": rec.model_dump(),
            "requeued": False,
            "matched_vtuber": vtuber.name if vtuber else "",
            "waiting_live": target_status == VideoStatus.WAITING_COOLDOWN,
            "collab_vtuber_ids": rec.collab_vtuber_ids,
        }

    @router.post("/api/videos/enqueue-url", status_code=201)
    def enqueue_video_url(payload: EnqueueVideoUrlPayload) -> dict[str, Any]:
        return _enqueue_single_video_url(payload)

    # ------------------------------------------------------------------
    # Developer Mode: Local Video Workflow Test Import
    # ------------------------------------------------------------------
    @router.post("/api/dev/pick-local-file")
    def dev_pick_local_file(payload: DevPickFilePayload) -> dict[str, str]:
        if not bool(repo.get_setting("developer_mode", False)):
            raise HTTPException(status_code=403, detail="请先在「关于」页连续点击图标 10 次开启开发者模式")
        kind = "image" if payload.kind == "image" else "video"
        selected = pick_local_file(kind=kind)
        return {"path": selected}

    @router.post("/api/dev/import-local-video", status_code=201)
    def dev_import_local_video(payload: DevImportLocalVideoPayload) -> dict[str, Any]:
        """Import a local video file directly into QUEUED_AI to test the full end-to-end workflow."""
        if not bool(repo.get_setting("developer_mode", False)):
            raise HTTPException(status_code=403, detail="请先在「关于」页连续点击图标 10 次开启开发者模式")

        src_path = Path(payload.video_path.strip().strip('"')).expanduser()
        if not src_path.is_file():
            raise HTTPException(status_code=404, detail=f"本地视频文件不存在：{src_path}")
        ext = src_path.suffix.lower()
        if ext not in _VIDEO_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的视频格式 {ext}（支持：{', '.join(sorted(_VIDEO_EXTENSIONS))}）",
            )

        vtuber = repo.get_vtuber(payload.vtuber_id) if payload.vtuber_id is not None else None
        if payload.vtuber_id is not None and vtuber is None:
            raise HTTPException(status_code=404, detail="所选 VTB 档案不存在")

        ext_id = f"dev_{uuid.uuid4().hex[:10]}"
        work_dir = config.videos_dir / f"local_{ext_id}"
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            dest_video = work_dir / f"source{ext}"
            shutil.copy2(src_path, dest_video)

            ffmpeg_bin = resolve_tool_executable(
                "ffmpeg", config.tools_dir, str((repo.get_setting("render", {}) or {}).get("ffmpeg_bin") or "")
            )
            ffprobe_cand = Path(ffmpeg_bin).with_name("ffprobe.exe") if ffmpeg_bin else None
            ffprobe_exec = str(ffprobe_cand) if (ffprobe_cand and ffprobe_cand.is_file()) else "ffprobe"
            duration_sec, _, _ = probe_media_info(dest_video, ffprobe_bin=ffprobe_exec)

            # Cover image: use supplied thumbnail or auto-extract a frame via ffmpeg
            thumb_dest = work_dir / "source.jpg"
            thumb_input = payload.thumbnail_path.strip().strip('"')
            if thumb_input:
                tpath = Path(thumb_input).expanduser()
                if tpath.is_file():
                    try:
                        with Image.open(tpath) as im:
                            im.convert("RGB").save(thumb_dest, format="JPEG", quality=92)
                    except Exception:  # noqa: BLE001
                        pass
            if not thumb_dest.is_file() and ffmpeg_bin:
                seek = "1" if duration_sec >= 2.0 else "0"
                try:
                    subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-nostdin",
                            "-ss",
                            seek,
                            "-i",
                            str(dest_video),
                            "-vframes",
                            "1",
                            "-q:v",
                            "2",
                            str(thumb_dest),
                        ],
                        capture_output=True,
                        timeout=20,
                        check=False,
                        **hidden_subprocess_kwargs(),
                    )
                except Exception:  # noqa: BLE001
                    pass

            title = payload.title.strip() or src_path.stem
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            source_url = payload.source_url.strip() or f"local://{src_path.name}"
            info_payload = {
                "id": ext_id,
                "title": title,
                "uploader": vtuber.name if vtuber else "本地测试视频",
                "channel": vtuber.name if vtuber else "本地测试视频",
                "upload_date": now_iso[:10].replace("-", ""),
                "duration": round(duration_sec, 2),
                "description": f"由开发者模式从本地导入测试：{src_path.name}",
                "webpage_url": source_url,
            }
            (work_dir / "source.info.json").write_text(
                json.dumps(info_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            rec, _ = repo.upsert_discovered_video(
                platform="local",
                video_id=ext_id,
                source_url=source_url,
                vtuber_id=vtuber.id if vtuber else None,
                title_orig=title,
                desc_orig=info_payload["description"],
                published_at=now_iso,
                duration_sec=int(round(duration_sec)),
                live_status="not_live",
                status=VideoStatus.QUEUED_AI,
                keep_forever=vtuber.keep_forever if vtuber else False,
            )
            updated = repo.update_video(rec.id, work_dir=str(work_dir)) or rec
        except Exception:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise
        events.publish(
            "monitor.polled",
            {"source": "developer_import", "video_id": updated.video_id, "row_id": updated.id},
        )
        return updated.model_dump()

    # ------------------------------------------------------------------
    # Storage & Flexible Cleanup APIs
    # ------------------------------------------------------------------
    @router.get("/api/storage")
    def storage_summary() -> dict[str, Any]:
        return DiskCleaner(repo, config.videos_dir).summarize().model_dump()

    @router.post("/api/storage/cleanup")
    def trigger_storage_cleanup(payload: ManualCleanupPayload) -> dict[str, Any]:
        cleaner = DiskCleaner(repo, config.videos_dir)
        if payload.video_row_ids is not None:
            snap = worker.snapshot()
            active_vid = snap.get("active_video_id")
            for vid in payload.video_row_ids:
                rec = repo.get_video(vid)
                if rec is None:
                    continue
                if rec.status in CLEANUP_PROTECTED_STATUSES or active_vid == vid or worker.is_uploading(vid):
                    raise HTTPException(
                        status_code=409,
                        detail=f"视频「{rec.title_zh or rec.title_orig or rec.video_id}」正在排队、处理或投稿上传中，请等待完成或先取消任务后再清理缓存。",
                    )
            report = cleaner.clean_video_ids(
                payload.video_row_ids,
                force=payload.force,
                delete_media=payload.delete_media,
                delete_archives=payload.delete_archives,
            )
        else:
            report = cleaner.run_policy()
        if report.freed_bytes > 0:
            events.publish("storage.cleaned", report.model_dump())
        return report.model_dump()

    # ------------------------------------------------------------------
    # Settings & Notification Test
    # ------------------------------------------------------------------
    @router.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return repo.get_all_settings()

    @router.put("/api/settings")
    def update_settings(payload: SettingsPayload) -> dict[str, Any]:
        # Validate all known structured keys before persisting any change (atomic validation).
        staged: list[tuple[str, Any]] = []
        reschedule_poll: int | None = None
        structured_dict_keys = {
            "cleanup_policy",
            "monitor",
            "download",
            "render",
            "ai",
            "upload",
            "timeouts",
            "retry",
            "auto_update",
            "notify",
            "nonoka",
            "finesub",
            "subtitle_style",
            "onboarding",
            "timeline",
        }
        for key, value in payload.values.items():
            if key in structured_dict_keys and not isinstance(value, dict):
                raise HTTPException(status_code=400, detail=f"{key} 必须是 JSON 对象")
            if key == "cleanup_policy":
                try:
                    validated = CleanupPolicy(**value)
                except (ValidationError, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"清理策略参数无效：{exc}") from exc
                staged.append((key, validated.model_dump()))
            elif key == "monitor":
                try:
                    raw_poll = value.get("poll_interval_minutes")
                    poll_min = 15 if raw_poll in (None, "") else int(raw_poll)
                    poll_min = max(1, min(1440, poll_min))
                    raw_cd = value.get("post_stream_cooldown_minutes", 20)
                    cooldown_min = 20 if raw_cd in (None, "") else int(raw_cd)
                    cooldown_min = max(0, min(240, cooldown_min))
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"追更监控参数无效：{exc}") from exc
                staged.append(
                    (
                        "monitor",
                        {
                            "poll_interval_minutes": poll_min,
                            "post_stream_cooldown_minutes": cooldown_min,
                        },
                    )
                )
                reschedule_poll = poll_min
            elif key == "download":
                dl = dict(value)
                try:
                    raw_h = dl.get("max_height", 1080)
                    max_h = 1080 if raw_h in (None, "") else int(raw_h)
                    dl["max_height"] = 0 if max_h <= 0 else max(144, min(4320, max_h))

                    raw_fps = dl.get("max_fps", 0)
                    max_fps = 0 if raw_fps in (None, "") else int(raw_fps)
                    dl["max_fps"] = 0 if max_fps <= 0 else max(15, min(120, max_fps))

                    codec_pref = str(dl.get("codec_preference") or "auto").strip().lower()
                    if codec_pref not in {"auto", "compact", "h264", "vp9", "av1"}:
                        raise ValueError(f"不支持的编码偏好：{codec_pref}")
                    dl["codec_preference"] = codec_pref

                    audio_q = str(dl.get("audio_quality") or "best").strip().lower()
                    if audio_q not in {"best", "128k"}:
                        raise ValueError(f"不支持的音频策略：{audio_q}")
                    dl["audio_quality"] = audio_q

                    raw_mb = dl.get("max_filesize_mb", 0)
                    max_mb = 0 if raw_mb in (None, "") else int(raw_mb)
                    dl["max_filesize_mb"] = max(0, min(102400, max_mb))

                    raw_frag = dl.get("concurrent_fragments", 4)
                    frag = 4 if raw_frag in (None, "") else int(raw_frag)
                    dl["concurrent_fragments"] = max(1, min(16, frag))

                    dl["limit_rate"] = normalize_rate_limit(str(dl.get("limit_rate") or ""))
                    cleaned_extra = sanitize_ytdlp_extra_args(str(dl.get("extra_args") or ""))
                    dl["extra_args"] = shlex.join(cleaned_extra) if cleaned_extra else ""
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"下载参数无效：{exc}") from exc
                staged.append(("download", dl))
            elif key == "render":
                r = dict(value)
                try:
                    raw_crf = r.get("crf", 21)
                    r["crf"] = max(12, min(36, 21 if raw_crf in (None, "") else int(raw_crf)))
                    raw_sh = r.get("scale_height", 0)
                    sh = 0 if raw_sh in (None, "") else int(raw_sh)
                    r["scale_height"] = 0 if sh <= 0 else max(144, min(4320, sh))
                    raw_mbps = r.get("max_bitrate_kbps", 0)
                    mbps = 0 if raw_mbps in (None, "") else int(raw_mbps)
                    r["max_bitrate_kbps"] = max(0, min(200000, mbps))
                    preset = str(r.get("preset") or "medium").strip().lower()
                    if preset not in _VALID_RENDER_PRESETS:
                        raise ValueError(f"不支持的编码速度预设：{preset}")
                    r["preset"] = preset
                    RenderConfig(**{k: v for k, v in r.items() if k in RenderConfig.model_fields})
                except (ValidationError, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"压制参数无效：{exc}") from exc
                staged.append(("render", r))
            elif key == "subtitle_style":
                try:
                    StyleProfile.model_validate(value)
                except (ValidationError, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"字幕样式参数无效：{exc}") from exc
                staged.append(("subtitle_style", value))
            elif key == "proxy_mode":
                pm = str(value or "").strip().lower()
                if pm not in {"", "system", "custom", "none"}:
                    raise HTTPException(status_code=400, detail=f"无效的代理模式：{pm}")
                staged.append(("proxy_mode", pm))
            elif key == "proxy":
                if isinstance(value, dict):
                    pm = str(value.get("mode") or "").strip().lower()
                    if pm and pm not in {"system", "custom", "none"}:
                        raise HTTPException(status_code=400, detail=f"无效的代理模式：{pm}")
                    cp = str(value.get("custom_proxy") or "").strip()
                    if cp and not is_valid_proxy_url(cp):
                        raise HTTPException(
                            status_code=400,
                            detail="代理地址格式无效，请填写如 http://127.0.0.1:7890 或 socks5://127.0.0.1:7890",
                        )
                    staged.append(("proxy", value))
                else:
                    p_str = str(value or "").strip()
                    if p_str and not is_valid_proxy_url(p_str):
                        raise HTTPException(
                            status_code=400,
                            detail="代理地址格式无效，请填写如 http://127.0.0.1:7890 或 socks5://127.0.0.1:7890",
                        )
                    staged.append(("proxy", p_str))
            elif key == "timeouts":
                staged.append(("timeouts", normalize_timeout_config(value)))
            elif key == "retry":
                staged.append(("retry", normalize_retry_config(value)))
            elif key == "auto_update":
                staged.append(("auto_update", resolve_auto_update_config(value)))
            elif key == "timeline":
                try:
                    staged.append(("timeline", normalize_timeline_config(value)))
                except (ValidationError, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"AI 时间轴配置无效：{exc}") from exc
            else:
                staged.append((key, value))

        for key, value in staged:
            repo.set_setting(key, value)
        if reschedule_poll is not None:
            scheduler.reschedule(reschedule_poll)
        return repo.get_all_settings()

    @router.post("/api/settings/test-notify")
    def test_notify(payload: TestNotifyPayload | None = None) -> dict[str, Any]:
        notify_raw = dict(repo.get_setting("notify", {}) or {})
        overrides: dict[str, str] = {}
        if payload is not None:
            raw_over = payload.model_dump(exclude_none=True)
            if raw_over:
                overrides = {k: str(v).strip() for k, v in raw_over.items()}
                notify_raw.update(overrides)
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
            delivered = notifier.send("Auto-Yaki 测试通知", "推送配置连通正常！当熟肉进入审片台时会自动向此群发送提醒。")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc
        if not delivered:
            raise HTTPException(
                status_code=400,
                detail="请先填写至少一个通知渠道（Telegram / Discord / 飞书 / 钉钉 / 企业微信 Webhook）后再发送测试。",
            )
        if overrides:
            repo.set_setting("notify", notify_raw)
        return {"delivered": delivered, "warnings": list(getattr(notifier, "last_errors", []) or [])}

    # ------------------------------------------------------------------
    # Real-time WebSocket Event Stream
    # ------------------------------------------------------------------
    @router.websocket("/ws/events")
    async def ws_events(websocket: WebSocket) -> None:
        await websocket.accept()
        loop = asyncio.get_running_loop()
        queue = events.subscribe(loop)
        try:
            for item in events.recent_events()[-50:]:
                await websocket.send_json(item)
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "ping", "timestamp": "", "payload": {}})
                    continue
                if event is None:
                    break
                await websocket.send_json(event)
        except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError):
            pass
        finally:
            events.unsubscribe(queue)

    return router
