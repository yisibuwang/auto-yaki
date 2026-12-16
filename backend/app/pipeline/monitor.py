"""YouTube channel monitor with deduplication, live/member filtering, and cooldowns."""

from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from pydantic import BaseModel

from ..db.models import VideoStatus, VtuberRecord
from ..db.repository import Repository
from ..system.process import hidden_subprocess_kwargs

_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}

_SKIP_LIVE_STATUSES = {"is_live", "is_upcoming", "post_live"}
_SKIP_AVAILABILITY = {"subscriber_only", "premium_only", "private", "needs_auth"}


class DiscoveredVideo(BaseModel):
    platform: str = "youtube"
    video_id: str
    title: str
    source_url: str
    published_at: str = ""
    duration_sec: int = 0
    live_status: str = ""
    availability: str = "public"
    release_timestamp: int | None = None
    description: str = ""


def parse_youtube_rss(xml_text: str) -> list[DiscoveredVideo]:
    """Parse a YouTube channel Atom RSS feed into candidate videos."""
    root = ET.fromstring(xml_text)
    results: list[DiscoveredVideo] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        vid_el = entry.find("yt:videoId", _ATOM_NS)
        title_el = entry.find("atom:title", _ATOM_NS)
        pub_el = entry.find("atom:published", _ATOM_NS)
        if vid_el is None or not (vid_el.text or "").strip():
            continue
        vid = vid_el.text.strip()
        results.append(
            DiscoveredVideo(
                video_id=vid,
                title=(title_el.text or "").strip() if title_el is not None else "",
                source_url=f"https://www.youtube.com/watch?v={vid}",
                published_at=(pub_el.text or "").strip() if pub_el is not None else "",
            )
        )
    return results


def decide_initial_status(
    video: DiscoveredVideo,
    vtuber: VtuberRecord,
    *,
    cooldown_minutes: int = 20,
    now: datetime | None = None,
) -> tuple[VideoStatus, str, str]:
    """Evaluate filtering, post-stream cooldown, and long/short duration routing.

    Returns `(status, cooldown_until_iso, skip_reason)`.
    """
    current = now or datetime.now(timezone.utc)

    if video.live_status in _SKIP_LIVE_STATUSES:
        return VideoStatus.SKIPPED, "", f"live_status={video.live_status}"

    if video.availability and video.availability not in {"public", "unlisted", ""}:
        if video.availability in _SKIP_AVAILABILITY or "member" in video.availability.lower():
            return VideoStatus.SKIPPED, "", f"availability={video.availability}"

    # Post-stream cooldown: avoid YouTube transcoding window right after stream ends.
    if video.live_status == "was_live" and cooldown_minutes > 0:
        end_time: datetime | None = None
        if video.release_timestamp:
            end_time = datetime.fromtimestamp(video.release_timestamp, tz=timezone.utc)
        elif video.published_at:
            try:
                end_time = datetime.fromisoformat(video.published_at.replace("Z", "+00:00"))
            except ValueError:
                end_time = None
        if end_time is not None:
            ready_at = end_time + timedelta(minutes=cooldown_minutes)
            if current < ready_at:
                return (
                    VideoStatus.WAITING_COOLDOWN,
                    ready_at.isoformat().replace("+00:00", "Z"),
                    "",
                )

    # Long/short video routing
    if video.duration_sec > 0 and video.duration_sec > vtuber.max_auto_duration_sec:
        if vtuber.long_video_policy == "skip":
            return (
                VideoStatus.SKIPPED,
                "",
                f"duration={video.duration_sec}s exceeds limit={vtuber.max_auto_duration_sec}s",
            )

    return VideoStatus.QUEUED_DOWNLOAD, "", ""


class YouTubeMonitor:
    """Polls subscribed YouTube channels and enqueues newly discovered videos."""

    def __init__(
        self,
        repo: Repository,
        *,
        yt_dlp_bin: str = "yt-dlp",
        proxy: str = "",
        cooldown_minutes: int = 20,
    ) -> None:
        self.repo = repo
        self.yt_dlp_bin = yt_dlp_bin
        self.proxy = proxy
        self.cooldown_minutes = cooldown_minutes

    def fetch_rss_candidates(self, channel_id: str, timeout: float = 15.0) -> list[DiscoveredVideo]:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        with httpx.Client(**kwargs) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return parse_youtube_rss(resp.text)

    def probe_video_metadata(self, video_url: str, timeout: float = 30.0) -> dict[str, Any]:
        """Run `yt-dlp --dump-json --no-playlist --skip-download` for accurate status/duration."""
        cmd = [self.yt_dlp_bin, "--dump-json", "--no-playlist", "--skip-download", "--no-warnings"]
        if self.proxy:
            cmd.extend(["--proxy", self.proxy])
        cmd.append(video_url)
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return {}
        try:
            return json.loads(completed.stdout.splitlines()[0])
        except (json.JSONDecodeError, IndexError):
            return {}

    def poll_vtuber(self, vtuber: VtuberRecord, *, probe_metadata: bool = True) -> list[str]:
        """Poll a single VTuber channel and return newly inserted video IDs."""
        candidates = self.fetch_rss_candidates(vtuber.channel_id)
        inserted: list[str] = []
        for candidate in candidates:
            if self.repo.get_video_by_external_id("youtube", candidate.video_id) is not None:
                continue

            if probe_metadata:
                meta = self.probe_video_metadata(candidate.source_url)
                if meta:
                    candidate.duration_sec = int(meta.get("duration") or 0)
                    candidate.live_status = str(meta.get("live_status") or "")
                    candidate.availability = str(meta.get("availability") or "public")
                    candidate.release_timestamp = meta.get("release_timestamp")
                    candidate.description = str(meta.get("description") or "")
                    if meta.get("title"):
                        candidate.title = str(meta["title"])

            status, cooldown_until, skip_reason = decide_initial_status(
                candidate,
                vtuber,
                cooldown_minutes=self.cooldown_minutes,
            )
            _, created = self.repo.upsert_discovered_video(
                platform="youtube",
                video_id=candidate.video_id,
                source_url=candidate.source_url,
                vtuber_id=vtuber.id,
                title_orig=candidate.title,
                desc_orig=candidate.description,
                published_at=candidate.published_at,
                duration_sec=candidate.duration_sec,
                live_status=candidate.live_status,
                status=status,
                cooldown_until=cooldown_until,
                keep_forever=vtuber.keep_forever,
                error_msg=skip_reason,
            )
            if created:
                inserted.append(candidate.video_id)
        return inserted

    def poll_all(self, *, probe_metadata: bool = True) -> dict[str, list[str]]:
        self.repo.promote_ready_cooldowns()
        summary: dict[str, list[str]] = {}
        for vtuber in self.repo.list_vtubers(enabled_only=True):
            if vtuber.platform != "youtube":
                continue
            summary[vtuber.name] = self.poll_vtuber(vtuber, probe_metadata=probe_metadata)
        return summary
