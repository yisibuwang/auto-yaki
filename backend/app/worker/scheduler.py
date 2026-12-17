"""APScheduler wrapper for periodic YouTube channel polling (hot-reconfigurable) and disk cleanup."""

from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler

from ..config import AppConfig
from ..db.repository import Repository
from ..pipeline.cleaner import DiskCleaner
from ..pipeline.monitor import YouTubeMonitor
from ..pipeline.tool_installer import resolve_tool_executable
from ..system.proxy import resolve_effective_proxy
from .runner import EventHub


class PollScheduler:
    def __init__(self, config: AppConfig, repo: Repository, events: EventHub) -> None:
        self.config = config
        self.repo = repo
        self.events = events
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False

    def get_monitor_config(self) -> dict[str, int]:
        raw = self.repo.get_setting("monitor", {}) or {}
        poll_min = int(raw.get("poll_interval_minutes") or self.config.poll_interval_minutes)
        cooldown_min = (
            int(raw["post_stream_cooldown_minutes"])
            if "post_stream_cooldown_minutes" in raw and raw["post_stream_cooldown_minutes"] is not None
            else self.config.post_stream_cooldown_minutes
        )
        return {
            "poll_interval_minutes": max(1, min(1440, poll_min)),
            "post_stream_cooldown_minutes": max(0, min(240, cooldown_min)),
        }

    def start(self) -> None:
        if self._started:
            return
        mon = self.get_monitor_config()
        self._scheduler.add_job(
            self.trigger_poll_now,
            trigger="interval",
            minutes=mon["poll_interval_minutes"],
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

    def reschedule(self, poll_interval_minutes: int) -> None:
        """Hot-update the YouTube polling interval without restarting the app."""
        minutes = max(1, min(1440, int(poll_interval_minutes)))
        self.config.poll_interval_minutes = minutes
        if self._started:
            self._scheduler.add_job(
                self.trigger_poll_now,
                trigger="interval",
                minutes=minutes,
                id="youtube_poll",
                replace_existing=True,
                max_instances=1,
            )

    def stop(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    def trigger_poll_now(self) -> dict[str, list[str]]:
        proxy = resolve_effective_proxy(self.repo)
        dl_cfg = self.repo.get_setting("download", {}) or {}
        mon = self.get_monitor_config()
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
            cooldown_minutes=mon["post_stream_cooldown_minutes"],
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
