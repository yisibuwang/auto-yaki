"""Strict Concurrency=1 serial pipeline runner with full AI, colorizing, rendering, and post-processing."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..adapters.base import SubtitleEngineAdapter, SubtitleTaskRequest
from ..adapters.finesub_adapter import FinesubDetector, FinesubExternalAdapter
from ..adapters.nonoka_detector import NonokaDetector
from ..adapters.nonoka_library import (
    compute_nonoka_fingerprint,
    generate_nonoka_media_id,
    is_valid_nonoka_media_id,
    probe_media_info,
    register_in_nonoka_library,
    write_nonoka_document,
)
from ..adapters.nonoka_sidecar import ManagedNonokaAdapter, NonokaSessionManager, NonokaSidecarError
from ..config import AppConfig
from ..db.models import VideoRecord, VideoStatus, VtuberRecord
from ..db.repository import Repository, utc_now_iso
from ..pipeline.ai_chunker import (
    MAX_RESCUE_ROUNDS,
    check_span_has_audio_activity,
    consolidate_chunk_tracks,
    extract_ai_chunk,
    inspect_chunk_quality,
    load_chunk_manifest,
    make_chunk_media_id,
    merge_rescued_chunk_document,
    plan_chunk_spans,
    plan_rescue_subspans,
    resolve_chunk_policy,
    save_chunk_manifest,
    stitch_chunk_documents,
)
from ..pipeline.ass_colorizer import (
    StyleProfile,
    colorize_document,
    render_document_to_ass,
    render_document_to_srt,
    sample_subtitle_lines,
)
from ..pipeline.chapters import (
    generate_timeline_summary,
    inspect_timeline_staleness,
    load_timeline_summary,
    render_desc_outline,
    resolve_effective_timeline_config,
)
from ..pipeline.cleaner import DiskCleaner
from ..pipeline.downloader import (
    DownloadCancelledError,
    DownloadConfig,
    DownloadPausedError,
    YouTubeDownloader,
)
from ..pipeline.yt_cookies import resolve_youtube_cookies_file
from ..pipeline.metadata import (
    build_compliant_description,
    load_info_json,
    render_cover_badge,
    translate_metadata,
)
from ..pipeline.monitor import (
    compute_live_recheck_until,
    friendly_live_wait_message,
    infer_live_status_from_error,
    is_live_or_upcoming_error,
    probe_single_video_url,
)
from ..pipeline.nonoka_sync import (
    clear_recolor_request,
    compute_document_hash,
    compute_pieces_hash,
    load_render_plan,
    load_render_sync_state,
    pieces_duration,
    pieces_to_dicts,
    read_nonoka_disk_document,
    read_nonoka_video_edit_pieces,
    read_recolor_request,
    remap_document_for_pieces,
    save_render_plan,
    save_render_sync_state,
)
from ..pipeline.renderer import (
    RenderCancelledError,
    RenderConfig,
    VideoRenderer,
    estimate_output_size,
    probe_has_audio,
)
from ..pipeline.tool_installer import resolve_tool_executable
from ..pipeline.upload_orchestrator import (
    UploadPreconditionError,
    compute_backoff_delay_sec,
    compute_smart_retry_status,
    is_long_cloud_task_timeout,
    is_retryable_error,
    resolve_retry_config,
    resolve_timeout_config,
    send_configured_notification,
    start_bilibili_upload,
)
from ..pipeline.voiceprint import (
    VoiceprintEntry,
    detect_collab_vtubers,
    resolve_collab_track_identities,
    unpack_embedding,
)
from ..system.process import hidden_subprocess_kwargs
from ..system.proxy import resolve_effective_proxy

_SOURCE_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts")
_SOURCE_THUMB_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def _find_source_video(work_dir: Path) -> Path | None:
    """Strictly locate a non-empty `source.<ext>` video file (never matching `source.f137.mp4`)."""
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


def _find_source_thumb(work_dir: Path) -> Path | None:
    if not work_dir.is_dir():
        return None
    for ext in _SOURCE_THUMB_SUFFIXES:
        cand = work_dir / f"source{ext}"
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def parse_knowledge_subjects(raw: str) -> list[str]:
    """Split comma/Chinese-comma/newline separated knowledge subject tags into unique names."""
    parts = [p.strip() for p in re.split(r"[,，、;；\r\n]+", raw or "") if p.strip()]
    seen: set[str] = set()
    result: list[str] = []
    for item in parts:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result[:8]


def _parse_optional_int(value: Any, *, min_val: int, max_val: int) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if min_val <= parsed <= max_val:
        return parsed
    return None


def compute_ai_task_signature(engine_backend: str, req: SubtitleTaskRequest) -> str:
    """Stable signature of core AI parameters; detects when user changed engine/settings before retry."""
    sig_obj = {
        "backend": engine_backend,
        "engine": (req.transcription_engine or "finesub").strip().lower(),
        "llm_model": (req.llm_model or "").strip(),
        "target": req.target,
        "language": req.language,
        "diarization": req.diarization,
        "diarization_max_speakers": req.diarization_max_speakers,
        "separate": bool(req.separate),
        "knowledge": req.knowledge,
        "knowledge_subjects": req.knowledge_subjects,
        "correction_media": req.correction_media,
        "correction_retrieval": req.correction_retrieval,
        "correction_difficulty": req.correction_difficulty,
        "correction_fast": req.correction_fast,
        "correction_extra_style": (req.correction_extra_style or "").strip(),
        "correction_extra_info": (req.correction_extra_info or "").strip(),
    }
    return json.dumps(sig_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_task_progress(prog_raw: Any, prev_pct: float = 0.0) -> tuple[float, str]:
    """Parse task progress from either Nonoka's dict `{completed, total, unit, message}` or a float."""
    if prog_raw is None:
        return prev_pct, ""
    if isinstance(prog_raw, dict):
        message = str(prog_raw.get("message") or prog_raw.get("detail") or "").strip()
        completed = prog_raw.get("completed")
        total = prog_raw.get("total")
        unit = str(prog_raw.get("unit") or "").strip()
        try:
            comp_f = float(completed) if completed is not None else None
            tot_f = float(total) if total is not None else None
        except (TypeError, ValueError):
            comp_f, tot_f = None, None
        if comp_f is not None and tot_f is not None and tot_f > 0:
            pct = max(0.0, min(100.0, (comp_f / tot_f) * 100.0))
            return pct, message
        if comp_f is not None and unit == "%":
            return max(0.0, min(100.0, comp_f)), message
        return prev_pct, message
    if isinstance(prog_raw, (int, float)) and not isinstance(prog_raw, bool):
        val = float(prog_raw)
        pct = val * 100.0 if 0.0 <= val <= 1.0 else val
        return max(0.0, min(100.0, pct)), ""
    try:
        val = float(prog_raw)
        pct = val * 100.0 if 0.0 <= val <= 1.0 else val
        return max(0.0, min(100.0, pct)), ""
    except (TypeError, ValueError):
        return prev_pct, ""


class _WorkerShutdownInterrupt(RuntimeError):
    """Raised when the worker is shutting down gracefully while a stage is running."""


class EventHub:
    """Thread-safe event broadcaster feeding FastAPI WebSocket subscribers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]] = []
        self._recent: list[dict[str, Any]] = []

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[dict[str, Any] | None]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append((loop, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers = [(lp, q) for lp, q in self._subscribers if q is not queue]

    def close(self) -> None:
        """Signal all active WebSocket subscribers to disconnect immediately during shutdown."""
        with self._lock:
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(self._enqueue_nonblocking, queue, None)
            except RuntimeError:
                pass

    def recent_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"type": event_type, "timestamp": utc_now_iso(), "payload": payload}
        with self._lock:
            self._recent.append(event)
            if len(self._recent) > 200:
                self._recent = self._recent[-200:]
            subscribers = list(self._subscribers)
        dead_queues: list[asyncio.Queue[dict[str, Any] | None]] = []
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(self._enqueue_nonblocking, queue, event)
            except RuntimeError:
                dead_queues.append(queue)
        if dead_queues:
            with self._lock:
                self._subscribers = [(lp, q) for lp, q in self._subscribers if q not in dead_queues]

    @staticmethod
    def _enqueue_nonblocking(
        queue: asyncio.Queue[dict[str, Any] | None],
        item: dict[str, Any] | None,
    ) -> None:
        if queue.full():
            # Preserve state-transition events and shutdown sentinel over high-frequency log/progress bursts
            if item is not None and item.get("type") in {"task.log", "task.progress"}:
                return
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass


class SerialWorker:
    """Single-worker serial loop guaranteeing Concurrency = 1 across GPU & disk stages."""

    def __init__(
        self,
        config: AppConfig,
        repo: Repository,
        events: EventHub,
        *,
        poll_sleep_sec: float = 2.0,
        ai_poll_interval_sec: float = 2.0,
        adapter_factory: Callable[[], SubtitleEngineAdapter] | None = None,
        renderer_factory: Callable[[], VideoRenderer] | None = None,
        embedding_extractor: Callable[[Path, float, float], list[float]] | None = None,
        nonoka_sessions: NonokaSessionManager | None = None,
    ) -> None:
        self.config = config
        self.repo = repo
        self.events = events
        self._poll_sleep_sec = poll_sleep_sec
        self._ai_poll_interval_sec = ai_poll_interval_sec
        self._adapter_factory = adapter_factory
        self._renderer_factory = renderer_factory
        self._embedding_extractor = embedding_extractor
        self._nonoka_sessions = nonoka_sessions or NonokaSessionManager()
        self._stop_event = threading.Event()
        self._paused = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_video_id: int | None = None
        self._active_stage: str = ""
        self._active_progress: float = 0.0
        self._active_line: str = ""
        self._active_ai_adapter: SubtitleEngineAdapter | None = None
        self._active_ai_task_id: str = ""
        self._active_stage_cancel: threading.Event | None = None
        self._active_stage_pause: threading.Event | None = None
        self._active_stage_done: threading.Event | None = None
        self._cancel_requested: set[int] = set()
        self._active_uploads: dict[int, dict[str, Any]] = {}
        self._upload_cancel_events: dict[int, threading.Event] = {}
        self._upload_threads: dict[int, threading.Thread] = {}
        self._last_blocked_emit: dict[tuple[int, str], float] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="auto-yaki-serial-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        adapter_to_cancel: SubtitleEngineAdapter | None = None
        task_id_to_cancel = ""
        with self._lock:
            if self._active_stage_cancel is not None:
                self._active_stage_cancel.set()
            adapter_to_cancel = self._active_ai_adapter
            task_id_to_cancel = self._active_ai_task_id
            for evt in list(self._upload_cancel_events.values()):
                evt.set()
            upload_threads = list(self._upload_threads.values())
        if adapter_to_cancel is not None and task_id_to_cancel:
            try:
                adapter_to_cancel.cancel_task(task_id_to_cancel)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        for ut in upload_threads:
            if ut.is_alive():
                ut.join(timeout=3.0)

    def pause(self) -> None:
        with self._lock:
            self._paused.set()
            stage_pause_evt = self._active_stage_pause
            stage_done_evt = self._active_stage_done
            active_vid = self._active_video_id
            active_stage = self._active_stage
        if stage_pause_evt is not None:
            stage_pause_evt.set()
        self.events.publish(
            "worker.state",
            {
                "paused": True,
                "pausing_video_id": active_vid if stage_pause_evt is not None else None,
                "pausing_stage": active_stage if stage_pause_evt is not None else "",
            },
        )
        if stage_done_evt is not None:
            stage_done_evt.wait(timeout=2.0)

    def resume(self) -> None:
        self._paused.clear()
        self._wake_event.set()
        self.events.publish("worker.state", {"paused": False})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            active_vid = self._active_video_id
            active_stage = self._active_stage
            active_progress = self._active_progress
            active_line = self._active_line
            first_upload = next(iter(self._active_uploads.values()), None)
            upload_copy = dict(first_upload) if first_upload is not None else None
            if active_vid is None and upload_copy is not None:
                active_vid = int(upload_copy["video_id"])
                active_stage = "upload"
                active_progress = float(upload_copy.get("progress_pct") or 0.0)
                active_line = str(upload_copy.get("line") or "")
            return {
                "running": self._thread is not None and self._thread.is_alive(),
                "paused": self._paused.is_set(),
                "concurrency": 1,
                "active_video_id": active_vid,
                "active_stage": active_stage,
                "active_progress": active_progress,
                "active_line": active_line,
                "active_upload": upload_copy,
            }

    def start_upload_tracking(self, video_row_id: int, file_size_bytes: int = 0) -> threading.Event:
        """Atomically register an active background Bilibili upload and return its cancel Event."""
        evt = threading.Event()
        with self._lock:
            if video_row_id in self._active_uploads or video_row_id in self._upload_cancel_events:
                raise RuntimeError("already_uploading")
            self._upload_cancel_events[video_row_id] = evt
            self._active_uploads[video_row_id] = {
                "video_id": video_row_id,
                "progress_pct": 1.0,
                "line": "正在连接 B 站上传节点...",
                "file_size_bytes": int(file_size_bytes),
                "started_at": utc_now_iso(),
            }
        return evt

    def update_upload_progress(self, video_row_id: int, progress_pct: float, line: str = "") -> None:
        with self._lock:
            entry = self._active_uploads.get(video_row_id)
            if entry is not None:
                entry["progress_pct"] = round(float(progress_pct), 1)
                if line:
                    entry["line"] = line

    def register_upload_thread(self, video_row_id: int, thread: threading.Thread) -> None:
        with self._lock:
            self._upload_threads[video_row_id] = thread

    def finish_upload_tracking(self, video_row_id: int, *, token: threading.Event | None = None) -> None:
        with self._lock:
            if token is not None:
                cur = self._upload_cancel_events.get(video_row_id)
                if cur is not None and cur is not token:
                    return
            self._upload_cancel_events.pop(video_row_id, None)
            self._active_uploads.pop(video_row_id, None)
            self._upload_threads.pop(video_row_id, None)

    def is_uploading(self, video_row_id: int | None = None) -> bool:
        with self._lock:
            if video_row_id is None:
                return bool(self._active_uploads)
            return video_row_id in self._active_uploads

    def _set_active(self, video_id: int | None, stage: str = "", progress: float = 0.0, line: str = "") -> None:
        with self._lock:
            self._active_video_id = video_id
            self._active_stage = stage
            self._active_progress = progress
            self._active_line = line
            if video_id is None:
                self._active_ai_adapter = None
                self._active_ai_task_id = ""
                self._active_stage_cancel = None
                self._active_stage_pause = None
                self._active_stage_done = None

    def cancel_video(self, video_row_id: int) -> dict[str, Any]:
        """Cancel a queued, uploading, or currently running video task cleanly."""
        adapter_to_cancel: SubtitleEngineAdapter | None = None
        task_id_to_cancel = ""
        stage_cancel_evt: threading.Event | None = None
        upload_cancel_evt: threading.Event | None = None
        is_active = False
        with self._lock:
            if video_row_id in self._upload_cancel_events:
                upload_cancel_evt = self._upload_cancel_events[video_row_id]
                is_active = True
            elif self._active_video_id == video_row_id:
                is_active = True
                self._cancel_requested.add(video_row_id)
                adapter_to_cancel = self._active_ai_adapter
                task_id_to_cancel = self._active_ai_task_id
                stage_cancel_evt = self._active_stage_cancel

        if upload_cancel_evt is not None:
            upload_cancel_evt.set()
            self.events.publish("task.cancel_requested", {"video_id": video_row_id, "stage": "upload"})
            return {"video_id": video_row_id, "status": "cancel_requested", "was_active": True}

        if is_active:
            if stage_cancel_evt is not None:
                stage_cancel_evt.set()
            if adapter_to_cancel is not None and task_id_to_cancel:
                try:
                    adapter_to_cancel.cancel_task(task_id_to_cancel)
                except (NotImplementedError, Exception):  # noqa: BLE001
                    pass
            self.events.publish("task.cancel_requested", {"video_id": video_row_id})
            return {"video_id": video_row_id, "status": "cancel_requested", "was_active": True}

        existing_video = self.repo.get_video(video_row_id)
        if existing_video is not None and existing_video.status in {
            VideoStatus.PENDING_REVIEW,
            VideoStatus.UPLOADED,
            VideoStatus.CLEANED,
        }:
            return {
                "video_id": video_row_id,
                "status": existing_video.status.value,
                "was_active": False,
                "cancelled": False,
            }

        updated = self.repo.update_video(
            video_row_id,
            status=VideoStatus.SKIPPED,
            next_retry_at="",
            error_msg="已由用户取消",
        )
        self.events.publish("task.cancelled", {"video_id": video_row_id, "stage": "queue"})
        return {
            "video_id": video_row_id,
            "status": updated.status.value if updated else VideoStatus.SKIPPED.value,
            "was_active": False,
            "cancelled": True,
        }

    def _build_detector(self) -> NonokaDetector:
        nonoka_cfg = self.repo.get_setting("nonoka", {}) or {}
        return NonokaDetector(
            data_dir_override=nonoka_cfg.get("data_dir") or None,
            source_dir_override=nonoka_cfg.get("source_dir") or None,
            python_override=nonoka_cfg.get("python_path") or None,
            desktop_exe_override=nonoka_cfg.get("desktop_exe") or None,
        )

    def _engine_backend(self) -> str:
        val = str(self.repo.get_setting("engine_backend", "nonoka") or "nonoka").strip().lower()
        return "finesub" if val == "finesub" else "nonoka"

    def _get_adapter(self) -> SubtitleEngineAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory()
        if self._engine_backend() == "finesub":
            fs_cfg = self.repo.get_setting("finesub", {}) or {}
            timeouts = resolve_timeout_config(self.repo)
            return FinesubExternalAdapter(
                FinesubDetector(
                    cli_override=fs_cfg.get("cli_path") or None,
                    work_dir_override=fs_cfg.get("work_dir") or None,
                ),
                extra_args=str(fs_cfg.get("extra_args") or ""),
                timeout_sec=int(timeouts.get("ai_max_minutes", 360)) * 60,
                stall_timeout_sec=int(timeouts.get("ai_stall_minutes", 30)) * 60,
            )
        return ManagedNonokaAdapter(self._nonoka_sessions, self._build_detector())

    def _get_renderer(self) -> VideoRenderer:
        if self._renderer_factory is not None:
            return self._renderer_factory()
        render_raw = self.repo.get_setting("render", {}) or {}
        timeouts = resolve_timeout_config(self.repo)
        ffmpeg_bin = resolve_tool_executable(
            "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
        ) or "ffmpeg"
        return VideoRenderer(
            RenderConfig(
                ffmpeg_bin=ffmpeg_bin,
                prefer_nvenc=bool(render_raw.get("prefer_nvenc", True)),
                crf=int(render_raw.get("crf") or 21),
                preset=str(render_raw.get("preset") or "medium"),
                audio_bitrate=str(render_raw.get("audio_bitrate") or "192k"),
                scale_height=int(render_raw.get("scale_height") or 0),
                max_bitrate_kbps=max(0, int(render_raw.get("max_bitrate_kbps") or 0)),
                timeout_sec=int(timeouts["render_max_minutes"]) * 60,
                stall_timeout_sec=int(timeouts["render_stall_minutes"]) * 60,
            )
        )

    def _work_dir(self, video: VideoRecord) -> Path:
        if video.work_dir:
            return Path(video.work_dir)
        return self.config.videos_dir / f"{video.platform}_{video.video_id}"

    def promote_ready_retries(self, now_iso: str | None = None) -> list[int]:
        """Re-enqueue FAILED videos whose exponential-backoff timer has elapsed."""
        promoted: list[int] = []
        for video in self.repo.list_ready_retries(now_iso=now_iso):
            target_status = compute_smart_retry_status(self.repo, video, self._work_dir(video))
            self.repo.update_video(
                video.id,
                status=target_status,
                next_retry_at="",
                error_msg="",
            )
            self.events.publish(
                "task.auto_retried",
                {
                    "video_id": video.id,
                    "attempt": video.retry_count,
                    "target_status": target_status.value,
                },
            )
            promoted.append(video.id)
        return promoted

    def _handle_stage_failure(
        self,
        video: VideoRecord,
        run_id: int,
        stage: str,
        exc: Exception,
        *,
        nonoka_task_id: str | None = None,
    ) -> None:
        """Record stage failure and optionally schedule an exponential-backoff automatic retry."""
        err_text = str(exc)
        low_err = err_text.lower()
        if stage == "ai" and (
            is_long_cloud_task_timeout(err_text)
            or "http 413" in low_err
            or "payload too large" in low_err
        ):
            err_text = (
                f"{err_text}\n[提示：检测到云端单段音频过长触发服务端超时或体积限制，"
                "建议在「模型设置 → 超长视频分段听译」开启自动分段或调小每段分钟数（如 15～20 分钟）后重试]"
            )
        retry_cfg = resolve_retry_config(self.repo)
        max_attempts = int(retry_cfg["max_attempts"])
        will_retry = bool(
            retry_cfg["enabled"]
            and video.retry_count < max_attempts
            and is_retryable_error(stage, err_text)
        )
        if will_retry:
            next_attempt = video.retry_count + 1
            delay_sec = compute_backoff_delay_sec(
                next_attempt,
                base_delay_sec=int(retry_cfg["base_delay_sec"]),
                max_delay_sec=int(retry_cfg["max_delay_sec"]),
            )
            next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay_sec)).isoformat().replace("+00:00", "Z")
            display_err = f"{err_text}\n[自动重试已排程：第 {next_attempt}/{max_attempts} 次，约 {delay_sec} 秒后自动断点续跑]"
            self.repo.update_video(
                video.id,
                status=VideoStatus.FAILED,
                retry_count=next_attempt,
                next_retry_at=next_at,
                error_msg=display_err,
            )
            self.repo.finish_task_run(
                run_id,
                status="failed",
                progress_pct=0.0,
                nonoka_task_id=nonoka_task_id,
                error_detail=err_text,
            )
            self.events.publish(
                "task.failed",
                {
                    "video_id": video.id,
                    "stage": stage,
                    "error": err_text,
                    "auto_retry_attempt": next_attempt,
                    "auto_retry_max": max_attempts,
                    "auto_retry_delay_sec": delay_sec,
                    "next_retry_at": next_at,
                },
            )
            self.events.publish(
                "task.retry_scheduled",
                {
                    "video_id": video.id,
                    "stage": stage,
                    "attempt": next_attempt,
                    "max_attempts": max_attempts,
                    "delay_sec": delay_sec,
                    "next_retry_at": next_at,
                },
            )
            return

        self.repo.update_video(
            video.id,
            status=VideoStatus.FAILED,
            next_retry_at="",
            error_msg=err_text,
        )
        self.repo.finish_task_run(
            run_id,
            status="failed",
            progress_pct=0.0,
            nonoka_task_id=nonoka_task_id,
            error_detail=err_text,
        )
        self.events.publish("task.failed", {"video_id": video.id, "stage": stage, "error": err_text})

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self._paused.is_set():
                self._wake_event.wait(self._poll_sleep_sec)
                self._wake_event.clear()
                continue
            try:
                self.repo.promote_ready_cooldowns()
                self.promote_ready_retries()
                processed = self.run_once()
                if not processed:
                    self._wake_event.wait(self._poll_sleep_sec)
                    self._wake_event.clear()
            except Exception as exc:  # noqa: BLE001
                self.events.publish("worker.error", {"message": str(exc)})
                self._wake_event.wait(self._poll_sleep_sec)
                self._wake_event.clear()

    def run_once(self) -> bool:
        """Execute at most one pipeline stage strictly serially; returns True if work was done."""
        # Prioritize advancing in-flight items so disk clears quickly; if QUEUED_AI is temporarily
        # blocked (e.g. Nonoka Desktop open), continue to QUEUED_DOWNLOAD so downloads aren't starved.
        for status, stage_name, handler in (
            (VideoStatus.POST_PROCESSING, "post_process", self._run_post_processing),
            (VideoStatus.RENDERING, "render", self._run_render),
            (VideoStatus.COLORING_ASS, "colorize", self._run_colorize),
            (VideoStatus.QUEUED_AI, "ai", self._run_ai_stage),
            (VideoStatus.QUEUED_DOWNLOAD, "download", self._run_download),
        ):
            with self._lock:
                video = self.repo.next_queued_video((status,))
                if video is None:
                    continue
                if status != VideoStatus.QUEUED_AI:
                    # Atomically claim active_video_id before releasing self._lock so concurrent
                    # cancel_video() sees was_active=True instead of racing on DB status.
                    self._active_video_id = video.id
                    self._active_stage = stage_name
                    self._active_progress = 0.0
                    self._active_line = ""
            if handler(video):
                return True
        return False

    def _defer_live_video(
        self,
        video: VideoRecord,
        run_id: int,
        *,
        live_status: str,
        reason: str = "",
        cooldown_until: str = "",
    ) -> None:
        """Defer an upcoming/live/post-live stream into WAITING_COOLDOWN instead of FAILED."""
        mon_raw = self.repo.get_setting("monitor", {}) or {}
        try:
            poll_min = int(mon_raw.get("poll_interval_minutes") or self.config.poll_interval_minutes)
        except (TypeError, ValueError):
            poll_min = self.config.poll_interval_minutes
        recheck_until = cooldown_until or compute_live_recheck_until(min(15, max(5, poll_min)))
        wait_msg = reason if reason != "" else friendly_live_wait_message(live_status)
        self.repo.update_video(
            video.id,
            status=VideoStatus.WAITING_COOLDOWN,
            live_status=live_status,
            cooldown_until=recheck_until,
            retry_count=0,
            next_retry_at="",
            error_msg=wait_msg,
        )
        self.repo.finish_task_run(
            run_id,
            status="deferred",
            progress_pct=0.0,
            error_detail=wait_msg or f"waiting live_status={live_status}",
        )
        self.events.publish(
            "task.deferred",
            {
                "video_id": video.id,
                "stage": "download",
                "live_status": live_status,
                "cooldown_until": recheck_until,
                "message": wait_msg,
            },
        )

    # ------------------------------------------------------------------
    # Stage 1: Download
    # ------------------------------------------------------------------
    def _run_download(self, video: VideoRecord) -> bool:
        self._set_active(video.id, "download", 0.0)
        run = self.repo.create_task_run(video.id, "download")
        self.repo.update_video(video.id, status=VideoStatus.DOWNLOADING, error_msg="")
        self.events.publish(
            "task.started",
            {"video_id": video.id, "external_id": video.video_id, "stage": "download"},
        )
        work_dir = self._work_dir(video)
        dl_cfg_raw = self.repo.get_setting("download", {}) or {}
        cookies_file = resolve_youtube_cookies_file(self.config.cookies_dir, dl_cfg_raw)
        yt_dlp_bin = resolve_tool_executable(
            "yt-dlp", self.config.tools_dir, str(dl_cfg_raw.get("yt_dlp_bin") or "")
        ) or "yt-dlp"
        render_raw = self.repo.get_setting("render", {}) or {}
        ffmpeg_bin = resolve_tool_executable(
            "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
        )
        node_bin = resolve_tool_executable(
            "node", self.config.tools_dir, str(dl_cfg_raw.get("node_bin") or "")
        )
        timeouts = resolve_timeout_config(self.repo)
        dl_cfg = DownloadConfig(
            yt_dlp_bin=yt_dlp_bin,
            ffmpeg_bin=ffmpeg_bin,
            proxy=resolve_effective_proxy(self.repo),
            cookies_file=cookies_file,
            pot_server_home=str(dl_cfg_raw.get("pot_server_home") or ""),
            pot_plugin_dir=str(dl_cfg_raw.get("pot_plugin_dir") or ""),
            node_bin=node_bin,
            max_height=int(dl_cfg_raw.get("max_height") if dl_cfg_raw.get("max_height") is not None else 1080),
            max_fps=int(dl_cfg_raw.get("max_fps") or 0),
            codec_preference=str(dl_cfg_raw.get("codec_preference") or "auto"),
            audio_quality=str(dl_cfg_raw.get("audio_quality") or "best"),
            max_filesize_mb=int(dl_cfg_raw.get("max_filesize_mb") or 0),
            concurrent_fragments=int(dl_cfg_raw.get("concurrent_fragments") or 4),
            limit_rate=str(dl_cfg_raw.get("limit_rate") or ""),
            extra_args=str(dl_cfg_raw.get("extra_args") or ""),
            timeout_sec=int(timeouts["download_max_minutes"]) * 60,
            stall_timeout_sec=int(timeouts["download_stall_minutes"]) * 60,
        )
        downloader = YouTubeDownloader(dl_cfg)
        stage_cancel = threading.Event()
        stage_pause = threading.Event()
        stage_done = threading.Event()
        last_dl_pct = 0.0
        with self._lock:
            self._active_stage_cancel = stage_cancel
            self._active_stage_pause = stage_pause
            self._active_stage_done = stage_done
            if video.id in self._cancel_requested or self._stop_event.is_set():
                stage_cancel.set()
            if self._paused.is_set():
                stage_pause.set()
        try:
            # When re-checking a deferred upcoming/live/post-live YouTube stream, probe first
            # so we cleanly re-defer without triggering a failing/hanging yt-dlp download.
            if (
                video.platform == "youtube"
                and video.live_status in {"is_live", "is_upcoming", "post_live"}
                and video.source_url.startswith(("http://", "https://"))
            ):
                try:
                    meta, probe_err = probe_single_video_url(
                        video.source_url,
                        yt_dlp_bin=yt_dlp_bin,
                        proxy=dl_cfg.proxy,
                        cookies_file=cookies_file,
                        node_bin=node_bin,
                    )
                except (OSError, subprocess.SubprocessError) as probe_exc:
                    meta, probe_err = {}, str(probe_exc)
                probed_live = str(meta.get("live_status") or "") if meta else ""
                probed_avail = str(meta.get("availability") or "public") if meta else "public"
                if probed_live in {"is_live", "is_upcoming", "post_live"} or is_live_or_upcoming_error(probe_err):
                    next_live = probed_live or infer_live_status_from_error(probe_err or video.live_status)
                    self._defer_live_video(video, run.id, live_status=next_live)
                    return True
                low_probe_err = (probe_err or "").lower()
                permanent_unavailable = (
                    probed_avail in {"private", "subscriber_only", "unavailable"}
                    or (
                        not meta
                        and any(
                            tok in low_probe_err
                            for tok in (
                                "private video",
                                "members-only",
                                "join this channel",
                                "video unavailable",
                                "has been removed",
                                "account associated with this video has been terminated",
                            )
                        )
                    )
                )
                if permanent_unavailable:
                    reason = "直播回放已私密、删除或仅限会员，已停止自动重检与下载"
                    self.repo.update_video(
                        video.id,
                        status=VideoStatus.SKIPPED,
                        live_status="",
                        cooldown_until="",
                        retry_count=0,
                        next_retry_at="",
                        error_msg=reason,
                    )
                    self.repo.finish_task_run(run.id, status="cancelled", progress_pct=0.0, error_detail=reason)
                    self.events.publish("task.cancelled", {"video_id": video.id, "stage": "download", "message": reason})
                    return True
                probed_dur = int(round(float(meta.get("duration") or 0))) if meta else 0
                if not meta or meta.get("_partial_oembed") or (not probed_live and probed_dur <= 0):
                    self._defer_live_video(
                        video,
                        run.id,
                        live_status=video.live_status,
                        reason="直播状态探测临时失败或结果不完整，稍后自动重新检测（避免误下载直播流）",
                    )
                    return True
                if meta:
                    next_live_status = probed_live or "was_live"
                    meta_patch: dict[str, Any] = {"live_status": next_live_status}
                    if probed_dur > 0:
                        meta_patch["duration_sec"] = probed_dur
                    if meta.get("title"):
                        meta_patch["title_orig"] = str(meta["title"]).strip()
                    if meta.get("description") and not video.desc_orig:
                        meta_patch["desc_orig"] = str(meta["description"])
                    mon_raw = self.repo.get_setting("monitor", {}) or {}
                    try:
                        cooldown_min = (
                            int(mon_raw["post_stream_cooldown_minutes"])
                            if "post_stream_cooldown_minutes" in mon_raw
                            and mon_raw["post_stream_cooldown_minutes"] is not None
                            else self.config.post_stream_cooldown_minutes
                        )
                    except (TypeError, ValueError):
                        cooldown_min = self.config.post_stream_cooldown_minutes
                    if next_live_status == "was_live" and cooldown_min > 0:
                        rel_ts = meta.get("release_timestamp")
                        now_dt = datetime.now(timezone.utc)
                        if rel_ts:
                            ready_at = datetime.fromtimestamp(float(rel_ts), tz=timezone.utc) + timedelta(
                                minutes=cooldown_min
                            )
                        else:
                            # Stream just transitioned from live/post_live without release_timestamp -> defer cooldown
                            ready_at = now_dt + timedelta(minutes=cooldown_min)
                        if now_dt < ready_at:
                            self.repo.update_video(video.id, **meta_patch)
                            self._defer_live_video(
                                video,
                                run.id,
                                live_status="was_live",
                                reason="直播已结束，正在等待下播缓冲完成后自动下载",
                                cooldown_until=ready_at.isoformat().replace("+00:00", "Z"),
                            )
                            return True
                    video = self.repo.update_video(video.id, **meta_patch) or video

            info_backfilled = False

            def _extract_info_backfill(cur_video: VideoRecord, info_data: dict[str, Any]) -> dict[str, Any]:
                if not info_data:
                    return {}
                patch: dict[str, Any] = {}
                if not cur_video.duration_sec or cur_video.duration_sec <= 0:
                    try:
                        info_dur = int(round(float(info_data.get("duration") or 0)))
                    except (TypeError, ValueError):
                        info_dur = 0
                    if info_dur > 0:
                        patch["duration_sec"] = info_dur
                if (not cur_video.title_orig or cur_video.title_orig == cur_video.video_id) and info_data.get("title"):
                    cleaned_title = str(info_data["title"]).strip()
                    if cleaned_title:
                        patch["title_orig"] = cleaned_title
                if not cur_video.desc_orig and info_data.get("description"):
                    patch["desc_orig"] = str(info_data["description"])
                if not cur_video.published_at:
                    if info_data.get("timestamp"):
                        try:
                            patch["published_at"] = (
                                datetime.fromtimestamp(float(info_data["timestamp"]), tz=timezone.utc)
                                .isoformat()
                                .replace("+00:00", "Z")
                            )
                        except (ValueError, TypeError, OSError):
                            pass
                    elif info_data.get("upload_date") and len(str(info_data["upload_date"])) == 8:
                        ud = str(info_data["upload_date"])
                        patch["published_at"] = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}"
                all_vtbs = self.repo.list_vtubers()
                matched_vtb_id = cur_video.vtuber_id
                if matched_vtb_id is None and info_data.get("channel_id"):
                    info_cid = str(info_data["channel_id"]).strip()
                    for cand_vtb in all_vtbs:
                        if cand_vtb.channel_id == info_cid:
                            matched_vtb_id = cand_vtb.id
                            patch["vtuber_id"] = cand_vtb.id
                            if cand_vtb.keep_forever and not cur_video.keep_forever:
                                patch["keep_forever"] = True
                            break
                if cur_video.collab_vtuber_ids is None:
                    detect_text = "\n".join(
                        [
                            str(patch.get("title_orig") or cur_video.title_orig or ""),
                            str(info_data.get("title") or ""),
                            str(patch.get("desc_orig") or cur_video.desc_orig or ""),
                            str(info_data.get("description") or ""),
                        ]
                    )
                    detected_collab = detect_collab_vtubers(
                        detect_text,
                        all_vtbs,
                        host_vtuber_id=matched_vtb_id,
                    )
                    if len(detected_collab) >= 2:
                        patch["collab_vtuber_ids"] = detected_collab
                return patch

            def _progress(pct: float, line: str) -> None:
                nonlocal last_dl_pct, info_backfilled, video
                if stage_cancel.is_set() or stage_pause.is_set():
                    return
                last_dl_pct = pct
                if not info_backfilled and (
                    not video.title_orig
                    or video.title_orig == video.video_id
                    or not video.duration_sec
                    or video.vtuber_id is None
                ):
                    live_info_path = work_dir / "source.info.json"
                    if live_info_path.is_file():
                        live_info = load_info_json(live_info_path)
                        if live_info:
                            info_backfilled = True
                            live_patch = _extract_info_backfill(video, live_info)
                            if live_patch:
                                updated_vid = self.repo.update_video(video.id, **live_patch)
                                if updated_vid is not None:
                                    video = updated_vid
                                self.events.publish(
                                    "video.metadata_updated",
                                    {"video_id": video.id, "fields": list(live_patch.keys())},
                                )
                self._set_active(video.id, "download", pct, line)
                self.events.publish(
                    "task.progress",
                    {"video_id": video.id, "stage": "download", "progress_pct": pct, "line": line},
                )

            result = downloader.download(
                video.source_url,
                work_dir,
                on_progress=_progress,
                cancel_event=stage_cancel,
                pause_event=stage_pause,
            )
            # Backfill missing duration/title/description/vtuber_id from downloaded info.json or ffprobe
            patch_fields: dict[str, Any] = {
                "status": VideoStatus.QUEUED_AI,
                "work_dir": str(Path(result.video_path).parent),
                "retry_count": 0,
                "next_retry_at": "",
                "error_msg": "",
            }
            info = load_info_json(result.info_json_path)
            patch_fields.update(_extract_info_backfill(video, info))
            if (not video.duration_sec or video.duration_sec <= 0) and not patch_fields.get("duration_sec"):
                ffprobe_cand = Path(ffmpeg_bin).with_name("ffprobe.exe") if ffmpeg_bin else None
                ffprobe_exec = (
                    str(ffprobe_cand)
                    if (ffprobe_cand and ffprobe_cand.is_file())
                    else (resolve_tool_executable("ffprobe", self.config.tools_dir) or "ffprobe")
                )
                probed_dur, _, _ = probe_media_info(Path(result.video_path), ffprobe_bin=ffprobe_exec)
                info_dur = int(round(probed_dur))
                if info_dur > 0:
                    patch_fields["duration_sec"] = info_dur

            self.repo.update_video(video.id, **patch_fields)
            self.repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            self.events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "download",
                    "work_dir": str(work_dir),
                    "used_four_gates": result.used_four_gates,
                },
            )
            return True
        except DownloadPausedError as exc:
            with self._lock:
                user_cancelled = video.id in self._cancel_requested
            if user_cancelled:
                cancel_msg = "视频下载已由用户取消"
                self.repo.update_video(video.id, status=VideoStatus.SKIPPED, next_retry_at="", error_msg=cancel_msg)
                self.repo.finish_task_run(run.id, status="cancelled", progress_pct=last_dl_pct, error_detail=cancel_msg)
                self.events.publish("task.cancelled", {"video_id": video.id, "stage": "download", "message": cancel_msg})
                return True
            self.repo.update_video(
                video.id,
                status=VideoStatus.QUEUED_DOWNLOAD,
                work_dir=str(work_dir),
                next_retry_at="",
                error_msg="",
            )
            self.repo.finish_task_run(run.id, status="paused", progress_pct=last_dl_pct, error_detail=str(exc))
            self.events.publish(
                "task.paused",
                {
                    "video_id": video.id,
                    "stage": "download",
                    "progress_pct": last_dl_pct,
                    "message": "视频下载已暂停（恢复队列后将自动断点续下）",
                },
            )
            return True
        except DownloadCancelledError as exc:
            with self._lock:
                user_cancelled = video.id in self._cancel_requested
            if self._stop_event.is_set() and not user_cancelled:
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.QUEUED_DOWNLOAD,
                    work_dir=str(work_dir),
                    next_retry_at="",
                    error_msg="",
                )
                self.repo.finish_task_run(
                    run.id,
                    status="interrupted",
                    progress_pct=last_dl_pct,
                    error_detail="Worker stopped during download",
                )
                return True
            self.repo.update_video(video.id, status=VideoStatus.SKIPPED, next_retry_at="", error_msg=str(exc))
            self.repo.finish_task_run(run.id, status="cancelled", progress_pct=0.0, error_detail=str(exc))
            self.events.publish("task.cancelled", {"video_id": video.id, "stage": "download", "message": str(exc)})
            return True
        except Exception as exc:  # noqa: BLE001
            if video.platform == "youtube" and is_live_or_upcoming_error(str(exc)):
                inferred = infer_live_status_from_error(str(exc))
                self._defer_live_video(video, run.id, live_status=inferred)
                return True
            self._handle_stage_failure(video, run.id, "download", exc)
            return True
        finally:
            with self._lock:
                self._cancel_requested.discard(video.id)
            self._set_active(None, "", 0.0)
            stage_done.set()

    # ------------------------------------------------------------------
    # Stage 2: External Nonoka Sub X / FineSub AI Transcription & Diarization
    # ------------------------------------------------------------------
    def _execute_ai_unit(
        self,
        *,
        adapter: SubtitleEngineAdapter,
        video_id: int,
        run_id: int,
        engine_backend: str,
        task_req: SubtitleTaskRequest,
        prev_task_id: str = "",
        allow_list_lookup: bool = False,
        on_task_id: Callable[[str], None] | None = None,
        progress_range: tuple[float, float] = (0.0, 100.0),
        chunk_label: str = "",
    ) -> tuple[dict[str, Any] | None, str, bool, float, list[str]]:
        """Run one AI transcription/translation task (whole video or one chunk).

        Returns `(document_or_none, task_id, cancelled_by_user, last_overall_pct, stall_warnings)`.
        """
        task_id = ""
        cursor = 0
        resumed_mode = ""
        reused_completed_doc: dict[str, Any] | None = None
        cand_prev = (prev_task_id or "").strip()

        if not cand_prev and allow_list_lookup and engine_backend == "nonoka" and task_req.video_id:
            try:
                listed = adapter.list_tasks(limit=50)
                for item in listed.get("tasks") or []:
                    if str(item.get("media_id") or "") == task_req.video_id:
                        cand_snap = item.get("snapshot") if isinstance(item.get("snapshot"), dict) else {}
                        cand_id = str(cand_snap.get("task_id") or "").strip()
                        if cand_id:
                            cand_prev = cand_id
                            break
            except Exception:  # noqa: BLE001
                cand_prev = ""

        if engine_backend == "nonoka" and cand_prev:
            try:
                prev_snap = adapter.get_task_status(cand_prev)
                prev_state = str(prev_snap.get("state") or "")
                prev_cursor = int(prev_snap.get("last_cursor") or 0)
                if prev_state == "completed":
                    try:
                        reused_completed_doc = adapter.get_document(task_req.video_id)
                        task_id = cand_prev
                        resumed_mode = "completed"
                    except Exception:  # noqa: BLE001
                        reused_completed_doc = None
                elif prev_state == "interrupted":
                    snap_res = adapter.resume_task(cand_prev)
                    task_id = str(snap_res.get("task_id") or cand_prev)
                    cursor = prev_cursor
                    resumed_mode = "resume"
                elif prev_state in {"failed", "cancelled"}:
                    snap_res = adapter.retry_task(cand_prev)
                    task_id = str(snap_res.get("task_id") or cand_prev)
                    cursor = prev_cursor
                    resumed_mode = "retry"
                elif prev_state in {"queued", "running"}:
                    task_id = cand_prev
                    cursor = prev_cursor
                    resumed_mode = "attach"
            except (NotImplementedError, Exception):  # noqa: BLE001 - safe fallback to fresh task
                task_id = ""
                cursor = 0
                resumed_mode = ""

        if not task_id:
            snapshot = adapter.start_task(task_req)
            task_id = str(snapshot.get("task_id") or "")
            cursor = 0

        if on_task_id is not None and task_id:
            on_task_id(task_id)
        if task_id:
            self.repo.set_task_run_nonoka_id(run_id, task_id)
            with self._lock:
                self._active_ai_adapter = adapter
                self._active_ai_task_id = task_id

        if resumed_mode:
            mode_labels = {
                "resume": "检测到上次中断的 Nonoka 任务，已原地断点续跑（继承云端转写与翻译缓存）",
                "retry": "检测到上次失败的 Nonoka 任务，已原地断点重试（继承云端转写与翻译缓存）",
                "attach": "已重新接管运行中的 Nonoka 任务",
                "completed": "检测到上次 Nonoka 任务已完成，直接复用已生成字幕（跳过重复转写）",
            }
            prefix = f"{chunk_label} " if chunk_label else ""
            self.events.publish(
                "task.log",
                {
                    "video_id": video_id,
                    "stage": "ai",
                    "event": {
                        "type": "log",
                        "payload": {"message": f"{prefix}{mode_labels.get(resumed_mode, resumed_mode)}（task_id={task_id[:8]}）"},
                    },
                },
            )

        p_lo, p_hi = progress_range
        last_unit_pct = 0.0
        last_overall_pct = p_lo
        last_prog_sig: tuple[str, float, str] | None = None
        last_prog_emit = 0.0
        last_event_msg = ""
        stall_warnings: list[str] = []
        cancelled_by_user = False

        timeouts = resolve_timeout_config(self.repo)
        ai_max_sec = max(0, int(timeouts.get("ai_max_minutes", 360))) * 60
        ai_stall_sec = max(0, int(timeouts.get("ai_stall_minutes", 30))) * 60
        unit_started_mono = time.monotonic()
        last_activity_mono = unit_started_mono
        last_activity_sig: tuple[str, float, int] = ("", -1.0, cursor)
        consecutive_http_errors = 0

        while reused_completed_doc is None:
            if self._stop_event.is_set():
                if task_id:
                    try:
                        adapter.cancel_task(task_id)
                    except (NotImplementedError, Exception):  # noqa: BLE001
                        pass
                raise _WorkerShutdownInterrupt("Worker stopped while AI task was running")
            with self._lock:
                if video_id in self._cancel_requested:
                    cancelled_by_user = True
            if cancelled_by_user:
                if task_id:
                    try:
                        adapter.cancel_task(task_id)
                    except (NotImplementedError, Exception):  # noqa: BLE001
                        pass
                break

            now_loop = time.monotonic()
            if ai_max_sec > 0 and (now_loop - unit_started_mono) > max(60, ai_max_sec):
                if task_id:
                    try:
                        adapter.cancel_task(task_id)
                    except (NotImplementedError, Exception):  # noqa: BLE001
                        pass
                raise TimeoutError(f"AI 听译总耗时超过上限（{max(1, ai_max_sec // 60)} 分钟），已自动中止")
            if ai_stall_sec > 0 and (now_loop - last_activity_mono) > max(60, ai_stall_sec):
                if task_id:
                    try:
                        adapter.cancel_task(task_id)
                    except (NotImplementedError, Exception):  # noqa: BLE001
                        pass
                raise TimeoutError(
                    f"AI 听译连续 {max(1, ai_stall_sec // 60)} 分钟无进度或事件变化，已判定卡死超时"
                )

            try:
                snap = adapter.get_task_status(task_id)
                consecutive_http_errors = 0
            except NonokaSidecarError as sidecar_exc:
                if sidecar_exc.code == "http_error" and consecutive_http_errors < 5:
                    consecutive_http_errors += 1
                    time.sleep(min(5.0, self._ai_poll_interval_sec * consecutive_http_errors))
                    continue
                raise

            state = str(snap.get("state") or "")
            stage_name = str(snap.get("stage") or "")
            unit_pct, prog_msg = parse_task_progress(snap.get("progress"), last_unit_pct)
            last_unit_pct = unit_pct
            overall_pct = round(p_lo + (p_hi - p_lo) * (unit_pct / 100.0), 1)
            last_overall_pct = overall_pct
            display_line = f"{chunk_label} · {prog_msg}" if (chunk_label and prog_msg) else (chunk_label or prog_msg)
            self._set_active(video_id, f"ai:{stage_name or state}", overall_pct, display_line)

            try:
                ev_resp = adapter.get_task_events(task_id, after=cursor)
            except NonokaSidecarError:
                ev_resp = {"events": []}
            next_cursor = ev_resp.get("next_cursor")
            if isinstance(next_cursor, int):
                cursor = max(cursor, next_cursor)
            for ev in ev_resp.get("events") or []:
                cursor = max(cursor, int(ev.get("cursor") or cursor))
                ev_payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                ev_msg = str(ev_payload.get("message") or ev.get("message") or "")
                ev_code = str(ev_payload.get("code") or "").lower()
                if ev.get("type") in {"warning", "failed"} and ev_msg:
                    last_event_msg = ev_msg
                low_ev_msg = ev_msg.lower()
                if (
                    ev_code in {"moss-pro-stalled", "truncated", "output-cap"}
                    or "moss-pro-stalled" in low_ev_msg
                    or "撞了输出上限" in ev_msg
                    or "字幕可能缺失" in ev_msg
                    or "output token cap" in low_ev_msg
                ):
                    stall_warnings.append(ev_msg or ev_code)
                self.events.publish(
                    "task.log",
                    {"video_id": video_id, "stage": "ai", "event": ev},
                )
            cur_activity_sig = (stage_name, round(unit_pct, 2), cursor)
            if cur_activity_sig != last_activity_sig:
                last_activity_sig = cur_activity_sig
                last_activity_mono = time.monotonic()
            sig = (stage_name, overall_pct, display_line)
            now_mono = time.monotonic()
            if sig != last_prog_sig or (now_mono - last_prog_emit) >= 20.0:
                last_prog_sig = sig
                last_prog_emit = now_mono
                self.events.publish(
                    "task.progress",
                    {
                        "video_id": video_id,
                        "stage": "ai",
                        "substage": stage_name,
                        "progress_pct": overall_pct,
                        "line": display_line,
                    },
                )

            if state == "completed":
                break
            if state == "cancelled":
                with self._lock:
                    if video_id in self._cancel_requested:
                        cancelled_by_user = True
                if cancelled_by_user:
                    break
                err_obj = snap.get("error") or {}
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                raise RuntimeError(f"Nonoka task {state}: {err_msg or last_event_msg or 'unknown error'}")
            if state in {"failed", "interrupted"}:
                err_obj = snap.get("error") or {}
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                raise RuntimeError(f"Nonoka task {state}: {err_msg or last_event_msg or 'unknown error'}")
            time.sleep(self._ai_poll_interval_sec)

        if cancelled_by_user:
            return None, task_id, True, last_overall_pct, stall_warnings

        doc = reused_completed_doc if reused_completed_doc is not None else adapter.get_document(task_req.video_id)
        return doc, task_id, False, p_hi, stall_warnings

    def _rescue_chunk_if_needed(
        self,
        *,
        adapter: SubtitleEngineAdapter,
        video: VideoRecord,
        run_id: int,
        engine_backend: str,
        base_task_req: SubtitleTaskRequest,
        source_mp4: Path,
        chunk_dir: Path,
        chunk_label: str,
        chunk_start: float,
        chunk_end: float,
        chunk_doc: dict[str, Any],
        stall_warnings: list[str],
        base_chunk_minutes: int,
        ffmpeg_bin: str,
        ffprobe_exec: str,
        progress_range: tuple[float, float],
        manifest_path: Path | None = None,
        manifest: dict[str, Any] | None = None,
        manifest_entry: dict[str, Any] | None = None,
        doc_file: Path | None = None,
        cache_sig: str = "",
        on_task_id: Callable[[str], None] | None = None,
    ) -> tuple[dict[str, Any], str, bool, float, bool]:
        """Iteratively inspect and heal missing gaps inside a chunk (up to `MAX_RESCUE_ROUNDS` rounds).

        Handles cascaded repetition-loop stalls (e.g. a 2nd stall inside a rescue sub-chunk) without
        re-running already recovered ranges, while protecting API quota via FFmpeg audio-activity
        checks and per-gap exhaustion tracking.

        Returns `(best_doc, last_task_id, cancelled, last_pct, did_rescue)`.
        """
        chunk_dur = max(0.0, float(chunk_end) - float(chunk_start))
        p_lo, p_hi = progress_range
        cur_doc = chunk_doc
        cur_warnings = list(stall_warnings)
        last_tid = ""
        last_pct = p_lo
        any_rescued = False

        if isinstance(manifest_entry, dict):
            round_idx = int(
                manifest_entry.get("rescue_rounds")
                if manifest_entry.get("rescue_rounds") is not None
                else (1 if manifest_entry.get("rescue_attempted") else 0)
            )
            exhausted_gaps: list[list[float]] = [
                [float(g[0]), float(g[1])]
                for g in (manifest_entry.get("exhausted_gaps") or [])
                if isinstance(g, (list, tuple)) and len(g) >= 2
            ]
            rescue_tasks = manifest_entry.setdefault("rescue_tasks", {})
        else:
            round_idx = 0
            exhausted_gaps = []
            rescue_tasks = {}

        def _persist_rescue_meta() -> None:
            if isinstance(manifest_entry, dict) and manifest_path is not None and manifest is not None:
                manifest_entry["rescue_attempted"] = True
                manifest_entry["rescue_rounds"] = round_idx
                manifest_entry["exhausted_gaps"] = exhausted_gaps
                save_chunk_manifest(manifest_path, manifest)

        while round_idx < MAX_RESCUE_ROUNDS:
            qa = inspect_chunk_quality(
                cur_doc,
                chunk_dur,
                stall_warnings=cur_warnings,
                ignore_gaps=exhausted_gaps,
            )
            if qa.ok:
                break

            gap_abs_start = chunk_start + qa.gap_start
            gap_abs_end = chunk_start + qa.gap_end
            if not check_span_has_audio_activity(source_mp4, gap_abs_start, gap_abs_end, ffmpeg_bin=ffmpeg_bin):
                self.events.publish(
                    "task.log",
                    {
                        "video_id": video.id,
                        "stage": "ai",
                        "event": {
                            "type": "log",
                            "payload": {
                                "message": f"{chunk_label} 缺口区间（{gap_abs_start / 60:.1f}–{gap_abs_end / 60:.1f} 分）检测为静音，无需补跑。"
                            },
                        },
                    },
                )
                exhausted_gaps.append([round(qa.gap_start, 3), round(qa.gap_end, 3)])
                _persist_rescue_meta()
                cur_warnings = []
                continue

            subspans, keep_before_rel, keep_after_rel = plan_rescue_subspans(
                chunk_start,
                chunk_end,
                qa,
                base_chunk_minutes=base_chunk_minutes,
                media_path=source_mp4,
                ffmpeg_bin=ffmpeg_bin,
                use_silence_snap=True,
            )
            if not subspans:
                exhausted_gaps.append([round(qa.gap_start, 3), round(qa.gap_end, 3)])
                _persist_rescue_meta()
                break

            round_num = round_idx + 1
            span_desc = f"{subspans[0][0] / 60:.1f}–{subspans[-1][1] / 60:.1f} 分钟"
            self.events.publish(
                "task.log",
                {
                    "video_id": video.id,
                    "stage": "ai",
                    "event": {
                        "type": "warning",
                        "payload": {
                            "message": (
                                f"{chunk_label} 第 {round_num} 轮质检拦截：{qa.reason}。"
                                f"已保留有效段落并自动跳过卡死毒点，拆分为 {len(subspans)} 个短片补跑 {span_desc}..."
                            )
                        },
                    },
                },
            )

            rescued_parts: list[tuple[float, float, dict[str, Any]]] = []
            n_sub = len(subspans)
            for r_idx, (rs, re_) in enumerate(subspans):
                with self._lock:
                    if video.id in self._cancel_requested:
                        return cur_doc, last_tid, True, last_pct, any_rescued

                sub_label = f"{chunk_label}·补跑 R{round_num}-{r_idx + 1}/{n_sub}"
                sp_lo = round(p_lo + (p_hi - p_lo) * (r_idx / n_sub), 1)
                sp_hi = round(p_lo + (p_hi - p_lo) * ((r_idx + 1) / n_sub), 1)
                sub_key = f"r{round_idx}_{r_idx}"
                sub_media_id = make_chunk_media_id(
                    base_task_req.video_id,
                    1000 + round_idx * 100 + r_idx,
                    f"{cache_sig}|{chunk_start:.1f}:{rs:.1f}:{re_:.1f}",
                )
                sub_cache_path = chunk_dir / f"rescue_{sub_media_id}.json"
                if sub_cache_path.is_file():
                    try:
                        cached_sub = json.loads(sub_cache_path.read_text(encoding="utf-8"))
                        if inspect_chunk_quality(cached_sub, re_ - rs).seg_count > 0:
                            rescued_parts.append((rs, re_, cached_sub))
                            last_pct = sp_hi
                            continue
                    except (OSError, json.JSONDecodeError):
                        pass

                sub_dir = chunk_dir / f"rescue_r{round_idx}_{r_idx:02d}"
                self._set_active(video.id, "ai:slicing", sp_lo, f"正在切分 {sub_label}...")
                sub_media: Path | None = None
                try:
                    sub_media, sub_dur = extract_ai_chunk(
                        source_mp4,
                        sub_dir,
                        start_sec=rs,
                        end_sec=re_,
                        correction_media=base_task_req.correction_media,
                        ffmpeg_bin=ffmpeg_bin,
                        ffprobe_bin=ffprobe_exec,
                    )
                    sub_fp = ""
                    try:
                        sub_fp = compute_nonoka_fingerprint(sub_media)
                    except OSError:
                        sub_fp = ""
                    sub_req = base_task_req.model_copy(
                        update={
                            "media_path": sub_media,
                            "video_id": sub_media_id,
                            "title": f"{video.title_orig or video.video_id} [{sub_label}]",
                            "duration_sec": sub_dur,
                            "fingerprint": sub_fp,
                        }
                    )

                    def _persist_sub_tid(new_tid: str, _sk: str = sub_key) -> None:
                        nonlocal last_tid
                        last_tid = new_tid
                        rescue_tasks[_sk] = new_tid
                        if manifest_path is not None and manifest is not None:
                            save_chunk_manifest(manifest_path, manifest)
                        if on_task_id is not None:
                            on_task_id(new_tid)

                    sub_doc, sub_tid, sub_cancelled, last_pct, _sub_warns = self._execute_ai_unit(
                        adapter=adapter,
                        video_id=video.id,
                        run_id=run_id,
                        engine_backend=engine_backend,
                        task_req=sub_req,
                        prev_task_id=str(rescue_tasks.get(sub_key) or ""),
                        allow_list_lookup=False,
                        on_task_id=_persist_sub_tid,
                        progress_range=(sp_lo, sp_hi),
                        chunk_label=sub_label,
                    )
                    if sub_tid:
                        last_tid = sub_tid
                    if sub_cancelled:
                        return cur_doc, last_tid, True, last_pct, any_rescued
                    if sub_doc is not None:
                        sub_cache_path.parent.mkdir(parents=True, exist_ok=True)
                        sub_cache_path.write_text(json.dumps(sub_doc, ensure_ascii=False, indent=2), encoding="utf-8")
                        rescued_parts.append((rs, re_, sub_doc))
                finally:
                    if sub_media is not None:
                        try:
                            sub_media.unlink(missing_ok=True)
                        except OSError:
                            pass

            merged_doc = merge_rescued_chunk_document(
                cur_doc,
                rescued_parts,
                chunk_start_sec=chunk_start,
                chunk_end_sec=chunk_end,
                keep_before_rel=keep_before_rel,
                keep_after_rel=keep_after_rel,
                video_id=base_task_req.video_id,
                title=video.title_orig or video.video_id,
            )
            new_qa = inspect_chunk_quality(merged_doc, chunk_dur, ignore_gaps=exhausted_gaps)
            round_idx += 1
            if new_qa.seg_count > qa.seg_count:
                cur_doc = merged_doc
                any_rescued = True
                if doc_file is not None:
                    doc_file.parent.mkdir(parents=True, exist_ok=True)
                    doc_file.write_text(json.dumps(cur_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                # 0 new lines recovered in this gap (e.g. pure BGM/instrumental) -> never loop on it again
                exhausted_gaps.append([round(qa.gap_start, 3), round(qa.gap_end, 3)])

            _persist_rescue_meta()
            cur_warnings = []
            self.events.publish(
                "task.log",
                {
                    "video_id": video.id,
                    "stage": "ai",
                    "event": {
                        "type": "log",
                        "payload": {
                            "message": (
                                f"{chunk_label} 第 {round_num} 轮补跑完成：字幕条数 {qa.seg_count} → {new_qa.seg_count}，"
                                f"覆盖至 {new_qa.last_t1 / 60:.1f} / {chunk_dur / 60:.1f} 分钟。"
                            )
                        },
                    },
                },
            )

        return cur_doc, last_tid, False, p_hi, any_rescued

    def _run_ai_stage(self, video: VideoRecord) -> bool:
        adapter = self._get_adapter()
        detection = adapter.detect()
        if not detection.can_run_ai:
            # Gatekeeper: keep video queued until Nonoka is installed/ready/closed (throttle event floods).
            blk_key = (video.id, detection.status.value)
            now_m = time.monotonic()
            with self._lock:
                prev_m = self._last_blocked_emit.get(blk_key, 0.0)
                should_emit = (now_m - prev_m) >= 30.0
                if should_emit:
                    self._last_blocked_emit[blk_key] = now_m
            if should_emit:
                self.events.publish(
                    "worker.blocked",
                    {
                        "video_id": video.id,
                        "stage": "ai",
                        "status": detection.status.value,
                        "message": detection.message,
                    },
                )
            return False

        with self._lock:
            latest_ai = self.repo.get_video(video.id)
            if latest_ai is None or latest_ai.status == VideoStatus.SKIPPED:
                return False
            video = latest_ai
            self._active_video_id = video.id
            self._active_stage = "ai"
            self._active_progress = 0.0
            self._active_line = ""
        run = self.repo.create_task_run(video.id, "ai")
        self.repo.update_video(video.id, status=VideoStatus.PROCESSING_AI, error_msg="")
        self.events.publish("task.started", {"video_id": video.id, "stage": "ai"})

        work_dir = self._work_dir(video)
        found_source = _find_source_video(work_dir)
        if found_source is None:
            msg = f"Downloaded media file not found in {work_dir}"
            self.repo.update_video(video.id, status=VideoStatus.FAILED, error_msg=msg)
            self.repo.finish_task_run(run.id, status="failed", error_detail=msg)
            self.events.publish("task.failed", {"video_id": video.id, "stage": "ai", "error": msg})
            with self._lock:
                self._cancel_requested.discard(video.id)
            self._set_active(None, "", 0.0)
            return True
        source_mp4 = found_source

        vtuber = self.repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
        ai_cfg = self.repo.get_setting("ai", {}) or {}
        if video.nonoka_video_id and is_valid_nonoka_media_id(video.nonoka_video_id):
            nonoka_vid = video.nonoka_video_id
        else:
            nonoka_vid = generate_nonoka_media_id()

        render_raw = self.repo.get_setting("render", {}) or {}
        ffmpeg_bin = resolve_tool_executable("ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")) or "ffmpeg"
        ffprobe_cand = Path(ffmpeg_bin).with_name("ffprobe.exe") if ffmpeg_bin else None
        ffprobe_exec = (
            str(ffprobe_cand)
            if (ffprobe_cand and ffprobe_cand.is_file())
            else (resolve_tool_executable("ffprobe", self.config.tools_dir) or "ffprobe")
        )

        total_dur = float(video.duration_sec or 0.0)
        if total_dur <= 0.0:
            probed_dur, _, _ = probe_media_info(source_mp4, ffprobe_bin=ffprobe_exec)
            if probed_dur > 0:
                total_dur = probed_dur
                self.repo.update_video(video.id, duration_sec=int(round(probed_dur)))

        task_id = ""
        video_task_id_to_persist = video.nonoka_task_id or ""
        try:
            adapter.start_session()
            fp = ""
            try:
                fp = compute_nonoka_fingerprint(source_mp4)
            except OSError:
                fp = ""
            # Merge knowledge subjects across host VTuber and participating collab VTubers
            merged_subject_raw: list[str] = []
            if vtuber and vtuber.knowledge_subject:
                merged_subject_raw.append(vtuber.knowledge_subject)
            if video.collab_vtuber_ids:
                for cv_id in video.collab_vtuber_ids:
                    if vtuber and cv_id == vtuber.id:
                        continue
                    cv = self.repo.get_vtuber(cv_id)
                    if cv and cv.knowledge_subject:
                        merged_subject_raw.append(cv.knowledge_subject)
            knowledge_subjects = parse_knowledge_subjects(",".join(merged_subject_raw))
            max_speakers = _parse_optional_int(ai_cfg.get("diarization_max_speakers"), min_val=1, max_val=32)
            task_req = SubtitleTaskRequest(
                media_path=source_mp4,
                video_id=nonoka_vid,
                title=video.title_orig or video.video_id,
                duration_sec=total_dur,
                fingerprint=fp,
                target=str(ai_cfg.get("target") or "final-srt"),
                language=str(ai_cfg.get("language") or "ja"),
                device=str(ai_cfg.get("device") or "cuda"),
                gpu_tier=str(ai_cfg.get("gpu_tier") or "auto"),
                separate=bool(ai_cfg.get("separate", True)),
                diarization=str(ai_cfg.get("diarization") or "acoustics"),
                diarization_max_speakers=max_speakers,
                projection="document",
                knowledge=str(ai_cfg.get("knowledge") or ("read" if knowledge_subjects else "none")),
                knowledge_subjects=knowledge_subjects,
                transcription_engine=str(ai_cfg.get("transcription_engine") or "") or None,
                llm_model=str(ai_cfg.get("llm_model") or "").strip(),
                correction_media=str(ai_cfg.get("correction_media") or "audio"),
                correction_retrieval=str(ai_cfg.get("correction_retrieval") or "none"),
                correction_difficulty=str(ai_cfg.get("correction_difficulty") or "intermediate"),
                correction_fast=str(ai_cfg.get("correction_fast") or "auto"),
                correction_extra_style=str(ai_cfg.get("correction_extra_style") or ""),
                correction_extra_info=str(ai_cfg.get("correction_extra_info") or ""),
            )

            engine_backend = self._engine_backend()
            chunk_policy = resolve_chunk_policy(
                ai_cfg,
                engine_backend=engine_backend,
                transcription_engine=task_req.transcription_engine,
            )
            task_sig = compute_ai_task_signature(engine_backend, task_req)
            spans = plan_chunk_spans(
                total_dur,
                int(chunk_policy["chunk_minutes"]),
                media_path=source_mp4,
                ffmpeg_bin=ffmpeg_bin,
                use_silence_snap=True,
            )

            cancelled_by_user = False
            paused_between_chunks = False
            last_pct = 0.0
            doc: dict[str, Any] | None = None

            if len(spans) <= 1:
                # Standard single-pass AI execution with full Nonoka task inheritance
                can_inherit = bool(
                    engine_backend == "nonoka"
                    and (not video.nonoka_task_sig or video.nonoka_task_sig == task_sig)
                )
                prev_tid = (video.nonoka_task_id or "").strip() if can_inherit else ""

                def _persist_single_tid(new_tid: str) -> None:
                    nonlocal task_id, video_task_id_to_persist
                    task_id = new_tid
                    video_task_id_to_persist = new_tid
                    self.repo.update_video(
                        video.id,
                        nonoka_video_id=nonoka_vid,
                        nonoka_task_id=new_tid,
                        nonoka_task_sig=task_sig,
                    )

                doc, task_id, cancelled_by_user, last_pct, single_warnings = self._execute_ai_unit(
                    adapter=adapter,
                    video_id=video.id,
                    run_id=run.id,
                    engine_backend=engine_backend,
                    task_req=task_req,
                    prev_task_id=prev_tid,
                    allow_list_lookup=can_inherit and bool(video.nonoka_video_id),
                    on_task_id=_persist_single_tid,
                )
                if task_id:
                    video_task_id_to_persist = task_id
                if not cancelled_by_user and doc is not None and chunk_policy.get("mode") != "off" and total_dur >= 240.0:
                    doc, r_tid, r_cancelled, last_pct, did_rescue = self._rescue_chunk_if_needed(
                        adapter=adapter,
                        video=video,
                        run_id=run.id,
                        engine_backend=engine_backend,
                        base_task_req=task_req,
                        source_mp4=source_mp4,
                        chunk_dir=work_dir / "ai_chunks" / "single_rescue",
                        chunk_label="整片",
                        chunk_start=0.0,
                        chunk_end=total_dur,
                        chunk_doc=doc,
                        stall_warnings=single_warnings,
                        base_chunk_minutes=int(chunk_policy["chunk_minutes"] or 20),
                        ffmpeg_bin=ffmpeg_bin,
                        ffprobe_exec=ffprobe_exec,
                        progress_range=(70.0, 100.0),
                        cache_sig=task_sig,
                    )
                    # Do NOT overwrite video_task_id_to_persist with a short rescue sub-chunk task ID
                    if r_tid and not task_id:
                        task_id = r_tid
                    if r_cancelled:
                        cancelled_by_user = True
                    elif did_rescue and engine_backend == "nonoka" and detection.data_dir and is_valid_nonoka_media_id(nonoka_vid):
                        try:
                            write_nonoka_document(
                                nonoka_data_dir=Path(detection.data_dir),
                                media_id=nonoka_vid,
                                document=doc,
                            )
                        except Exception:  # noqa: BLE001
                            pass
            else:
                # Cross-engine adaptive chunked AI execution with per-chunk checkpoint cache
                # Chunk-level task IDs live in manifest.json; never overwrite whole-video nonoka_task_id.
                video_task_id_to_persist = ""
                n_chunks = len(spans)
                chunks_root = work_dir / "ai_chunks"
                manifest_path = chunks_root / "manifest.json"
                manifest_sig = hashlib.sha256(
                    f"{task_sig}|{chunk_policy['chunk_minutes']}|{task_req.correction_media}|{round(total_dur, 1)}".encode("utf-8")
                ).hexdigest()[:16]

                manifest = load_chunk_manifest(manifest_path)
                manifest_fp_mismatch = bool(
                    manifest
                    and fp
                    and manifest.get("source_fingerprint")
                    and manifest.get("source_fingerprint") != fp
                )
                manifest_mode_mismatch = bool(
                    manifest
                    and manifest.get("chunk_mode")
                    and manifest.get("chunk_mode") != chunk_policy.get("mode")
                )
                if (
                    manifest is None
                    or manifest.get("sig") != manifest_sig
                    or manifest_fp_mismatch
                    or manifest_mode_mismatch
                    or not isinstance(manifest.get("chunks"), list)
                    or len(manifest["chunks"]) != n_chunks
                ):
                    if chunks_root.is_dir():
                        for stale_rescue in chunks_root.rglob("rescue_*.json"):
                            try:
                                stale_rescue.unlink(missing_ok=True)
                            except OSError:
                                pass
                    manifest = {
                        "sig": manifest_sig,
                        "source_fingerprint": fp,
                        "chunk_mode": str(chunk_policy.get("mode") or "auto"),
                        "engine_key": chunk_policy["engine_key"],
                        "chunk_minutes": chunk_policy["chunk_minutes"],
                        "total_duration_sec": round(total_dur, 3),
                        "chunks": [
                            {
                                "index": idx,
                                "media_id": make_chunk_media_id(nonoka_vid, idx, manifest_sig),
                                "start_sec": round(a, 3),
                                "end_sec": round(b, 3),
                                "nonoka_task_id": "",
                                "status": "pending",
                                "doc_file": f"chunk_{idx:03d}/document.json",
                            }
                            for idx, (a, b) in enumerate(spans)
                        ],
                    }
                    save_chunk_manifest(manifest_path, manifest)

                self.repo.update_video(
                    video.id,
                    nonoka_video_id=nonoka_vid,
                    nonoka_task_sig=task_sig,
                )
                self.events.publish(
                    "task.log",
                    {
                        "video_id": video.id,
                        "stage": "ai",
                        "event": {
                            "type": "log",
                            "payload": {
                                "message": (
                                    f"已启用自动分段听译（引擎={chunk_policy['engine_key']}，单段上限={chunk_policy['chunk_minutes']}分钟）："
                                    f"共 {n_chunks} 段（总时长 {total_dur / 60.0:.1f} 分钟），每段独立缓存断点。"
                                )
                            },
                        },
                    },
                )

                stitched_inputs: list[tuple[float, float, dict[str, Any]]] = []
                for idx, entry in enumerate(manifest["chunks"]):
                    with self._lock:
                        if video.id in self._cancel_requested:
                            cancelled_by_user = True
                    if cancelled_by_user:
                        break
                    if self._stop_event.is_set():
                        raise _WorkerShutdownInterrupt("Worker stopped between AI chunks")
                    if self._paused.is_set():
                        paused_between_chunks = True
                        break

                    chunk_label = f"分片 {idx + 1}/{n_chunks}"
                    p_lo = round((idx / n_chunks) * 100.0, 1)
                    p_hi = round(((idx + 1) / n_chunks) * 100.0, 1)
                    doc_file = chunks_root / str(entry["doc_file"])

                    chunk_dir = chunks_root / f"chunk_{idx:03d}"
                    c_start = float(entry["start_sec"])
                    c_end = float(entry["end_sec"])

                    cached_chunk_doc: dict[str, Any] | None = None
                    if entry.get("status") == "completed" and doc_file.is_file():
                        try:
                            loaded_c = json.loads(doc_file.read_text(encoding="utf-8"))
                            if isinstance(loaded_c, dict):
                                cached_chunk_doc = loaded_c
                            else:
                                entry["status"] = "pending"
                        except (OSError, json.JSONDecodeError):
                            entry["status"] = "pending"

                    if cached_chunk_doc is not None:
                        existing_rounds = int(
                            entry.get("rescue_rounds")
                            if entry.get("rescue_rounds") is not None
                            else (1 if entry.get("rescue_attempted") else 0)
                        )
                        existing_ignored = [
                            [float(g[0]), float(g[1])]
                            for g in (entry.get("exhausted_gaps") or [])
                            if isinstance(g, (list, tuple)) and len(g) >= 2
                        ]
                        cached_qa = inspect_chunk_quality(
                            cached_chunk_doc,
                            c_end - c_start,
                            ignore_gaps=existing_ignored,
                        )
                        if not cached_qa.ok and existing_rounds < MAX_RESCUE_ROUNDS:
                            repaired_doc, r_tid, r_cancelled, last_pct, did_rescue = self._rescue_chunk_if_needed(
                                adapter=adapter,
                                video=video,
                                run_id=run.id,
                                engine_backend=engine_backend,
                                base_task_req=task_req.model_copy(update={"video_id": str(entry["media_id"])}),
                                source_mp4=source_mp4,
                                chunk_dir=chunk_dir,
                                chunk_label=chunk_label,
                                chunk_start=c_start,
                                chunk_end=c_end,
                                chunk_doc=cached_chunk_doc,
                                stall_warnings=[],
                                base_chunk_minutes=int(chunk_policy["chunk_minutes"] or 20),
                                ffmpeg_bin=ffmpeg_bin,
                                ffprobe_exec=ffprobe_exec,
                                progress_range=(p_lo, p_hi),
                                manifest_path=manifest_path,
                                manifest=manifest,
                                manifest_entry=entry,
                                doc_file=doc_file,
                            )
                            if r_tid:
                                task_id = r_tid
                            if r_cancelled:
                                cancelled_by_user = True
                                break
                            if did_rescue:
                                doc_file.write_text(
                                    json.dumps(repaired_doc, ensure_ascii=False, indent=2),
                                    encoding="utf-8",
                                )
                                cached_chunk_doc = repaired_doc
                            stitched_inputs.append((c_start, c_end, cached_chunk_doc))
                            last_pct = p_hi
                            continue

                        stitched_inputs.append((c_start, c_end, cached_chunk_doc))
                        last_pct = p_hi
                        self._set_active(video.id, "ai:cached", p_hi, f"{chunk_label} 已命中缓存（跳过）")
                        self.events.publish(
                            "task.log",
                            {
                                "video_id": video.id,
                                "stage": "ai",
                                "event": {
                                    "type": "log",
                                    "payload": {"message": f"{chunk_label} 已存在完整缓存，自动跳过（不重复消耗额度）"},
                                },
                            },
                        )
                        self.events.publish(
                            "task.progress",
                            {
                                "video_id": video.id,
                                "stage": "ai",
                                "substage": "cached",
                                "progress_pct": p_hi,
                                "line": f"{chunk_label} 已命中缓存",
                            },
                        )
                        continue

                    self._set_active(video.id, "ai:slicing", p_lo, f"正在切分 {chunk_label}...")
                    chunk_media: Path | None = None
                    try:
                        chunk_media, actual_dur = extract_ai_chunk(
                            source_mp4,
                            chunk_dir,
                            start_sec=c_start,
                            end_sec=c_end,
                            correction_media=task_req.correction_media,
                            ffmpeg_bin=ffmpeg_bin,
                            ffprobe_bin=ffprobe_exec,
                        )
                        chunk_fp = ""
                        try:
                            chunk_fp = compute_nonoka_fingerprint(chunk_media)
                        except OSError:
                            chunk_fp = ""

                        chunk_req = task_req.model_copy(
                            update={
                                "media_path": chunk_media,
                                "video_id": str(entry["media_id"]),
                                "title": f"{video.title_orig or video.video_id} [{chunk_label}]",
                                "duration_sec": actual_dur,
                                "fingerprint": chunk_fp,
                            }
                        )

                        def _persist_chunk_tid(new_tid: str, _entry: dict[str, Any] = entry) -> None:
                            nonlocal task_id
                            task_id = new_tid
                            _entry["nonoka_task_id"] = new_tid
                            save_chunk_manifest(manifest_path, manifest)

                        chunk_doc, chunk_tid, chunk_cancelled, last_pct, chunk_warnings = self._execute_ai_unit(
                            adapter=adapter,
                            video_id=video.id,
                            run_id=run.id,
                            engine_backend=engine_backend,
                            task_req=chunk_req,
                            prev_task_id=str(entry.get("nonoka_task_id") or ""),
                            allow_list_lookup=False,
                            on_task_id=_persist_chunk_tid,
                            progress_range=(p_lo, p_hi),
                            chunk_label=chunk_label,
                        )
                        if chunk_tid:
                            task_id = chunk_tid
                        if chunk_cancelled:
                            cancelled_by_user = True
                            break
                        if chunk_doc is None:
                            raise RuntimeError(f"{chunk_label} 未返回有效字幕文档")

                        # Persist base chunk transcript immediately BEFORE running gap rescue so an
                        # interrupted rescue never loses an already-paid base chunk result.
                        doc_file.parent.mkdir(parents=True, exist_ok=True)
                        doc_file.write_text(json.dumps(chunk_doc, ensure_ascii=False, indent=2), encoding="utf-8")
                        entry["status"] = "completed"
                        save_chunk_manifest(manifest_path, manifest)

                        chunk_doc, r_tid, r_cancelled, last_pct, _did_rescue = self._rescue_chunk_if_needed(
                            adapter=adapter,
                            video=video,
                            run_id=run.id,
                            engine_backend=engine_backend,
                            base_task_req=chunk_req,
                            source_mp4=source_mp4,
                            chunk_dir=chunk_dir,
                            chunk_label=chunk_label,
                            chunk_start=c_start,
                            chunk_end=c_end,
                            chunk_doc=chunk_doc,
                            stall_warnings=chunk_warnings,
                            base_chunk_minutes=int(chunk_policy["chunk_minutes"] or 20),
                            ffmpeg_bin=ffmpeg_bin,
                            ffprobe_exec=ffprobe_exec,
                            progress_range=(p_lo, p_hi),
                            manifest_path=manifest_path,
                            manifest=manifest,
                            manifest_entry=entry,
                            doc_file=doc_file,
                        )
                        if r_tid:
                            task_id = r_tid
                        if r_cancelled:
                            cancelled_by_user = True
                            break

                        doc_file.write_text(json.dumps(chunk_doc, ensure_ascii=False, indent=2), encoding="utf-8")
                        save_chunk_manifest(manifest_path, manifest)
                        stitched_inputs.append((c_start, c_end, chunk_doc))
                    finally:
                        if chunk_media is not None:
                            try:
                                chunk_media.unlink(missing_ok=True)
                            except OSError:
                                pass

                if not cancelled_by_user and not paused_between_chunks:
                    doc = stitch_chunk_documents(
                        stitched_inputs,
                        video_id=nonoka_vid,
                        title=video.title_orig or video.video_id,
                        preserve_chunk_main_tracks=True,
                    )
                    if engine_backend == "nonoka" and detection.data_dir and is_valid_nonoka_media_id(nonoka_vid):
                        try:
                            write_nonoka_document(
                                nonoka_data_dir=Path(detection.data_dir),
                                media_id=nonoka_vid,
                                document=doc,
                            )
                        except Exception as exc:  # noqa: BLE001 - local cache still drives Stage 3
                            self.events.publish(
                                "task.log",
                                {
                                    "video_id": video.id,
                                    "stage": "ai",
                                    "event": {
                                        "type": "warning",
                                        "payload": {"message": f"合并文档写回 Nonoka 目录失败（不影响本地压制）：{exc}"},
                                    },
                                },
                            )

            if paused_between_chunks:
                self.repo.update_video(
                    video.id,
                    nonoka_video_id=nonoka_vid,
                    nonoka_task_id=video_task_id_to_persist,
                    nonoka_task_sig=task_sig,
                    status=VideoStatus.QUEUED_AI,
                    next_retry_at="",
                    error_msg="",
                )
                self.repo.finish_task_run(
                    run.id,
                    status="paused",
                    progress_pct=last_pct,
                    nonoka_task_id=task_id or None,
                    error_detail="队列已暂停（已完成分片缓存已保留，恢复后自动续跑）",
                )
                self.events.publish(
                    "task.paused",
                    {
                        "video_id": video.id,
                        "stage": "ai",
                        "progress_pct": last_pct,
                        "message": "AI 分片听译已在分片间隙暂停（恢复队列后将自动复用已完成分片续跑）",
                    },
                )
                return True

            if cancelled_by_user:
                self.repo.update_video(
                    video.id,
                    nonoka_video_id=nonoka_vid,
                    nonoka_task_id=video_task_id_to_persist,
                    nonoka_task_sig=task_sig,
                    status=VideoStatus.SKIPPED,
                    next_retry_at="",
                    error_msg="已由用户取消",
                )
                self.repo.finish_task_run(
                    run.id,
                    status="cancelled",
                    progress_pct=last_pct,
                    nonoka_task_id=task_id or None,
                    error_detail="Cancelled by user",
                )
                self.events.publish("task.cancelled", {"video_id": video.id, "stage": "ai", "nonoka_task_id": task_id})
                return True

            if doc is None:
                raise RuntimeError("AI 听译未返回有效字幕文档")

            (work_dir / "nonoka_document.json").write_text(
                json.dumps(doc, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.repo.update_video(
                video.id,
                nonoka_video_id=nonoka_vid,
                nonoka_task_id=video_task_id_to_persist,
                nonoka_task_sig=task_sig,
                status=VideoStatus.COLORING_ASS,
                retry_count=0,
                next_retry_at="",
                error_msg="",
            )
            self.repo.finish_task_run(run.id, status="completed", progress_pct=100.0, nonoka_task_id=task_id)
            self.events.publish(
                "task.completed",
                {"video_id": video.id, "stage": "ai", "nonoka_task_id": task_id, "chunks": len(spans)},
            )
            return True
        except _WorkerShutdownInterrupt:
            self.repo.update_video(
                video.id,
                nonoka_video_id=nonoka_vid,
                nonoka_task_id=video_task_id_to_persist,
                nonoka_task_sig=task_sig,
                status=VideoStatus.QUEUED_AI,
                next_retry_at="",
                error_msg="",
            )
            self.repo.finish_task_run(
                run.id,
                status="interrupted",
                progress_pct=0.0,
                nonoka_task_id=task_id or None,
                error_detail="Worker stopped while AI task was running",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._handle_stage_failure(video, run.id, "ai", exc, nonoka_task_id=task_id or None)
            return True
        finally:
            with self._lock:
                self._cancel_requested.discard(video.id)
            adapter.stop_session()
            self._set_active(None, "", 0.0)

    # ------------------------------------------------------------------
    # Stage 3: Multi-Speaker Colorization & ASS/SRT Export
    # ------------------------------------------------------------------
    def _run_colorize(self, video: VideoRecord) -> bool:
        self._set_active(video.id, "colorize", 0.0)
        run = self.repo.create_task_run(video.id, "colorize")
        work_dir = self._work_dir(video)
        vtuber: VtuberRecord | None = self.repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None

        adapter = self._get_adapter()
        session_started = False
        try:
            recolor_mode = read_recolor_request(work_dir)
            det = adapter.detect()
            sync_state = load_render_sync_state(work_dir) or {}
            prev_auto_hash = str(sync_state.get("auto_written_doc_hash") or "")
            prev_rendered_hash = str(sync_state.get("doc_hash") or "")
            cached_doc_path = work_dir / "nonoka_document.json"

            # Read live Nonoka document (prefer RPC if running safely, else direct read-only disk file)
            live_nonoka_doc: dict[str, Any] | None = None
            if video.nonoka_video_id and det.can_run_ai:
                try:
                    adapter.start_session()
                    session_started = True
                    cand_doc = adapter.get_document(video.nonoka_video_id)
                    if cand_doc and (cand_doc.get("subtitles") or cand_doc.get("tracks")):
                        live_nonoka_doc = cand_doc
                except Exception:  # noqa: BLE001
                    live_nonoka_doc = None
            if live_nonoka_doc is None and video.nonoka_video_id and det.data_dir:
                disk_doc = read_nonoka_disk_document(det.data_dir, video.nonoka_video_id)
                if disk_doc and (disk_doc.get("subtitles") or disk_doc.get("tracks")):
                    live_nonoka_doc = disk_doc

            live_doc_hash = compute_document_hash(live_nonoka_doc) if live_nonoka_doc is not None else ""
            baseline_hash = prev_auto_hash or prev_rendered_hash
            user_edited_nonoka = bool(
                live_nonoka_doc is not None
                and baseline_hash
                and live_doc_hash
                and live_doc_hash != baseline_hash
            )
            preserve_nonoka_doc = bool(
                live_nonoka_doc is not None
                and (recolor_mode == "sync_nonoka" or (recolor_mode == "auto" and user_edited_nonoka))
            )

            # Helper: reconstruct raw chunk-stitched doc so recolor can rerun voiceprint clustering cleanly
            def _load_stitched_chunks_doc() -> dict[str, Any] | None:
                chunks_dir = work_dir / "ai_chunks"
                manifest = load_chunk_manifest(chunks_dir / "manifest.json")
                if not manifest or not manifest.get("chunks"):
                    return None
                parts: list[tuple[float, float, dict[str, Any]]] = []
                for entry in manifest["chunks"]:
                    if entry.get("status") != "completed":
                        return None
                    c_idx = int(entry["index"])
                    c_file = chunks_dir / f"chunk_{c_idx:03d}" / "document.json"
                    if not c_file.is_file():
                        return None
                    try:
                        c_doc = json.loads(c_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        return None
                    parts.append((float(entry["start_sec"]), float(entry["end_sec"]), c_doc))
                if not parts:
                    return None
                return stitch_chunk_documents(
                    parts,
                    video_id=video.nonoka_video_id or generate_nonoka_media_id(),
                    title=video.title_orig or video.video_id,
                    preserve_chunk_main_tracks=True,
                )

            doc: dict[str, Any] | None = None
            if preserve_nonoka_doc:
                doc = live_nonoka_doc
            elif recolor_mode in {"auto", "force_recolor"}:
                doc = _load_stitched_chunks_doc()
                if doc is None and live_nonoka_doc is not None:
                    doc = live_nonoka_doc
            if doc is None and cached_doc_path.is_file():
                doc = json.loads(cached_doc_path.read_text(encoding="utf-8"))
            if doc is None:
                raise FileNotFoundError("Subtitle EditDocument not found in Nonoka or local cache")

            style_raw = self.repo.get_setting("subtitle_style", {}) or {}
            try:
                profile = StyleProfile.model_validate(style_raw) if isinstance(style_raw, dict) and style_raw else StyleProfile()
            except Exception as style_exc:  # noqa: BLE001 - corrupt user style falls back to safe default
                profile = StyleProfile()
                self.events.publish(
                    "task.log",
                    {
                        "video_id": video.id,
                        "stage": "colorize",
                        "event": {
                            "type": "warning",
                            "payload": {"message": f"字幕样式配置存在异常，已自动回退为默认样式：{style_exc}"},
                        },
                    },
                )

            if preserve_nonoka_doc:
                # Preserve user's exact Nonoka subtitle edits, speaker tracks & styles verbatim
                colored = doc
                auto_written_doc_hash = prev_auto_hash
                auto_written_doc_rev = sync_state.get("auto_written_doc_rev")
                self.events.publish(
                    "task.log",
                    {
                        "video_id": video.id,
                        "stage": "colorize",
                        "event": {
                            "type": "log",
                            "payload": {"message": "已保留你在 Nonoka Sub X 中编辑的字幕与样式，正在同步压制。"},
                        },
                    },
                )
            else:
                # Optional Phase 4 multi-VTB voiceprint matching + cross-chunk track clustering
                track_speaker_colors: dict[str, tuple[str, str]] = {}
                track_embeddings: dict[str, list[float]] = {}
                vp_rows = self.repo.load_voiceprint_rows()
                has_chunk_tracks = any(
                    bool(t.get("_chunk_main")) or bool(re.match(r"^c\d+_", str(t.get("id") or "")))
                    for t in (doc.get("tracks") or [])
                )
                if (vp_rows or has_chunk_tracks) and doc.get("tracks"):
                    source_mp4 = _find_source_video(work_dir) or (work_dir / "source.mp4")
                    bank: list[VoiceprintEntry] = []
                    for row in vp_rows:
                        try:
                            emb = unpack_embedding(row["embedding_blob"])
                            bank.append(
                                VoiceprintEntry(
                                    vtuber_id=row["vtuber_id"],
                                    vtuber_name=row["vtuber_name"],
                                    vtuber_aliases=str(row.get("vtuber_aliases") or ""),
                                    primary_color=row["primary_color"],
                                    embedding=emb,
                                )
                            )
                        except Exception:  # noqa: BLE001 - skip corrupted voiceprint rows cleanly
                            continue
                    info = load_info_json(work_dir / "source.info.json")
                    hint_text = f"{video.title_orig} {info.get('title', '')} {video.desc_orig} {info.get('description', '')}"
                    active_collab_ids: list[int] | None = video.collab_vtuber_ids
                    if active_collab_ids is None:
                        detected_ids = detect_collab_vtubers(
                            hint_text,
                            self.repo.list_vtubers(),
                            host_vtuber_id=video.vtuber_id,
                        )
                        if len(detected_ids) >= 2:
                            active_collab_ids = detected_ids
                            self.repo.update_video(video.id, collab_vtuber_ids=detected_ids)
                    if active_collab_ids is not None:
                        allowed_set = set(active_collab_ids)
                        if video.vtuber_id is not None and active_collab_ids:
                            allowed_set.add(video.vtuber_id)
                        bank = [e for e in bank if e.vtuber_id in allowed_set]
                    render_raw = self.repo.get_setting("render", {}) or {}
                    vp_ffmpeg = resolve_tool_executable(
                        "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
                    ) or "ffmpeg"
                    try:
                        track_speaker_colors, track_embeddings = resolve_collab_track_identities(
                            document=doc,
                            media_path=source_mp4,
                            voiceprint_bank=bank,
                            detection=det,
                            mentioned_text=hint_text,
                            adapter=adapter if session_started else None,
                            embedding_extractor=self._embedding_extractor,
                            ffmpeg_bin=vp_ffmpeg,
                        )
                    except Exception as vp_exc:  # noqa: BLE001 - degrade gracefully to default speaker colors
                        track_speaker_colors, track_embeddings = {}, {}
                        self.events.publish(
                            "task.log",
                            {
                                "video_id": video.id,
                                "stage": "colorize",
                                "event": {
                                    "type": "warning",
                                    "payload": {"message": f"声纹匹配遇到异常，已降级为默认分色继续压制：{vp_exc}"},
                                },
                            },
                        )

                doc, track_speaker_colors = consolidate_chunk_tracks(
                    doc,
                    track_speaker_colors=track_speaker_colors,
                    host_vtuber_name=vtuber.name if vtuber else "",
                    track_embeddings=track_embeddings or None,
                )

                colored = colorize_document(
                    doc,
                    main_speaker_name=vtuber.name if vtuber else "主说话人",
                    primary_color=vtuber.primary_color if vtuber else "#FF7EB6",
                    secondary_color=vtuber.secondary_color if vtuber else "#6B7280",
                    track_speaker_colors=track_speaker_colors or None,
                    profile=profile,
                    show_source_lane=None if profile.ja is not None else bool(style_raw.get("show_source_lane", True)),
                )

                # Write colorized document back to Nonoka & register in Nonoka's Home Library (`library.json`)
                saved_via_rpc = False
                if session_started and video.nonoka_video_id:
                    try:
                        colored = adapter.save_document(video.nonoka_video_id, colored)
                        saved_via_rpc = True
                    except Exception:  # noqa: BLE001 - fall back to atomic disk write below
                        saved_via_rpc = False

                if self._engine_backend() == "nonoka" and video.nonoka_video_id and is_valid_nonoka_media_id(video.nonoka_video_id):
                    if not saved_via_rpc and det.data_dir:
                        try:
                            write_nonoka_document(
                                nonoka_data_dir=Path(det.data_dir),
                                media_id=video.nonoka_video_id,
                                document=colored,
                            )
                            disk_after = read_nonoka_disk_document(det.data_dir, video.nonoka_video_id)
                            if disk_after is not None:
                                colored = disk_after
                        except Exception:  # noqa: BLE001
                            pass
                auto_written_doc_hash = compute_document_hash(colored)
                auto_written_doc_rev = int(colored["rev"]) if colored.get("rev") is not None else None

            if (
                self._engine_backend() == "nonoka"
                and video.nonoka_video_id
                and is_valid_nonoka_media_id(video.nonoka_video_id)
                and not (det.desktop_running and preserve_nonoka_doc)
            ):
                source_mp4 = _find_source_video(work_dir) or (work_dir / "source.mp4")
                thumb_src = _find_source_thumb(work_dir)
                if det.data_dir and source_mp4.is_file():
                    try:
                        render_raw = self.repo.get_setting("render", {}) or {}
                        ffprobe_bin = resolve_tool_executable(
                            "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
                        )
                        ffprobe_cand = Path(ffprobe_bin).with_name("ffprobe.exe") if ffprobe_bin else None
                        ffprobe_exec = (
                            str(ffprobe_cand)
                            if (ffprobe_cand and ffprobe_cand.is_file())
                            else (resolve_tool_executable("ffprobe", self.config.tools_dir) or "ffprobe")
                        )
                        register_in_nonoka_library(
                            nonoka_data_dir=Path(det.data_dir),
                            media_path=source_mp4,
                            media_id=video.nonoka_video_id,
                            title=video.title_zh or video.title_orig or video.video_id,
                            duration_sec=float(video.duration_sec or 0),
                            thumbnail_source=thumb_src,
                            ffprobe_bin=ffprobe_exec,
                        )
                    except Exception:  # noqa: BLE001 - non-fatal library sync
                        pass

            # Keep local cache in original source-media coordinates (matching Nonoka)
            work_dir.mkdir(parents=True, exist_ok=True)
            cached_doc_path.write_text(json.dumps(colored, ensure_ascii=False, indent=2), encoding="utf-8")

            # Read non-destructive video cuts from Nonoka library.json (NEVER written back to document.json!)
            source_dur = float(video.duration_sec or 0.0)
            video_edit_pieces: list[tuple[float, float]] = []
            if self._engine_backend() == "nonoka" and video.nonoka_video_id and det.data_dir:
                video_edit_pieces = read_nonoka_video_edit_pieces(
                    det.data_dir,
                    video.nonoka_video_id,
                    duration_sec=source_dur,
                )

            export_doc = remap_document_for_pieces(colored, video_edit_pieces) if video_edit_pieces else colored
            eff_dur = pieces_duration(video_edit_pieces) if video_edit_pieces else source_dur

            if video_edit_pieces:
                self.events.publish(
                    "task.log",
                    {
                        "video_id": video.id,
                        "stage": "colorize",
                        "event": {
                            "type": "log",
                            "payload": {
                                "message": f"检测到 Nonoka 视频剪辑：{len(video_edit_pieces)} 段，剪辑后时长 {eff_dur / 60:.1f} 分钟，已同步重映射字幕导出时间轴。"
                            },
                        },
                    },
                )

            ass_text = render_document_to_ass(
                export_doc,
                title=video.title_orig or video.video_id,
                profile=profile,
                preserve_override_tags=preserve_nonoka_doc,
            )
            (work_dir / "final.ass").write_text(ass_text, encoding="utf-8-sig")

            srt_text = render_document_to_srt(export_doc, bilingual=True)
            (work_dir / "final.srt").write_text(srt_text, encoding="utf-8")

            samples = sample_subtitle_lines(export_doc, max_samples=8)
            (work_dir / "samples.json").write_text(json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8")

            plan = {
                "doc_rev": int(colored["rev"]) if colored.get("rev") is not None else None,
                "doc_hash": compute_document_hash(colored),
                "auto_written_doc_hash": auto_written_doc_hash,
                "auto_written_doc_rev": auto_written_doc_rev,
                "video_edit_pieces": pieces_to_dicts(video_edit_pieces),
                "video_edit_hash": compute_pieces_hash(video_edit_pieces),
                "effective_duration_sec": round(eff_dur, 3),
                "source_duration_sec": round(source_dur, 3),
                "preserved_nonoka_edits": preserve_nonoka_doc,
            }
            save_render_plan(work_dir, plan)

            # Long-video routing: check effective (post-cut) duration; allow explicit manual recolor/sync to burn MP4.
            check_dur = eff_dur if eff_dur > 0 else float(video.duration_sec or 0)
            subtitle_only = bool(
                recolor_mode == "auto"
                and vtuber
                and check_dur > 0
                and check_dur > vtuber.max_auto_duration_sec
                and vtuber.long_video_policy == "subtitle_only"
            )
            if subtitle_only:
                save_render_sync_state(
                    work_dir,
                    {
                        **plan,
                        "rendered_at": utc_now_iso(),
                        "output_mtime": 0.0,
                    },
                )
            with self._lock:
                user_cancelled_colorize = video.id in self._cancel_requested
            if user_cancelled_colorize:
                clear_recolor_request(work_dir)
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.SKIPPED,
                    next_retry_at="",
                    error_msg="已由用户取消",
                )
                self.repo.finish_task_run(run.id, status="cancelled", error_detail="已由用户取消")
                self.events.publish("task.cancelled", {"video_id": video.id, "stage": "colorize"})
                return True
            if self._stop_event.is_set():
                self.repo.finish_task_run(
                    run.id,
                    status="interrupted",
                    progress_pct=0.0,
                    error_detail="Worker stopped during colorize",
                )
                return True

            clear_recolor_request(work_dir)
            next_status = VideoStatus.POST_PROCESSING if subtitle_only else VideoStatus.RENDERING
            self.repo.update_video(video.id, status=next_status, retry_count=0, next_retry_at="", error_msg="")
            self.repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            self.events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "colorize",
                    "subtitle_only": subtitle_only,
                    "cut_pieces": len(video_edit_pieces),
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._handle_stage_failure(video, run.id, "colorize", exc)
            return True
        finally:
            with self._lock:
                self._cancel_requested.discard(video.id)
            if session_started:
                adapter.stop_session()
            self._set_active(None, "", 0.0)

    # ------------------------------------------------------------------
    # Stage 4: FFmpeg Hard-Subtitle Render
    # ------------------------------------------------------------------
    def _run_render(self, video: VideoRecord) -> bool:
        self._set_active(video.id, "render", 0.0)
        run = self.repo.create_task_run(video.id, "render")
        self.events.publish("task.started", {"video_id": video.id, "stage": "render"})
        work_dir = self._work_dir(video)

        source_mp4 = _find_source_video(work_dir) or (work_dir / "source.mp4")

        ass_path = work_dir / "final.ass"
        output_mp4 = work_dir / "output.mp4"
        renderer = self._get_renderer()
        stage_cancel = threading.Event()
        with self._lock:
            self._active_stage_cancel = stage_cancel
            if video.id in self._cancel_requested or self._stop_event.is_set():
                stage_cancel.set()
        try:
            def _progress(pct: float, line: str) -> None:
                self._set_active(video.id, "render", pct, line)
                self.events.publish(
                    "task.progress",
                    {"video_id": video.id, "stage": "render", "progress_pct": pct, "line": line},
                )

            plan = load_render_plan(work_dir) or {}
            raw_pieces = plan.get("video_edit_pieces") or []
            render_pieces = [
                (float(p["t0"]), float(p["t1"]))
                for p in raw_pieces
                if isinstance(p, dict) and float(p.get("t1", 0)) > float(p.get("t0", 0))
            ]
            eff_dur = float(plan.get("effective_duration_sec") or video.duration_sec or 0)
            render_raw = self.repo.get_setting("render", {}) or {}
            ffmpeg_bin_res = resolve_tool_executable(
                "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
            )
            ffprobe_cand = Path(ffmpeg_bin_res).with_name("ffprobe.exe") if ffmpeg_bin_res else None
            ffprobe_exec = (
                str(ffprobe_cand)
                if (ffprobe_cand and ffprobe_cand.is_file())
                else (resolve_tool_executable("ffprobe", self.config.tools_dir) or "ffprobe")
            )

            # Pre-render disk space preflight check (auto-reclaim expired cache first if tight)
            try:
                src_size = source_mp4.stat().st_size if source_mp4.is_file() else 0
                probed_h = 1080
                if source_mp4.is_file():
                    p_dur, _p_w, p_h = probe_media_info(source_mp4, ffprobe_bin=ffprobe_exec)
                    if eff_dur <= 0 and p_dur > 0:
                        eff_dur = p_dur
                    if p_h > 0:
                        probed_h = p_h
                if eff_dur > 0:
                    est = estimate_output_size(
                        duration_sec=eff_dur,
                        source_height=probed_h,
                        scale_height=int(render_raw.get("scale_height") or 0),
                        fps=60.0 if probed_h >= 1080 else 30.0,
                        crf=int(render_raw.get("crf") or 21),
                        prefer_nvenc=bool(render_raw.get("prefer_nvenc", True)),
                        preset=str(render_raw.get("preset") or "medium"),
                        audio_bitrate=str(render_raw.get("audio_bitrate") or "192k"),
                        max_bitrate_kbps=max(0, int(render_raw.get("max_bitrate_kbps") or 0)),
                        source_size_bytes=src_size,
                    )
                    est_bytes = int(est.get("estimated_bytes") or 0)
                    required_bytes = max(256 * 1024 * 1024, int(est_bytes * 1.25))
                else:
                    required_bytes = max(256 * 1024 * 1024, int(src_size * 1.25))
                target_dir = work_dir if work_dir.is_dir() else self.config.videos_dir
                free_bytes = shutil.disk_usage(target_dir).free
                if free_bytes < required_bytes:
                    try:
                        report = DiskCleaner(self.repo, self.config.videos_dir).run_policy()
                        if report.freed_bytes > 0:
                            self.events.publish("storage.cleaned", report.model_dump())
                    except Exception:  # noqa: BLE001
                        pass
                    free_bytes = shutil.disk_usage(target_dir).free
                if free_bytes < required_bytes:
                    free_gb = free_bytes / (1024**3)
                    req_gb = required_bytes / (1024**3)
                    raise RuntimeError(
                        f"磁盘剩余空间不足（当前可用 {free_gb:.2f} GB，预计压制需要约 {req_gb:.2f} GB），"
                        "已阻止压制以防磁盘写满；请前往「存储清理」释放空间后再重试。"
                    )
            except RuntimeError:
                raise
            except OSError:
                pass

            render_kwargs: dict[str, Any] = {
                "duration_sec": eff_dur,
                "on_progress": _progress,
            }
            sig_params = inspect.signature(renderer.render).parameters
            if "cancel_event" in sig_params:
                render_kwargs["cancel_event"] = stage_cancel
            if render_pieces and "pieces" in sig_params:
                render_kwargs["pieces"] = render_pieces
                if "has_audio" in sig_params:
                    render_kwargs["has_audio"] = probe_has_audio(source_mp4, ffprobe_exec)

            res = renderer.render(source_mp4, ass_path, output_mp4, **render_kwargs)
            try:
                out_mtime = output_mp4.stat().st_mtime if output_mp4.is_file() else 0.0
            except OSError:
                out_mtime = 0.0
            if plan:
                save_render_sync_state(
                    work_dir,
                    {
                        **plan,
                        "rendered_at": utc_now_iso(),
                        "output_mtime": out_mtime,
                    },
                )
            self.repo.update_video(video.id, status=VideoStatus.POST_PROCESSING, retry_count=0, next_retry_at="", error_msg="")
            self.repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            self.events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "render",
                    "encoder": res.encoder_used,
                    "size_bytes": res.size_bytes,
                    "cut_pieces": len(render_pieces),
                },
            )
            return True
        except RenderCancelledError as exc:
            with self._lock:
                user_cancelled = video.id in self._cancel_requested
            if self._stop_event.is_set() and not user_cancelled:
                self.repo.finish_task_run(
                    run.id,
                    status="interrupted",
                    progress_pct=0.0,
                    error_detail="Worker stopped during render",
                )
                return True
            self.repo.update_video(video.id, status=VideoStatus.SKIPPED, next_retry_at="", error_msg=str(exc))
            self.repo.finish_task_run(run.id, status="cancelled", progress_pct=0.0, error_detail=str(exc))
            self.events.publish("task.cancelled", {"video_id": video.id, "stage": "render", "message": str(exc)})
            return True
        except Exception as exc:  # noqa: BLE001
            self._handle_stage_failure(video, run.id, "render", exc)
            return True
        finally:
            with self._lock:
                self._cancel_requested.discard(video.id)
            self._set_active(None, "", 0.0)

    # ------------------------------------------------------------------
    # Stage 5: Post-Processing (LLM Metadata + Pillow Cover Badge + Push Notify)
    # ------------------------------------------------------------------
    def _run_post_processing(self, video: VideoRecord) -> bool:
        self._set_active(video.id, "post_process", 0.0)
        run = self.repo.create_task_run(video.id, "post_process")
        self.events.publish("task.started", {"video_id": video.id, "stage": "post_process"})
        work_dir = self._work_dir(video)
        vtuber = self.repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None

        adapter = self._get_adapter()
        session_started = False
        try:
            info = load_info_json(work_dir / "source.info.json")
            orig_title = video.title_orig or str(info.get("title") or video.video_id)
            orig_desc = video.desc_orig or str(info.get("description") or "")
            author = str(info.get("uploader") or info.get("channel") or (vtuber.name if vtuber else ""))
            published = video.published_at or str(info.get("upload_date") or "")

            llm_adapter: SubtitleEngineAdapter | None = None
            if adapter.detect().can_run_ai:
                try:
                    adapter.start_session()
                    session_started = True
                    llm_adapter = adapter
                except Exception:  # noqa: BLE001
                    llm_adapter = None

            tpl = (
                (self.repo.get_publish_template(video.publish_template_id) if video.publish_template_id else None)
                or (
                    self.repo.get_publish_template(vtuber.publish_template_id)
                    if vtuber and vtuber.publish_template_id
                    else None
                )
                or self.repo.get_default_publish_template()
            )

            existing_title_zh = (video.title_zh or "").strip()
            existing_desc_zh = (video.desc_zh or "").strip()
            final_title_zh_raw = (video.title_zh_raw or "").strip()
            final_summary_zh_raw = (video.summary_zh_raw or "").strip()
            if existing_title_zh and existing_desc_zh:
                final_title_zh = existing_title_zh
                final_desc_zh = existing_desc_zh
                used_llm = False
            else:
                meta = translate_metadata(
                    orig_title=orig_title,
                    orig_desc=orig_desc,
                    source_url=video.source_url,
                    author=author,
                    published_at=published,
                    vtuber_name=vtuber.name if vtuber else "",
                    title_prefix=tpl.title_prefix if tpl else "【AI熟肉】",
                    title_template=tpl.title_template if tpl else "",
                    desc_template=tpl.desc_template if tpl else "",
                    adapter=llm_adapter,
                )
                final_title_zh = existing_title_zh or meta.title_zh
                final_desc_zh = existing_desc_zh or meta.desc_zh
                final_title_zh_raw = final_title_zh_raw or meta.title_zh_raw
                final_summary_zh_raw = final_summary_zh_raw or meta.summary_zh_raw
                used_llm = meta.used_llm

            # Optional AI Timeline / Jump-Directory generation (strictly opt-in; never fails post_process)
            tl_cfg = resolve_effective_timeline_config(
                self.repo.get_setting("timeline", {}),
                tpl.timeline_override if tpl else None,
            )
            if tl_cfg.enabled and tl_cfg.auto_generate_on_post_process:
                try:
                    plan_for_tl = load_render_plan(work_dir) or {}
                    tl_eff_dur = float(plan_for_tl.get("effective_duration_sec") or video.duration_sec or 0.0)
                    has_sub_src = (work_dir / "nonoka_document.json").is_file() or (work_dir / "final.srt").is_file()
                    existing_tl = load_timeline_summary(work_dir)
                    tl_stale, _ = inspect_timeline_staleness(work_dir, existing_tl)
                    if (
                        has_sub_src
                        and (tl_eff_dur <= 0 or tl_eff_dur >= tl_cfg.min_duration_sec)
                        and (existing_tl is None or tl_stale)
                    ):
                        vtb_names: list[str] = []
                        if vtuber and vtuber.name:
                            vtb_names.append(vtuber.name)
                        if video.collab_vtuber_ids:
                            for cid in video.collab_vtuber_ids:
                                cv = self.repo.get_vtuber(cid)
                                if cv and cv.name and cv.name not in vtb_names:
                                    vtb_names.append(cv.name)
                        tl_doc = generate_timeline_summary(
                            work_dir=work_dir,
                            cfg=tl_cfg,
                            title=final_title_zh or orig_title,
                            orig_desc=orig_desc,
                            vtuber_names=vtb_names,
                            fallback_duration_sec=tl_eff_dur,
                            adapter=llm_adapter,
                            proxy=resolve_effective_proxy(self.repo),
                        )
                        want_desc_tl = bool(
                            tl_cfg.include_in_desc
                            or (tpl is not None and "{timeline}" in (tpl.desc_template or ""))
                        )
                        if want_desc_tl and not existing_desc_zh:
                            outline = render_desc_outline(tl_doc.items, tl_doc.chapters)
                            if outline:
                                final_desc_zh = build_compliant_description(
                                    final_summary_zh_raw,
                                    source_url=video.source_url,
                                    author=author or (vtuber.name if vtuber else ""),
                                    published_at=published,
                                    orig_title=orig_title,
                                    vtuber_name=vtuber.name if vtuber else "",
                                    desc_template=tpl.desc_template if tpl else "",
                                    timeline_outline=outline,
                                )
                        self.events.publish(
                            "task.log",
                            {
                                "video_id": video.id,
                                "stage": "post_process",
                                "event": {
                                    "type": "log",
                                    "payload": {
                                        "message": f"AI 时间轴目录已生成（{len(tl_doc.items)} 条空降点"
                                        + (f"，{len(tl_doc.chapters)} 段看点" if tl_doc.chapters else "")
                                        + "）。"
                                    },
                                },
                            },
                        )
                except Exception as tl_exc:  # noqa: BLE001 - optional feature never stalls post-processing
                    self.events.publish(
                        "task.log",
                        {
                            "video_id": video.id,
                            "stage": "post_process",
                            "event": {
                                "type": "warning",
                                "payload": {
                                    "message": f"AI 时间轴自动生成已跳过（不影响审片与投稿，可在审片台手动重试）：{redact_text(str(tl_exc))}"
                                },
                            },
                        },
                    )

            # Pillow cover processing (preserve user-customized cover_custom.jpg & cover_settings.json if present)
            custom_thumb = work_dir / "cover_custom.jpg"
            if custom_thumb.is_file() and custom_thumb.stat().st_size > 0:
                thumb: Path | None = custom_thumb
            else:
                thumb = _find_source_thumb(work_dir)

            cover_badge_text = vtuber.badge_text if vtuber else ""
            cover_accent_hex = vtuber.primary_color if vtuber else "#FF7EB6"
            cover_position = "top-left"
            cover_cfg_path = work_dir / "cover_settings.json"
            if cover_cfg_path.is_file():
                try:
                    loaded_cov = json.loads(cover_cfg_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_cov, dict):
                        if isinstance(loaded_cov.get("badge_text"), str):
                            cover_badge_text = loaded_cov["badge_text"]
                        if isinstance(loaded_cov.get("accent_hex"), str) and loaded_cov["accent_hex"].strip():
                            cover_accent_hex = loaded_cov["accent_hex"].strip()
                        if loaded_cov.get("position") in {"top-left", "top-right", "bottom-left", "bottom-right"}:
                            cover_position = loaded_cov["position"]
                except (OSError, json.JSONDecodeError):
                    pass

            if thumb is not None and thumb.is_file():
                try:
                    render_cover_badge(
                        thumb,
                        work_dir / "cover_marked.jpg",
                        badge_text=cover_badge_text,
                        accent_hex=cover_accent_hex,
                        position=cover_position,
                    )
                except Exception as cov_exc:  # noqa: BLE001 - corrupt thumbnail never stalls post-processing
                    fallback_ok = False
                    src_for_frame = _find_source_video(work_dir)
                    if src_for_frame is not None:
                        render_raw_fb = self.repo.get_setting("render", {}) or {}
                        fb_ffmpeg = resolve_tool_executable(
                            "ffmpeg", self.config.tools_dir, str(render_raw_fb.get("ffmpeg_bin") or "")
                        ) or "ffmpeg"
                        fallback_frame = work_dir / ".cover_fallback_frame.jpg"
                        try:
                            comp = subprocess.run(
                                [
                                    fb_ffmpeg,
                                    "-y",
                                    "-nostdin",
                                    "-hide_banner",
                                    "-loglevel",
                                    "error",
                                    "-ss",
                                    "5",
                                    "-i",
                                    str(src_for_frame),
                                    "-frames:v",
                                    "1",
                                    str(fallback_frame),
                                ],
                                capture_output=True,
                                timeout=20,
                                check=False,
                                **hidden_subprocess_kwargs(),
                            )
                            if comp.returncode == 0 and fallback_frame.is_file() and fallback_frame.stat().st_size > 0:
                                render_cover_badge(
                                    fallback_frame,
                                    work_dir / "cover_marked.jpg",
                                    badge_text=cover_badge_text,
                                    accent_hex=cover_accent_hex,
                                    position=cover_position,
                                )
                                fallback_ok = True
                        except Exception:  # noqa: BLE001
                            pass
                        finally:
                            try:
                                fallback_frame.unlink(missing_ok=True)
                            except OSError:
                                pass
                    if not fallback_ok:
                        self.events.publish(
                            "task.log",
                            {
                                "video_id": video.id,
                                "stage": "post_process",
                                "event": {
                                    "type": "warning",
                                    "payload": {"message": f"封面处理失败（已跳过封面渲染，可在审片台手动截帧或上传封面）：{cov_exc}"},
                                },
                            },
                        )

            with self._lock:
                user_cancelled_post = video.id in self._cancel_requested
            if user_cancelled_post:
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.SKIPPED,
                    next_retry_at="",
                    error_msg="已由用户取消",
                )
                self.repo.finish_task_run(run.id, status="cancelled", error_detail="已由用户取消")
                self.events.publish("task.cancelled", {"video_id": video.id, "stage": "post_process"})
                return True
            if self._stop_event.is_set():
                self.repo.finish_task_run(
                    run.id,
                    status="interrupted",
                    progress_pct=0.0,
                    error_detail="Worker stopped during post_process",
                )
                return True

            self.repo.update_video(
                video.id,
                title_zh=final_title_zh,
                title_zh_raw=final_title_zh_raw,
                desc_zh=final_desc_zh,
                summary_zh_raw=final_summary_zh_raw,
                status=VideoStatus.PENDING_REVIEW,
                retry_count=0,
                next_retry_at="",
                error_msg="",
            )

            # Refresh Nonoka Home Library entry with the newly translated Chinese title
            if self._engine_backend() == "nonoka" and video.nonoka_video_id and is_valid_nonoka_media_id(video.nonoka_video_id):
                det = adapter.detect()
                src_mp4 = _find_source_video(work_dir)
                if det.data_dir and not det.desktop_running and src_mp4 is not None:
                    try:
                        render_raw = self.repo.get_setting("render", {}) or {}
                        ffprobe_bin = resolve_tool_executable(
                            "ffmpeg", self.config.tools_dir, str(render_raw.get("ffmpeg_bin") or "")
                        )
                        ffprobe_cand = Path(ffprobe_bin).with_name("ffprobe.exe") if ffprobe_bin else None
                        ffprobe_exec = (
                            str(ffprobe_cand)
                            if (ffprobe_cand and ffprobe_cand.is_file())
                            else (resolve_tool_executable("ffprobe", self.config.tools_dir) or "ffprobe")
                        )
                        register_in_nonoka_library(
                            nonoka_data_dir=Path(det.data_dir),
                            media_path=src_mp4,
                            media_id=video.nonoka_video_id,
                            title=final_title_zh or orig_title,
                            duration_sec=float(video.duration_sec or 0),
                            thumbnail_source=thumb if (thumb is not None and thumb.is_file()) else None,
                            ffprobe_bin=ffprobe_exec,
                        )
                    except Exception:  # noqa: BLE001 - non-fatal library sync
                        pass

            # Optional auto-upload to Bilibili (strictly copyright=2 + configured publish mode)
            upload_cfg = self.repo.get_setting("upload", {}) or {}
            auto_upload_enabled = bool((vtuber and vtuber.auto_upload) or upload_cfg.get("auto_upload_all"))
            auto_uploaded = False
            auto_skip_reason = ""
            if auto_upload_enabled:
                if video.bvid:
                    auto_skip_reason = f"该视频已投稿（{video.bvid}），已跳过自动重复投稿。"
                elif vtuber is None or not vtuber.allow_repost_confirmed:
                    auto_skip_reason = (
                        "该视频未绑定已确认搬运合规的 VTB 档案，已转入审片台人工确认。"
                        if vtuber is None
                        else "该 VTB 档案未勾选二创/搬运合规确认，已转入审片台人工确认。"
                    )
                else:
                    try:
                        start_bilibili_upload(
                            config=self.config,
                            repo=self.repo,
                            worker=self,
                            events=self.events,
                            video_row_id=video.id,
                            require_rendered_output=True,
                            auto_triggered=True,
                        )
                        auto_uploaded = True
                    except UploadPreconditionError as u_exc:
                        auto_skip_reason = str(u_exc)
                if auto_skip_reason:
                    self.events.publish(
                        "upload.auto_skipped",
                        {"video_id": video.id, "reason": auto_skip_reason},
                    )

            # Send review notification if not automatically uploaded (or if auto-upload fell back to review)
            if not auto_uploaded:
                samples_path = work_dir / "samples.json"
                sample_preview = ""
                if samples_path.is_file():
                    try:
                        rows = json.loads(samples_path.read_text(encoding="utf-8"))[:4]
                        sample_preview = "\n".join(f"[{r['time']}] {r['zh']}" for r in rows)
                    except (OSError, json.JSONDecodeError, KeyError):
                        pass
                skip_note = f"\n自动投稿已跳过：{auto_skip_reason}" if auto_skip_reason else ""
                send_configured_notification(
                    self.repo,
                    self.events,
                    video_id=video.id,
                    kind="review",
                    title=f"熟肉已就绪待审：{final_title_zh}",
                    body=f"原链接：{video.source_url}{skip_note}\n\n抽样字幕：\n{sample_preview or '(无)'}",
                )

            self.repo.finish_task_run(run.id, status="completed", progress_pct=100.0)
            self.events.publish(
                "task.completed",
                {
                    "video_id": video.id,
                    "stage": "post_process",
                    "used_llm": used_llm,
                    "auto_uploaded": auto_uploaded,
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._handle_stage_failure(video, run.id, "post_process", exc)
            return True
        finally:
            with self._lock:
                self._cancel_requested.discard(video.id)
            if session_started:
                adapter.stop_session()
            self._set_active(None, "", 0.0)
