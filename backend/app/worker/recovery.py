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


_RECOVERY_MESSAGES: dict[VideoStatus, str] = {
    VideoStatus.DOWNLOADING: "上次程序在下载原片期间退出，已自动重新排队继续下载",
    VideoStatus.PROCESSING_AI: "上次程序在 AI 听译期间退出，已自动重新排队（支持继承 Nonoka 断点缓存）",
    VideoStatus.UPLOADING: "上次程序在 B 站投稿上传期间退出，已安全退回待审片；请先核对 B 站创作中心后再决定是否重传",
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
                error_msg=_RECOVERY_MESSAGES.get(stranded, f"上次程序在 {stranded.value} 期间退出，已自动恢复"),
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
