"""Crash recovery & startup reconciliation for interrupted serial pipeline tasks."""

from __future__ import annotations

from ..db.models import VideoStatus
from ..db.repository import Repository, utc_now_iso

# Safe rollback map when the process died unexpectedly mid-stage.
# Note: UPLOADING rolls back to PENDING_REVIEW (never auto-re-uploads blindly).
_RECOVERY_MAP: dict[VideoStatus, VideoStatus] = {
    VideoStatus.DOWNLOADING: VideoStatus.QUEUED_DOWNLOAD,
    VideoStatus.PROCESSING_AI: VideoStatus.QUEUED_AI,
    VideoStatus.UPLOADING: VideoStatus.PENDING_REVIEW,
}


def recover_interrupted_tasks(repo: Repository) -> dict[str, int]:
    """Reset stranded in-flight videos and mark open task_runs as interrupted."""
    recovered: dict[str, int] = {}
    now = utc_now_iso()

    for stranded, target in _RECOVERY_MAP.items():
        videos = repo.list_videos(status=stranded, limit=1000)
        count = 0
        for v in videos:
            repo.update_video(
                v.id,
                status=target,
                error_msg=f"Recovered from interrupted {stranded.value} at startup",
            )
            count += 1
        if count:
            recovered[f"{stranded.value}->{target.value}"] = count

    with repo.db.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE task_runs
            SET status = 'interrupted', finished_at = ?, error_detail = 'Daemon restarted while running'
            WHERE status = 'running'
            """,
            (now,),
        )
        if cur.rowcount:
            recovered["interrupted_runs"] = cur.rowcount

    return recovered
