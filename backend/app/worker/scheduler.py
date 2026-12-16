"""APScheduler wrapper for periodic YouTube channel polling and disk cleanup."""

from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler

from ..config import AppConfig
from ..db.repository import Repository
from ..pipeline.cleaner import DiskCleaner
from ..pipeline.monitor import YouTubeMonitor
from ..pipeline.tool_installer import resolve_tool_executable
from .runner import EventHub


class PollScheduler:
    def __init__(self, config: AppConfig, repo: Repository, events: EventHub) -> None:
        self.config = config
        self.repo = repo
        self.events = events
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._scheduler.add_job(
            self.trigger_poll_now,
            trigger="interval",
            minutes=self.config.poll_interval_minutes,
            id="youtube_poll",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.add_job(
            self.trigger_cleanup_now,
            trigger="interval",
            hours=1,
            id="disk_cleanup",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.start()
        self._started = True

    def stop(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    def trigger_poll_now(self) -> dict[str, list[str]]:
        proxy = str(self.repo.get_setting("proxy", "") or "")
        dl_cfg = self.repo.get_setting("download", {}) or {}
        yt_dlp_bin = resolve_tool_executable(
            "yt-dlp", self.config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or "")
        ) or "yt-dlp"
        in_app_cookies = self.config.cookies_dir / "youtube_cookies.txt"
        cookies_file = str(dl_cfg.get("cookies_file") or "")
        if not cookies_file and in_app_cookies.is_file():
            cookies_file = str(in_app_cookies)
        monitor = YouTubeMonitor(
            self.repo,
            yt_dlp_bin=yt_dlp_bin,
            proxy=proxy,
            cookies_file=cookies_file,
            cooldown_minutes=self.config.post_stream_cooldown_minutes,
        )
        summary = monitor.poll_all()
        self.events.publish("monitor.polled", {"discovered": summary})
        return summary

    def trigger_cleanup_now(self) -> dict[str, object]:
        cleaner = DiskCleaner(self.repo, self.config.videos_dir)
        report = cleaner.run_policy()
        if report.freed_bytes > 0:
            self.events.publish("storage.cleaned", report.model_dump())
        return report.model_dump()
