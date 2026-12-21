"""YouTube channel monitor with deduplication, live/member filtering, and cooldowns."""

from __future__ import annotations

import html
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from pydantic import BaseModel

from ..db.models import VideoStatus, VtuberRecord
from ..db.repository import Repository
from ..system.process import hidden_subprocess_kwargs
from ..system.proxy import apply_httpx_proxy_kwargs, ytdlp_proxy_args
from .avatar import (
    BROWSER_HEADERS,
    extract_avatar_url_from_html,
    fetch_channel_avatar_url,
    pick_avatar_from_ytdlp_meta,
)

_CHANNEL_ID_RE = re.compile(r"\b(UC[0-9A-Za-z_-]{22})\b")
_YOUTUBE_VIDEO_PATTERNS = (
    re.compile(r"(?:youtube\.com/watch\?[^#\s]*\bv=)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtu\.be/)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtube\.com/(?:shorts|live|embed)/)([0-9A-Za-z_-]{11})"),
)


def parse_youtube_video_id(url: str) -> str:
    """Extract an 11-character YouTube video ID from standard watch/shorts/live/youtu.be URLs."""
    cleaned = url.strip()
    for pat in _YOUTUBE_VIDEO_PATTERNS:
        m = pat.search(cleaned)
        if m:
            return m.group(1)
    return ""


def probe_single_video_url(
    url: str,
    *,
    yt_dlp_bin: str = "yt-dlp",
    proxy: str = "",
    cookies_file: str = "",
    timeout: float = 30.0,
) -> tuple[dict[str, Any], str]:
    """Run `yt-dlp --dump-json --no-playlist --skip-download` for a user-submitted video URL.

    Returns `(metadata_dict, stderr_message)`.
    """
    cmd = [yt_dlp_bin, "--dump-json", "--no-playlist", "--skip-download", "--no-warnings"]
    cmd.extend(ytdlp_proxy_args(proxy))
    if cookies_file:
        cmd.extend(["--cookies", cookies_file])
    cmd.append(url)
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
        return {}, (completed.stderr or "").strip()
    try:
        return json.loads(completed.stdout.splitlines()[0]), ""
    except (json.JSONDecodeError, IndexError):
        return {}, (completed.stderr or "无法解析视频元数据 JSON").strip()
_HTML_CHANNEL_PATTERNS = (
    re.compile(r'<link\s+rel="canonical"\s+href="https://www\.youtube\.com/channel/(UC[0-9A-Za-z_-]{22})"'),
    re.compile(r'"externalId"\s*:\s*"(UC[0-9A-Za-z_-]{22})"'),
    re.compile(r'"channelId"\s*:\s*"(UC[0-9A-Za-z_-]{22})"'),
    re.compile(r'"browseId"\s*:\s*"(UC[0-9A-Za-z_-]{22})"'),
)
_OG_TITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
_TITLE_TAG_RE = re.compile(r"<title>([^<]+)</title>")


def resolve_youtube_channel(
    url_or_handle: str,
    *,
    proxy: str = "",
    yt_dlp_bin: str = "yt-dlp",
    timeout: float = 15.0,
) -> dict[str, str]:
    """Resolve any YouTube channel URL / @handle / video URL into `{channel_id, channel_url, name, avatar_url}`."""
    raw = url_or_handle.strip()
    if not raw:
        raise ValueError("请输入 YouTube 频道链接或 @handle")

    # 1) Direct UC... channel ID or /channel/UC... URL
    direct = _CHANNEL_ID_RE.search(raw)
    if direct and ("/channel/" in raw or raw == direct.group(1)):
        cid = direct.group(1)
        url = f"https://www.youtube.com/channel/{cid}"
        name, avatar_url = _fetch_channel_page_meta(url, proxy=proxy, timeout=min(10.0, timeout))
        return {"channel_id": cid, "channel_url": url, "name": name, "avatar_url": avatar_url}

    # Normalize @handle or bare path
    if raw.startswith("@"):
        target_url = f"https://www.youtube.com/{raw}"
    elif not raw.startswith(("http://", "https://")):
        target_url = f"https://www.youtube.com/@{raw.lstrip('@')}"
    else:
        target_url = raw

    is_video_url = bool(parse_youtube_video_id(target_url))

    # 2) Fast HTML scrape for canonical channelId, og:title, and channel avatar
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": BROWSER_HEADERS,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(target_url)
            if resp.status_code < 400 and resp.text:
                body = resp.text
                cid = ""
                for pat in _HTML_CHANNEL_PATTERNS:
                    m = pat.search(body)
                    if m:
                        cid = m.group(1)
                        break
                if cid:
                    chan_url = f"https://www.youtube.com/channel/{cid}"
                    if is_video_url:
                        name, avatar_url = _fetch_channel_page_meta(chan_url, proxy=proxy, timeout=min(10.0, timeout))
                    else:
                        name = _extract_title_from_html(body)
                        avatar_url = extract_avatar_url_from_html(body)
                    return {
                        "channel_id": cid,
                        "channel_url": chan_url,
                        "name": name,
                        "avatar_url": avatar_url,
                    }
    except Exception:  # noqa: BLE001 - fall back to yt-dlp below
        pass

    # 3) Fallback via yt-dlp single JSON probe
    cmd = [yt_dlp_bin, "--dump-single-json", "--playlist-items", "1", "--skip-download", "--no-warnings"]
    cmd.extend(ytdlp_proxy_args(proxy))
    cmd.append(target_url)
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(20.0, timeout),
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if completed.returncode == 0 and completed.stdout.strip():
        try:
            meta = json.loads(completed.stdout.splitlines()[0])
            cid = str(meta.get("channel_id") or meta.get("uploader_id") or "")
            if cid.startswith("UC"):
                name = str(meta.get("channel") or meta.get("uploader") or "")
                chan_url = f"https://www.youtube.com/channel/{cid}"
                avatar_url = pick_avatar_from_ytdlp_meta(meta)
                if not avatar_url:
                    avatar_url = fetch_channel_avatar_url(chan_url, proxy=proxy, timeout=min(10.0, timeout))
                return {
                    "channel_id": cid,
                    "channel_url": chan_url,
                    "name": name,
                    "avatar_url": avatar_url,
                }
        except (json.JSONDecodeError, IndexError):
            pass

    raise ValueError("未能从该链接解析出 YouTube Channel ID，请检查网络/代理或确认链接正确")


def _extract_title_from_html(body: str) -> str:
    m = _OG_TITLE_RE.search(body)
    if m:
        return html.unescape(m.group(1)).strip()
    m2 = _TITLE_TAG_RE.search(body)
    if m2:
        t = html.unescape(m2.group(1)).strip()
        if t.endswith(" - YouTube"):
            t = t[: -len(" - YouTube")].strip()
        return t
    return ""


def _fetch_channel_page_meta(url: str, *, proxy: str = "", timeout: float = 10.0) -> tuple[str, str]:
    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True, "headers": BROWSER_HEADERS}
    apply_httpx_proxy_kwargs(kwargs, proxy)
    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(url)
            if resp.status_code < 400 and resp.text:
                return _extract_title_from_html(resp.text), extract_avatar_url_from_html(resp.text)
    except Exception:  # noqa: BLE001
        pass
    return "", ""


def _fetch_channel_title(url: str, *, proxy: str = "", timeout: float = 8.0) -> str:
    title, _avatar = _fetch_channel_page_meta(url, proxy=proxy, timeout=timeout)
    return title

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
        cookies_file: str = "",
        cooldown_minutes: int = 20,
    ) -> None:
        self.repo = repo
        self.yt_dlp_bin = yt_dlp_bin
        self.proxy = proxy
        self.cookies_file = cookies_file
        self.cooldown_minutes = cooldown_minutes

    def fetch_rss_candidates(self, channel_id: str, timeout: float = 15.0) -> list[DiscoveredVideo]:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        apply_httpx_proxy_kwargs(kwargs, self.proxy)
        with httpx.Client(**kwargs) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return parse_youtube_rss(resp.text)

    def probe_video_metadata(self, video_url: str, timeout: float = 30.0) -> dict[str, Any]:
        """Run `yt-dlp --dump-json --no-playlist --skip-download` for accurate status/duration."""
        cmd = [self.yt_dlp_bin, "--dump-json", "--no-playlist", "--skip-download", "--no-warnings"]
        cmd.extend(ytdlp_proxy_args(self.proxy))
        if self.cookies_file:
            cmd.extend(["--cookies", self.cookies_file])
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
        vtb_created: datetime | None = None
        if vtuber.created_at:
            try:
                vtb_created = datetime.fromisoformat(vtuber.created_at.replace("Z", "+00:00"))
            except ValueError:
                vtb_created = None

        for candidate in candidates:
            if self.repo.get_video_by_external_id("youtube", candidate.video_id) is not None:
                continue

            # Baseline protection: ignore ancient videos published before the channel was added
            if vtb_created is not None and candidate.published_at:
                try:
                    pub_dt = datetime.fromisoformat(candidate.published_at.replace("Z", "+00:00"))
                    if pub_dt < vtb_created - timedelta(hours=1):
                        continue
                except ValueError:
                    pass

            if probe_metadata:
                try:
                    meta = self.probe_video_metadata(candidate.source_url)
                except (OSError, subprocess.SubprocessError):
                    continue
                if meta:
                    candidate.duration_sec = int(meta.get("duration") or 0)
                    candidate.live_status = str(meta.get("live_status") or "")
                    candidate.availability = str(meta.get("availability") or "public")
                    candidate.release_timestamp = meta.get("release_timestamp")
                    candidate.description = str(meta.get("description") or "")
                    if meta.get("title"):
                        candidate.title = str(meta["title"])

            # Do NOT permanently record currently live / upcoming streams as SKIPPED,
            # so they are cleanly picked up on a future poll once the stream ends (`was_live`).
            if candidate.live_status in _SKIP_LIVE_STATUSES:
                continue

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
            try:
                summary[vtuber.name] = self.poll_vtuber(vtuber, probe_metadata=probe_metadata)
            except Exception:  # noqa: BLE001 - isolate single-channel network/RSS failures
                summary[vtuber.name] = []
        return summary
