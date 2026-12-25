"""Flexible disk cleanup engine supporting keep-forever, custom size cap (FIFO), and max age."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..db.models import CleanupMode, CleanupPolicy, VideoRecord, VideoStatus
from ..db.repository import Repository

LARGE_MEDIA_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".wav", ".flac", ".ogg", ".m4a", ".part"}
PROTECTED_ARCHIVE_NAMES = {"final.ass", "final.srt", "source.info.json", "cover_marked.jpg", "source.jpg"}
ACTIVE_CLEANUP_BLOCKED_STATUSES = {
    VideoStatus.DOWNLOADING,
    VideoStatus.PROCESSING_AI,
    VideoStatus.COLORING_ASS,
    VideoStatus.RENDERING,
    VideoStatus.POST_PROCESSING,
    VideoStatus.UPLOADING,
}


class VideoStorageEntry(BaseModel):
    video_row_id: int
    video_id: str
    title: str
    status: VideoStatus
    keep_forever: bool
    vtuber_keep_forever: bool
    reclaimable_bytes: int
    archive_bytes: int
    has_local_dir: bool = True
    updated_at: str


class StorageSummary(BaseModel):
    total_bytes: int
    raw_media_bytes: int
    rendered_bytes: int
    archive_bytes: int
    reclaimable_bytes: int
    policy: CleanupPolicy
    items: list[VideoStorageEntry] = Field(default_factory=list)


class CleanupReport(BaseModel):
    cleaned_video_ids: list[int] = Field(default_factory=list)
    freed_bytes: int = 0
    remaining_bytes: int = 0
    mode: CleanupMode


def _parse_iso_utc(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_large_reclaimable(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.name.lower() in PROTECTED_ARCHIVE_NAMES:
        return False
    return path.suffix.lower() in LARGE_MEDIA_EXTENSIONS


def inspect_work_dir(work_dir: Path) -> tuple[int, int, int]:
    """Return `(raw_media_bytes, rendered_bytes, archive_bytes)` for one video directory."""
    if not work_dir.is_dir():
        return 0, 0, 0
    raw_b = 0
    rendered_b = 0
    archive_b = 0
    for item in work_dir.rglob("*"):
        if not item.is_file():
            continue
        try:
            size = item.stat().st_size
        except OSError:
            continue
        name = item.name.lower()
        if name == "output.mp4":
            rendered_b += size
        elif _is_large_reclaimable(item):
            raw_b += size
        else:
            archive_b += size
    return raw_b, rendered_b, archive_b


class DiskCleaner:
    """Applies user-configurable retention policies while preserving lightweight subtitle archives."""

    def __init__(self, repo: Repository, videos_dir: Path) -> None:
        self.repo = repo
        self.videos_dir = videos_dir

    def get_policy(self) -> CleanupPolicy:
        raw = self.repo.get_setting("cleanup_policy")
        if isinstance(raw, dict):
            return CleanupPolicy(**raw)
        return CleanupPolicy()

    def _vtuber_pin_map(self) -> dict[int, bool]:
        return {v.id: v.keep_forever for v in self.repo.list_vtubers()}

    def summarize(self) -> StorageSummary:
        policy = self.get_policy()
        vtb_pins = self._vtuber_pin_map()
        videos = self.repo.list_videos(limit=10000)

        total_raw = 0
        total_rendered = 0
        total_archive = 0
        total_reclaimable = 0
        entries: list[VideoStorageEntry] = []

        for v in videos:
            wdir = Path(v.work_dir) if v.work_dir else (self.videos_dir / f"{v.platform}_{v.video_id}")
            raw_b, rend_b, arch_b = inspect_work_dir(wdir)
            reclaimable = raw_b + rend_b
            if reclaimable == 0 and arch_b == 0:
                continue
            total_raw += raw_b
            total_rendered += rend_b
            total_archive += arch_b
            vtb_pin = bool(vtb_pins.get(v.vtuber_id or -1, False))
            if v.status == VideoStatus.UPLOADED and not v.keep_forever and not vtb_pin:
                total_reclaimable += reclaimable
            entries.append(
                VideoStorageEntry(
                    video_row_id=v.id,
                    video_id=v.video_id,
                    title=v.title_zh or v.title_orig or v.video_id,
                    status=v.status,
                    keep_forever=v.keep_forever,
                    vtuber_keep_forever=vtb_pin,
                    reclaimable_bytes=reclaimable,
                    archive_bytes=arch_b,
                    has_local_dir=wdir.is_dir(),
                    updated_at=v.updated_at,
                )
            )

        return StorageSummary(
            total_bytes=total_raw + total_rendered + total_archive,
            raw_media_bytes=total_raw,
            rendered_bytes=total_rendered,
            archive_bytes=total_archive,
            reclaimable_bytes=total_reclaimable,
            policy=policy,
            items=entries,
        )

    def _prune_empty_dirs(self, work_dir: Path) -> None:
        """Remove empty subdirectories inside `work_dir` and remove `work_dir` itself if empty."""
        try:
            resolved_root = self.videos_dir.resolve()
            resolved_work = work_dir.resolve()
        except OSError:
            return
        if resolved_work == resolved_root or resolved_root not in resolved_work.parents:
            return
        if not resolved_work.is_dir():
            return
        try:
            subdirs = sorted((p for p in resolved_work.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
            for sub in subdirs:
                try:
                    sub.rmdir()
                except OSError:
                    pass
            try:
                resolved_work.rmdir()
            except OSError:
                pass
        except OSError:
            pass

    def clean_video(
        self,
        video: VideoRecord,
        *,
        force: bool = False,
        delete_media: bool = True,
        delete_archives: bool = False,
    ) -> int:
        """Delete large media files and/or subtitle/metadata archive files for one video."""
        if not delete_media and not delete_archives:
            return 0
        if video.status in ACTIVE_CLEANUP_BLOCKED_STATUSES:
            return 0
        vtb_pins = self._vtuber_pin_map()
        if not force and (video.keep_forever or vtb_pins.get(video.vtuber_id or -1, False)):
            return 0
        wdir = Path(video.work_dir) if video.work_dir else (self.videos_dir / f"{video.platform}_{video.video_id}")
        if not wdir.is_dir():
            return 0
        freed = 0
        has_remaining_media = False
        for item in list(wdir.rglob("*")):
            if not item.is_file():
                continue
            is_large = _is_large_reclaimable(item)
            should_delete = (delete_media and is_large) or (delete_archives and not is_large)
            if should_delete:
                try:
                    size = item.stat().st_size
                    item.unlink()
                    freed += size
                except OSError:
                    if is_large:
                        has_remaining_media = True
                    continue
            elif is_large:
                has_remaining_media = True
        if freed > 0:
            self._prune_empty_dirs(wdir)
        if freed > 0 and video.status == VideoStatus.UPLOADED and not has_remaining_media:
            self.repo.update_video(video.id, status=VideoStatus.CLEANED)
        return freed

    def clean_video_ids(
        self,
        video_row_ids: list[int],
        *,
        force: bool = True,
        delete_media: bool = True,
        delete_archives: bool = False,
    ) -> CleanupReport:
        """Manual cleanup invoked from the Storage UI."""
        cleaned: list[int] = []
        freed = 0
        for row_id in video_row_ids:
            video = self.repo.get_video(row_id)
            if video is None:
                continue
            bytes_freed = self.clean_video(
                video,
                force=force,
                delete_media=delete_media,
                delete_archives=delete_archives,
            )
            if bytes_freed > 0:
                cleaned.append(row_id)
                freed += bytes_freed
        summary = self.summarize()
        return CleanupReport(
            cleaned_video_ids=cleaned,
            freed_bytes=freed,
            remaining_bytes=summary.total_bytes,
            mode=summary.policy.mode,
        )

    def run_policy(self, *, now: datetime | None = None) -> CleanupReport:
        """Execute automatic cleanup according to the active CleanupPolicy."""
        policy = self.get_policy()
        summary = self.summarize()
        if policy.mode == CleanupMode.KEEP_FOREVER:
            return CleanupReport(
                cleaned_video_ids=[],
                freed_bytes=0,
                remaining_bytes=summary.total_bytes,
                mode=policy.mode,
            )

        current_time = now or datetime.now(timezone.utc)
        vtb_pins = self._vtuber_pin_map()
        uploaded = [
            v
            for v in self.repo.list_videos(status=VideoStatus.UPLOADED, limit=10000)
            if not v.keep_forever and not vtb_pins.get(v.vtuber_id or -1, False)
        ]
        # FIFO: oldest updated/uploaded first
        uploaded.sort(key=lambda v: v.updated_at)

        cleaned_ids: list[int] = []
        freed_total = 0
        current_bytes = summary.total_bytes

        # 1) Max age pass (for MAX_AGE_DAYS or HYBRID)
        if policy.mode in {CleanupMode.MAX_AGE_DAYS, CleanupMode.HYBRID}:
            cutoff = current_time - timedelta(days=policy.max_age_days)
            still_remaining: list[VideoRecord] = []
            for v in uploaded:
                ts = _parse_iso_utc(v.updated_at)
                if ts is not None and ts <= cutoff:
                    freed = self.clean_video(v, force=False, delete_archives=policy.delete_archives)
                    if freed > 0:
                        cleaned_ids.append(v.id)
                        freed_total += freed
                        current_bytes = max(0, current_bytes - freed)
                else:
                    still_remaining.append(v)
            uploaded = still_remaining

        # 2) Custom size cap FIFO pass (for MAX_SIZE_GB or HYBRID)
        if policy.mode in {CleanupMode.MAX_SIZE_GB, CleanupMode.HYBRID}:
            limit_bytes = int(policy.max_size_gb * (1024**3))
            target_bytes = int(limit_bytes * policy.target_watermark_ratio)
            if current_bytes > limit_bytes:
                for v in uploaded:
                    if current_bytes <= target_bytes:
                        break
                    freed = self.clean_video(v, force=False, delete_archives=policy.delete_archives)
                    if freed > 0:
                        cleaned_ids.append(v.id)
                        freed_total += freed
                        current_bytes = max(0, current_bytes - freed)

        return CleanupReport(
            cleaned_video_ids=cleaned_ids,
            freed_bytes=freed_total,
            remaining_bytes=current_bytes,
            mode=policy.mode,
        )
