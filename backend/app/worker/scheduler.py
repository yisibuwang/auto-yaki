"""APScheduler wrapper for periodic YouTube channel polling (hot-reconfigurable) and disk cleanup."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler

from ..config import AppConfig
from ..db.models import VideoStatus
from ..db.repository import Repository
from ..pipeline.bilibili_timeline import dispatch_pending_timeline_for_video
from ..pipeline.cleaner import DiskCleaner
from ..pipeline.monitor import YouTubeMonitor, format_poll_error, is_live_or_upcoming_error
from ..pipeline.tool_installer import resolve_tool_executable
from ..pipeline.yt_cookies import resolve_youtube_cookies_file
from ..system.proxy import resolve_effective_proxy
from .runner import EventHub


class PollScheduler:
    def __init__(self, config: AppConfig, repo: Repository, events: EventHub) -> None:
        self.config = config
        self.repo = repo
        self.events = events
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False
        self._poll_lock = threading.Lock()
        self._timeline_lock = threading.Lock()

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
        self._scheduler.add_job(
            self.trigger_timeline_dispatch_now,
            trigger="interval",
            minutes=3,
            id="timeline_publish_dispatch",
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

    def trigger_poll_now(
        self,
        *,
        skip_if_busy: bool = False,
        source: str = "manual",
    ) -> dict[str, list[str]]:
        if skip_if_busy:
            if not self._poll_lock.acquire(blocking=False):
                return {}
        else:
            self._poll_lock.acquire()
        try:
            proxy = resolve_effective_proxy(self.repo)
            dl_cfg = self.repo.get_setting("download", {}) or {}
            mon = self.get_monitor_config()
            yt_dlp_bin = resolve_tool_executable(
                "yt-dlp", self.config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or "")
            ) or "yt-dlp"
            node_bin = resolve_tool_executable(
                "node", self.config.tools_dir, str(dl_cfg.get("node_bin") or "")
            )
            cookies_file = resolve_youtube_cookies_file(self.config.cookies_dir, dl_cfg)
            monitor = YouTubeMonitor(
                self.repo,
                yt_dlp_bin=yt_dlp_bin,
                proxy=proxy,
                cookies_file=cookies_file,
                node_bin=node_bin,
                cooldown_minutes=mon["post_stream_cooldown_minutes"],
                live_recheck_minutes=min(15, max(5, mon["poll_interval_minutes"])),
            )
            summary = monitor.poll_all()
            self.events.publish("monitor.polled", {"discovered": summary, "source": source})
            return summary
        finally:
            self._poll_lock.release()

    def trigger_poll_vtuber(self, vtuber_id: int) -> list[str]:
        """Poll a single VTuber channel immediately and update its poll health status."""
        vtuber = self.repo.get_vtuber(vtuber_id)
        if vtuber is None:
            raise KeyError("VTuber not found")
        with self._poll_lock:
            proxy = resolve_effective_proxy(self.repo)
            dl_cfg = self.repo.get_setting("download", {}) or {}
            mon = self.get_monitor_config()
            yt_dlp_bin = resolve_tool_executable(
                "yt-dlp", self.config.tools_dir, str(dl_cfg.get("yt_dlp_bin") or "")
            ) or "yt-dlp"
            node_bin = resolve_tool_executable(
                "node", self.config.tools_dir, str(dl_cfg.get("node_bin") or "")
            )
            cookies_file = resolve_youtube_cookies_file(self.config.cookies_dir, dl_cfg)
            monitor = YouTubeMonitor(
                self.repo,
                yt_dlp_bin=yt_dlp_bin,
                proxy=proxy,
                cookies_file=cookies_file,
                node_bin=node_bin,
                cooldown_minutes=mon["post_stream_cooldown_minutes"],
                live_recheck_minutes=min(15, max(5, mon["poll_interval_minutes"])),
            )
            try:
                discovered = monitor.poll_vtuber(vtuber)
            except Exception as exc:  # noqa: BLE001
                friendly = format_poll_error(exc)
                self.repo.update_vtuber_poll_health(vtuber.id, status="error", error=friendly)
                raise RuntimeError(friendly) from exc
            self.events.publish(
                "monitor.polled",
                {"discovered": {vtuber.name: discovered}, "source": "single_channel", "vtuber_id": vtuber.id},
            )
            return discovered

    def trigger_startup_poll_async(
        self,
        *,
        delay_sec: float = 2.5,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Run one automatic YouTube channel poll shortly after app startup if any VTuber is enabled."""

        def _worker() -> None:
            if delay_sec > 0:
                if stop_event is not None:
                    if stop_event.wait(delay_sec):
                        return
                else:
                    threading.Event().wait(delay_sec)
            if stop_event is not None and stop_event.is_set():
                return
            try:
                has_enabled_vtb = any(v.enabled for v in self.repo.list_vtubers())
                has_recoverable_live = any(
                    v.live_status in {"is_live", "is_upcoming", "post_live"} or is_live_or_upcoming_error(v.error_msg)
                    for v in self.repo.list_videos(status=VideoStatus.FAILED, limit=500)
                ) or any(
                    v.live_status in {"is_live", "is_upcoming", "post_live"}
                    for v in self.repo.list_videos(status=VideoStatus.WAITING_COOLDOWN, limit=500)
                )
                if not has_enabled_vtb and not has_recoverable_live:
                    return
                self.trigger_poll_now(skip_if_busy=True, source="startup")
            except Exception as exc:  # noqa: BLE001 - never crash startup on transient network error
                self.events.publish(
                    "monitor.poll_error",
                    {"source": "startup", "error": str(exc)},
                )

        threading.Thread(target=_worker, name="startup-poll", daemon=True).start()

    def trigger_cleanup_now(self) -> dict[str, object]:
        cleaner = DiskCleaner(self.repo, self.config.videos_dir)
        report = cleaner.run_policy()
        if report.freed_bytes > 0:
            self.events.publish("storage.cleaned", report.model_dump())
        return report.model_dump()

    def trigger_timeline_dispatch_now(
        self,
        *,
        skip_if_busy: bool = True,
        max_items: int = 2,
    ) -> list[dict[str, object]]:
        """Process uploaded videos waiting for delayed Bilibili jump-comment or chapter publishing.

        Zero-cost O(1) no-op when no uploaded videos have pending timeline actions.
        """
        pending = self.repo.list_pending_timeline_videos(limit=max(1, int(max_items)))
        if not pending:
            return []
        if skip_if_busy:
            if not self._timeline_lock.acquire(blocking=False):
                return []
        else:
            self._timeline_lock.acquire()
        results: list[dict[str, object]] = []
        try:
            cookies_path = self.config.cookies_dir / "biliup_cookies.json"
            if not cookies_path.is_file():
                return []
            proxy = resolve_effective_proxy(self.repo)
            for idx, video in enumerate(pending):
                if idx > 0:
                    time.sleep(2.0)
                work_dir = (
                    Path(video.work_dir)
                    if video.work_dir
                    else (self.config.videos_dir / f"{video.platform}_{video.video_id}")
                )
                try:
                    res = dispatch_pending_timeline_for_video(
                        repo=self.repo,
                        video=video,
                        work_dir=work_dir,
                        cookies_path=cookies_path,
                        proxy=proxy,
                        events=self.events,
                    )
                    results.append(res)
                except Exception as exc:  # noqa: BLE001 - never crash scheduler loop
                    self.events.publish(
                        "timeline.dispatch_error",
                        {"video_id": video.id, "error": str(exc)},
                    )
            return results
        finally:
            self._timeline_lock.release()
