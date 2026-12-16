"""REST API and WebSocket event endpoints for Auto-Yaki Core Daemon."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..adapters.nonoka_detector import NonokaDetector
from ..config import AppConfig
from ..db.models import (
    CleanupPolicy,
    PublishMode,
    SettingsPayload,
    VideoStatus,
    VtuberCreate,
    VtuberUpdate,
)
from ..db.repository import Repository
from ..pipeline.cleaner import DiskCleaner
from ..pipeline.notifier import NotificationConfig, Notifier
from ..pipeline.uploader import BiliupUploader, UploadRequest
from ..pipeline.voiceprint import (
    extract_embedding_via_nonoka,
    extract_wav_clip,
    pack_embedding,
)
from ..system.autostart import AutostartManager
from ..worker.runner import EventHub, SerialWorker
from ..worker.scheduler import PollScheduler

_ALLOWED_MEDIA_FILES = {
    "cover_marked.jpg",
    "source.jpg",
    "output.mp4",
    "source.mp4",
    "final.ass",
    "final.srt",
}


class VideoReviewUpdate(BaseModel):
    title_zh: str | None = None
    desc_zh: str | None = None
    keep_forever: bool | None = None


class ManualUploadPayload(BaseModel):
    publish_mode: PublishMode = PublishMode.PRIVATE
    delay_hours: int = 8
    dry_run: bool = False


class ManualCleanupPayload(BaseModel):
    video_row_ids: list[int] | None = None
    force: bool = True


class VoiceprintEnrollPayload(BaseModel):
    filename: str = "sample.wav"
    content_base64: str = ""
    sample_path: str = ""
    precomputed_embedding: list[float] | None = None


class AutostartPayload(BaseModel):
    enabled: bool


def create_router(
    config: AppConfig,
    repo: Repository,
    worker: SerialWorker,
    scheduler: PollScheduler,
    events: EventHub,
    *,
    autostart: AutostartManager | None = None,
) -> APIRouter:
    router = APIRouter()
    autostart_mgr = autostart or AutostartManager()

    def _video_work_dir(video: Any) -> Path:
        if video.work_dir:
            return Path(video.work_dir)
        return config.videos_dir / f"{video.platform}_{video.video_id}"

    # ------------------------------------------------------------------
    # System & External Dependency Gatekeeper
    # ------------------------------------------------------------------
    @router.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        nonoka_cfg = repo.get_setting("nonoka", {}) or {}
        detector = NonokaDetector(
            data_dir_override=nonoka_cfg.get("data_dir") or None,
            source_dir_override=nonoka_cfg.get("source_dir") or None,
            python_override=nonoka_cfg.get("python_path") or None,
        )
        detection = detector.detect()
        biliup_bin = str((repo.get_setting("upload", {}) or {}).get("biliup_bin") or "biliup")
        cookies_path = config.cookies_dir / "biliup_cookies.json"
        uploader = BiliupUploader(biliup_bin=biliup_bin, cookies_path=cookies_path)

        cleanup_raw = repo.get_setting("cleanup_policy")
        cleanup_policy = CleanupPolicy(**cleanup_raw) if isinstance(cleanup_raw, dict) else CleanupPolicy()

        return {
            "nonoka": detection.model_dump(),
            "can_run_ai": detection.can_run_ai,
            "worker": worker.snapshot(),
            "tools": {
                "yt_dlp": shutil.which("yt-dlp") or "",
                "ffmpeg": shutil.which("ffmpeg") or "",
                "node": shutil.which("node") or "",
                "biliup_available": uploader.is_available(),
                "biliup_logged_in": uploader.has_cookies(),
            },
            "cleanup_policy": cleanup_policy.model_dump(),
            "data_dir": str(config.data_dir),
        }

    # ------------------------------------------------------------------
    # VTubers CRUD
    # ------------------------------------------------------------------
    @router.get("/api/vtubers")
    def list_vtubers() -> list[dict[str, Any]]:
        return [v.model_dump() for v in repo.list_vtubers()]

    @router.post("/api/vtubers", status_code=201)
    def create_vtuber(payload: VtuberCreate) -> dict[str, Any]:
        try:
            return repo.create_vtuber(payload).model_dump()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="VTuber channel already exists") from exc

    @router.patch("/api/vtubers/{vtuber_id}")
    def update_vtuber(vtuber_id: int, payload: VtuberUpdate) -> dict[str, Any]:
        updated = repo.update_vtuber(vtuber_id, payload)
        if updated is None:
            raise HTTPException(status_code=404, detail="VTuber not found")
        return updated.model_dump()

    @router.delete("/api/vtubers/{vtuber_id}")
    def delete_vtuber(vtuber_id: int) -> dict[str, bool]:
        if not repo.delete_vtuber(vtuber_id):
            raise HTTPException(status_code=404, detail="VTuber not found")
        return {"deleted": True}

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

        if payload.content_base64:
            safe_name = Path(payload.filename).name or "sample.wav"
            dest = vtb_dir / f"{uuid.uuid4().hex[:8]}_{safe_name}"
            try:
                dest.write_bytes(base64.b64decode(payload.content_base64))
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"Invalid base64 audio payload: {exc}") from exc
            source_audio = dest
        elif payload.sample_path:
            source_audio = Path(payload.sample_path).expanduser().resolve()
            if not source_audio.is_file():
                raise HTTPException(status_code=404, detail="Audio sample file not found")
        else:
            raise HTTPException(status_code=400, detail="Either content_base64 or sample_path is required")

        if payload.precomputed_embedding is not None:
            vec = payload.precomputed_embedding
        else:
            nonoka_cfg = repo.get_setting("nonoka", {}) or {}
            detector = NonokaDetector(
                data_dir_override=nonoka_cfg.get("data_dir") or None,
                source_dir_override=nonoka_cfg.get("source_dir") or None,
                python_override=nonoka_cfg.get("python_path") or None,
            )
            detection = detector.detect()
            if not detection.can_run_ai:
                raise HTTPException(status_code=503, detail=detection.message)
            wav_clip = vtb_dir / f"{uuid.uuid4().hex[:8]}_16k.wav"
            try:
                extract_wav_clip(source_audio, wav_clip, start_sec=0.0, duration_sec=30.0)
                vec = extract_embedding_via_nonoka(wav_clip, detection)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        record = repo.create_voiceprint(
            vtuber_id=vtuber_id,
            sample_path=str(source_audio),
            embedding_blob=pack_embedding(vec),
        )
        return record.model_dump()

    @router.delete("/api/voiceprints/{voiceprint_id}")
    def delete_voiceprint(voiceprint_id: int) -> dict[str, bool]:
        if not repo.delete_voiceprint(voiceprint_id):
            raise HTTPException(status_code=404, detail="Voiceprint not found")
        return {"deleted": True}

    @router.get("/api/system/autostart")
    def get_autostart() -> dict[str, bool]:
        return {"supported": autostart_mgr.supported, "enabled": autostart_mgr.is_enabled()}

    @router.put("/api/system/autostart")
    def set_autostart(payload: AutostartPayload) -> dict[str, bool]:
        enabled = autostart_mgr.set_enabled(payload.enabled)
        return {"supported": autostart_mgr.supported, "enabled": enabled}

    # ------------------------------------------------------------------
    # Videos, Review Workbench & Queue Management
    # ------------------------------------------------------------------
    @router.get("/api/videos")
    def list_videos(status: VideoStatus | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [v.model_dump() for v in repo.list_videos(status=status, limit=limit)]

    @router.get("/api/videos/{video_row_id}")
    def get_video(video_row_id: int) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return {
            "video": video.model_dump(),
            "runs": [r.model_dump() for r in repo.list_task_runs(video_row_id)],
        }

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
        return {
            "video": video.model_dump(),
            "vtuber": vtuber.model_dump() if vtuber else None,
            "samples": samples,
            "files": files,
        }

    @router.get("/api/videos/{video_row_id}/media/{filename}")
    def get_video_media(video_row_id: int, filename: str) -> FileResponse:
        if filename not in _ALLOWED_MEDIA_FILES:
            raise HTTPException(status_code=403, detail="File access denied")
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        target = _video_work_dir(video) / filename
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Media artifact not found")
        return FileResponse(target)

    @router.patch("/api/videos/{video_row_id}")
    def patch_video(video_row_id: int, payload: VideoReviewUpdate) -> dict[str, Any]:
        fields = payload.model_dump(exclude_none=True)
        updated = repo.update_video(video_row_id, **fields)
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/retry")
    def retry_video(video_row_id: int, target_status: VideoStatus = VideoStatus.QUEUED_DOWNLOAD) -> dict[str, Any]:
        updated = repo.update_video(video_row_id, status=target_status, error_msg="")
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/recolor")
    def recolor_video(video_row_id: int) -> dict[str, Any]:
        """Re-apply colors/Nonoka edits and re-render MP4 without re-running ASR."""
        updated = repo.update_video(video_row_id, status=VideoStatus.COLORING_ASS, error_msg="")
        if updated is None:
            raise HTTPException(status_code=404, detail="Video not found")
        return updated.model_dump()

    @router.post("/api/videos/{video_row_id}/upload")
    def upload_video(video_row_id: int, payload: ManualUploadPayload) -> dict[str, Any]:
        video = repo.get_video(video_row_id)
        if video is None:
            raise HTTPException(status_code=404, detail="Video not found")
        vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None

        work_dir = _video_work_dir(video)
        candidate_mp4 = work_dir / "output.mp4"
        if not candidate_mp4.is_file():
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
        req = UploadRequest(
            video_path=candidate_mp4,
            cover_path=cover_path if cover_path.is_file() else None,
            title=title[:80],
            desc=desc[:2000],
            source_url=video.source_url,
            tid=vtuber.bili_tid if vtuber else 21,
            tags=vtuber.bili_tags if vtuber else ["VTuber", "AI熟肉"],
            publish_mode=payload.publish_mode,
            delay_hours=payload.delay_hours,
        )
        biliup_bin = str((repo.get_setting("upload", {}) or {}).get("biliup_bin") or "biliup")
        uploader = BiliupUploader(
            biliup_bin=biliup_bin,
            cookies_path=config.cookies_dir / "biliup_cookies.json",
        )
        try:
            result = uploader.upload(req, dry_run=payload.dry_run)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not payload.dry_run:
            repo.update_video(video.id, status=VideoStatus.UPLOADED, bvid=result.bvid)
            DiskCleaner(repo, config.videos_dir).run_policy()
        return result.model_dump()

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
            report = cleaner.clean_video_ids(payload.video_row_ids, force=payload.force)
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
        for key, value in payload.values.items():
            if key == "cleanup_policy":
                validated = CleanupPolicy(**value)
                repo.set_setting(key, validated.model_dump())
            else:
                repo.set_setting(key, value)
        return repo.get_all_settings()

    @router.post("/api/settings/test-notify")
    def test_notify() -> dict[str, Any]:
        notify_raw = repo.get_setting("notify", {}) or {}
        notifier = Notifier(
            NotificationConfig(
                telegram_bot_token=str(notify_raw.get("telegram_bot_token") or ""),
                telegram_chat_id=str(notify_raw.get("telegram_chat_id") or ""),
                discord_webhook_url=str(notify_raw.get("discord_webhook_url") or ""),
                generic_webhook_url=str(notify_raw.get("generic_webhook_url") or ""),
                proxy=str(repo.get_setting("proxy", "") or ""),
            )
        )
        try:
            delivered = notifier.send("Auto-Yaki 测试通知", "推送配置连通正常！")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"delivered": delivered}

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
                event = await queue.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            events.unsubscribe(queue)

    return router
