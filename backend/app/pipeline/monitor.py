"""YouTube channel monitor with deduplication, live/member filtering, and cooldowns."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from ..db.models import VideoStatus, VtuberRecord
from ..db.repository import Repository
from ..system.process import hidden_subprocess_kwargs, run_subprocess_tree
from ..system.proxy import apply_httpx_proxy_kwargs, ytdlp_proxy_args
from .avatar import (
    BROWSER_HEADERS,
    extract_avatar_url_from_html,
    fetch_channel_avatar_url,
    pick_avatar_from_ytdlp_meta,
)
from .voiceprint import detect_collab_vtubers
from .yt_cookies import isolated_youtube_cookies_copy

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


_PLAYER_RESPONSE_RE = re.compile(r"ytInitialPlayerResponse\s*=\s*")
_PERMANENT_PROBE_ERROR_TOKENS = (
    "private video",
    "members-only",
    "join this channel",
    "video unavailable",
    "has been removed",
    "account associated with this video has been terminated",
)


_REAL_SUBPROCESS_RUN = subprocess.run


def _run_cmd(cmd: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run subprocess via process-tree helper in production while honoring test monkeypatches on subprocess.run."""
    if subprocess.run is not _REAL_SUBPROCESS_RUN:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    return run_subprocess_tree(cmd, timeout=timeout)


def _ytdlp_runtime_args(node_bin: str = "") -> list[str]:
    """Attach Node.js JS runtime args for modern yt-dlp YouTube challenge solving when available."""
    node_exec = (node_bin or "").strip() or shutil.which("node") or ""
    if node_exec and Path(node_exec).is_file():
        return ["--js-runtimes", f"node:{node_exec}"]
    return []


def _extract_json_from_ytdlp_stdout(stdout: str) -> dict[str, Any]:
    """Extract the first valid yt-dlp JSON metadata dict from stdout even if warnings preceded it."""
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and (parsed.get("title") or parsed.get("id")):
            return parsed
    return {}


def _extract_player_response_json(html_body: str) -> dict[str, Any]:
    """Extract `ytInitialPlayerResponse` JSON object from a YouTube watch page."""
    m = _PLAYER_RESPONSE_RE.search(html_body or "")
    if not m:
        return {}
    start = html_body.find("{", m.end())
    if start < 0:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(html_body, start)
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def probe_youtube_watch_html(
    video_id: str,
    *,
    proxy: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Lightweight HTTP fallback extracting YouTube title/duration/channel_id/live_status without JS challenge."""
    vid = (video_id or "").strip()
    if len(vid) != 11:
        return {}
    watch_url = f"https://www.youtube.com/watch?v={vid}&hl=en"
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": BROWSER_HEADERS,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    result: dict[str, Any] = {}
    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(watch_url)
            if resp.status_code < 400 and resp.text:
                body = resp.text
                pr = _extract_player_response_json(body)
                vd = pr.get("videoDetails") if isinstance(pr.get("videoDetails"), dict) else {}
                mf_outer = pr.get("microformat") if isinstance(pr.get("microformat"), dict) else {}
                mf = (
                    mf_outer.get("playerMicroformatRenderer")
                    if isinstance(mf_outer.get("playerMicroformatRenderer"), dict)
                    else {}
                )
                ps = pr.get("playabilityStatus") if isinstance(pr.get("playabilityStatus"), dict) else {}
                ps_status = str(ps.get("status") or "").strip().upper()
                ps_reason = str(ps.get("reason") or "").strip().lower()

                title = str(vd.get("title") or "").strip()
                if not title:
                    og_title = _extract_title_from_html(body)
                    if og_title and og_title.lower() != "youtube":
                        title = og_title

                channel_id = str(vd.get("channelId") or mf.get("externalChannelId") or "").strip()
                if not channel_id:
                    for pat in _HTML_CHANNEL_PATTERNS:
                        cm = pat.search(body)
                        if cm:
                            channel_id = cm.group(1)
                            break

                try:
                    duration = int(round(float(vd.get("lengthSeconds") or mf.get("lengthSeconds") or 0)))
                except (TypeError, ValueError):
                    duration = 0

                author = str(vd.get("author") or mf.get("ownerChannelName") or "").strip()
                description = str(vd.get("shortDescription") or "")

                lbd = mf.get("liveBroadcastDetails") if isinstance(mf.get("liveBroadcastDetails"), dict) else {}
                live_status = ""
                if vd.get("isLive") or lbd.get("isLiveNow"):
                    live_status = "is_live"
                elif vd.get("isUpcoming") or ps_status == "LIVE_STREAM_OFFLINE":
                    live_status = "is_upcoming"
                elif vd.get("isLiveContent") and duration > 0:
                    live_status = "was_live"
                elif vd.get("isLiveContent") and duration <= 0:
                    live_status = "post_live"
                elif title:
                    live_status = "not_live"

                availability = "public"
                if any(tok in ps_reason for tok in ("members-only", "join this channel")):
                    availability = "subscriber_only"
                elif "private video" in ps_reason:
                    availability = "private"
                elif ps_status == "LOGIN_REQUIRED":
                    availability = "needs_auth"
                elif ps_status in {"ERROR", "UNPLAYABLE"} and any(
                    tok in ps_reason for tok in ("unavailable", "removed", "terminated", "deleted")
                ):
                    availability = "unavailable"

                upload_date = ""
                publish_raw = str(mf.get("publishDate") or mf.get("uploadDate") or "").strip()
                if len(publish_raw) >= 10 and publish_raw[4] == "-" and publish_raw[7] == "-":
                    upload_date = publish_raw[:10].replace("-", "")
                pub_ts: int | None = None
                if "T" in publish_raw:
                    pub_dt = _parse_iso_datetime(publish_raw)
                    if pub_dt is not None:
                        pub_ts = int(pub_dt.timestamp())

                release_ts: int | None = None
                end_raw = str(lbd.get("endTimestamp") or "").strip()
                if end_raw:
                    end_dt = _parse_iso_datetime(end_raw)
                    if end_dt is not None:
                        release_ts = int(end_dt.timestamp())

                if (
                    title
                    or channel_id
                    or duration > 0
                    or live_status in {"is_live", "is_upcoming", "post_live"}
                    or availability != "public"
                ):
                    result = {
                        "id": vid,
                        "title": title,
                        "description": description,
                        "duration": duration,
                        "channel_id": channel_id,
                        "channel": author,
                        "uploader": author,
                        "upload_date": upload_date,
                        "live_status": live_status,
                        "availability": availability,
                        "webpage_url": f"https://www.youtube.com/watch?v={vid}",
                    }
                    if pub_ts is not None:
                        result["timestamp"] = pub_ts
                    if release_ts is not None:
                        result["release_timestamp"] = release_ts

            if not result.get("title"):
                oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
                oresp = client.get(oembed_url)
                if oresp.status_code < 400:
                    odata = oresp.json()
                    if isinstance(odata, dict) and odata.get("title"):
                        had_watch_meta = bool(result.get("live_status") or result.get("duration") or result.get("channel_id"))
                        result.setdefault("id", vid)
                        result["title"] = str(odata["title"]).strip()
                        if odata.get("author_name") and not result.get("channel"):
                            result["channel"] = str(odata["author_name"]).strip()
                            result["uploader"] = result["channel"]
                        if not had_watch_meta:
                            result["_partial_oembed"] = True
    except Exception:  # noqa: BLE001 - best-effort fallback
        pass
    return result


def probe_single_video_url(
    url: str,
    *,
    yt_dlp_bin: str = "yt-dlp",
    proxy: str = "",
    cookies_file: str = "",
    node_bin: str = "",
    timeout: float = 30.0,
) -> tuple[dict[str, Any], str]:
    """Run `yt-dlp --dump-json --no-playlist --skip-download` for a user-submitted video URL.

    Uses `--ignore-no-formats-error` and Node.js JS runtime when available, and falls back to
    lightweight YouTube HTML/oEmbed metadata when yt-dlp metadata extraction fails transiently.
    Returns `(metadata_dict, stderr_message)`.
    """
    cmd = [
        yt_dlp_bin,
        "--dump-json",
        "--no-playlist",
        "--skip-download",
        "--ignore-no-formats-error",
        "--no-warnings",
    ]
    cmd.extend(ytdlp_proxy_args(proxy))
    stderr_text = ""
    stdout_text = ""
    returncode = -1
    with isolated_youtube_cookies_copy(cookies_file) as isolated_cookies:
        run_cmd = list(cmd)
        if isolated_cookies:
            run_cmd.extend(["--cookies", isolated_cookies])
        run_cmd.extend(_ytdlp_runtime_args(node_bin))
        run_cmd.append(url)
        try:
            completed = _run_cmd(run_cmd, timeout=timeout)
            returncode = completed.returncode
            stdout_text = completed.stdout or ""
            stderr_text = (completed.stderr or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            stderr_text = str(exc)

    parsed = _extract_json_from_ytdlp_stdout(stdout_text)
    if parsed:
        return parsed, "" if returncode == 0 else stderr_text

    # Fast HTTP fallback for YouTube URLs when yt-dlp failed transiently (e.g. JS challenge / timeout)
    yt_vid = parse_youtube_video_id(url)
    low_err = stderr_text.lower()
    if (
        yt_vid
        and not is_live_or_upcoming_error(stderr_text)
        and not any(tok in low_err for tok in _PERMANENT_PROBE_ERROR_TOKENS)
    ):
        html_meta = probe_youtube_watch_html(yt_vid, proxy=proxy, timeout=min(10.0, timeout))
        if html_meta:
            return html_meta, ""

    return {}, stderr_text or "无法解析视频元数据 JSON"


def expand_playlist_video_urls(
    playlist_url: str,
    *,
    yt_dlp_bin: str = "yt-dlp",
    proxy: str = "",
    cookies_file: str = "",
    limit: int = 30,
    timeout: float = 35.0,
) -> tuple[list[str], str]:
    """Expand a YouTube playlist URL into individual watch URLs via `yt-dlp --flat-playlist`."""
    cmd = [
        yt_dlp_bin,
        "--flat-playlist",
        "--dump-json",
        "--playlist-end",
        str(max(1, min(100, int(limit)))),
        "--no-warnings",
    ]
    cmd.extend(ytdlp_proxy_args(proxy))
    with isolated_youtube_cookies_copy(cookies_file) as isolated_cookies:
        run_cmd = list(cmd)
        if isolated_cookies:
            run_cmd.extend(["--cookies", isolated_cookies])
        run_cmd.append(playlist_url)
        try:
            completed = _run_cmd(run_cmd, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return [], str(exc)
    if completed.returncode != 0:
        return [], (completed.stderr or f"yt-dlp exit {completed.returncode}").strip()
    urls: list[str] = []
    seen: set[str] = set()
    for line in completed.stdout.splitlines():
        raw_line = line.strip()
        if not raw_line:
            continue
        try:
            item = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        vid = str(item.get("id") or "").strip()
        entry_url = str(item.get("webpage_url") or item.get("url") or "").strip()
        if vid and len(vid) == 11 and ("youtube" in playlist_url.lower() or "youtu.be" in playlist_url.lower()):
            entry_url = f"https://www.youtube.com/watch?v={vid}"
        if entry_url and entry_url.startswith(("http://", "https://")) and entry_url not in seen:
            seen.add(entry_url)
            urls.append(entry_url)
    return urls, ""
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
    try:
        completed = _run_cmd(cmd, timeout=max(20.0, timeout))
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is not None and completed.returncode == 0 and completed.stdout.strip():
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

_RSS_HEADERS = {
    **BROWSER_HEADERS,
    "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}
_RETRYABLE_RSS_STATUSES = {429, 500, 502, 503, 504}
_HTTP_STATUS_RE = re.compile(r"\b(403|404|429|500|502|503|504)\b")
_BASELINE_SKIPPED_CACHE: dict[tuple[str, int, str, str], bool] = {}
_BASELINE_SKIPPED_LOCK = threading.Lock()
_BASELINE_SKIPPED_CACHE_MAX = 2000

_SKIP_LIVE_STATUSES = {"is_live", "is_upcoming", "post_live"}
_SKIP_AVAILABILITY = {"subscriber_only", "premium_only", "private", "needs_auth"}


def format_poll_error(exc: Exception) -> str:
    """Convert raw network/HTTP exceptions from channel polling into concise Chinese messages."""
    status_code: int | None = None
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status_code = exc.response.status_code

    raw = str(exc or "").strip()
    # Strip httpx's noisy MDN reference footer
    raw = re.sub(r"\s*For more information check:\s*https?://\S+", "", raw, flags=re.IGNORECASE).strip()

    if status_code is None:
        m = _HTTP_STATUS_RE.search(raw)
        if m:
            status_code = int(m.group(1))

    if status_code in {500, 502, 503, 504}:
        return (
            f"YouTube 频道源暂时不可用（HTTP {status_code}，服务端临时波动或代理节点受限），"
            "已自动重试与备用拉取，稍后将继续自动检测。"
        )
    if status_code == 429:
        return "YouTube 请求过于频繁（HTTP 429），建议调大追更间隔或切换代理节点，稍后将自动重试。"
    if status_code == 404:
        return "未找到该 YouTube 频道源（HTTP 404），请确认频道链接或 Channel ID 是否有效。"
    if status_code == 403:
        return "YouTube 拒绝了追更请求（HTTP 403），请检查代理节点或 YouTube Cookies。"

    low = raw.lower()
    if isinstance(exc, httpx.TimeoutException) or "timed out" in low or "timeout" in low:
        return "连接 YouTube 超时，请检查网络或代理状态，稍后将自动重试。"
    if isinstance(exc, (httpx.ConnectError, httpx.ProxyError)) or "proxy" in low:
        return "连接 YouTube 失败（网络或代理不可达），请检查代理配置。"
    return raw[:360] if raw else "追更请求失败，请稍后重试。"


def _extract_published_iso(meta: dict[str, Any]) -> str:
    """Normalize yt-dlp timestamp / release_timestamp / upload_date into a UTC ISO string."""
    for key in ("timestamp", "release_timestamp"):
        val = meta.get(key)
        if val:
            try:
                return datetime.fromtimestamp(float(val), tz=timezone.utc).isoformat().replace("+00:00", "Z")
            except (ValueError, TypeError, OSError):
                continue
    ud = str(meta.get("upload_date") or "").strip()
    if len(ud) == 8 and ud.isdigit():
        return f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}T00:00:00Z"
    return ""


def _parse_iso_datetime(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text = f"{text}T00:00:00+00:00"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_baseline_skipped(db_key: str, vtuber_id: int, created_at: str, video_id: str) -> bool:
    with _BASELINE_SKIPPED_LOCK:
        return bool(_BASELINE_SKIPPED_CACHE.get((db_key, vtuber_id, created_at, video_id)))


def _remember_baseline_skipped(db_key: str, vtuber_id: int, created_at: str, video_id: str) -> None:
    with _BASELINE_SKIPPED_LOCK:
        if len(_BASELINE_SKIPPED_CACHE) >= _BASELINE_SKIPPED_CACHE_MAX:
            _BASELINE_SKIPPED_CACHE.clear()
        _BASELINE_SKIPPED_CACHE[(db_key, vtuber_id, created_at, video_id)] = True

_LIVE_OR_UPCOMING_ERROR_PATTERNS = (
    "this live event will begin",
    "live event will begin",
    "premieres in",
    "this premiere will begin",
    "live stream recording is not available",
    "this live stream recording is not available",
    "live stream is currently live",
    "is currently live",
    "live stream has not started",
    "the live stream has not started",
    "not available while live",
    "live_status=is_live",
    "live_status=is_upcoming",
    "live_status=post_live",
    "尚未开播",
    "尚未开始",
    "正在直播",
    "刚结束转码",
    "待直播结束",
    "回放暂未就绪",
)


def is_live_or_upcoming_error(text: str) -> bool:
    """Return True when an error/message indicates an upcoming, ongoing, or post-live YouTube stream."""
    low = (text or "").strip().lower()
    if not low:
        return False
    return any(pat in low for pat in _LIVE_OR_UPCOMING_ERROR_PATTERNS)


def infer_live_status_from_error(text: str) -> str:
    """Infer `is_upcoming` / `post_live` / `is_live` from a yt-dlp stderr or status message."""
    low = (text or "").strip().lower()
    if any(k in low for k in ("will begin", "premieres in", "not started", "is_upcoming", "尚未开播", "尚未开始")):
        return "is_upcoming"
    if any(k in low for k in ("recording is not available", "post_live", "转码", "刚结束")):
        return "post_live"
    return "is_live"


def friendly_live_wait_message(live_status: str) -> str:
    """Return a concise Chinese waiting message for deferred live/upcoming streams."""
    if live_status == "is_upcoming":
        return "直播尚未开播，待开播并下播生成回放后将自动检测并开始下载"
    if live_status == "post_live":
        return "直播刚结束正在转码，待回放就绪后将自动开始下载"
    if live_status == "is_live":
        return "直播正在进行中，待直播结束生成回放后将自动开始下载"
    return "直播尚未结束或回放暂未就绪，稍后将自动重新检测"


def compute_live_recheck_until(recheck_minutes: int = 10, *, now: datetime | None = None) -> str:
    """Return UTC ISO timestamp for the next automatic live-stream status recheck."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    minutes = max(3, min(30, int(recheck_minutes)))
    return (current + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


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
        source_url = f"https://www.youtube.com/watch?v={vid}"
        for link_el in entry.findall("atom:link", _ATOM_NS):
            href = (link_el.attrib.get("href") or "").strip()
            rel = (link_el.attrib.get("rel") or "").strip().lower()
            if href and (not rel or rel == "alternate") and "/shorts/" in href.lower():
                source_url = href
                break
        results.append(
            DiscoveredVideo(
                video_id=vid,
                title=(title_el.text or "").strip() if title_el is not None else "",
                source_url=source_url,
                published_at=(pub_el.text or "").strip() if pub_el is not None else "",
            )
        )
    return results


def _split_filter_keywords(raw: str) -> list[str]:
    return [tok.strip() for tok in re.split(r"[,，、;；\r\n]+", raw or "") if tok.strip()]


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
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)

    if video.live_status in _SKIP_LIVE_STATUSES:
        return VideoStatus.SKIPPED, "", f"live_status={video.live_status}"

    if video.availability and video.availability not in {"public", "unlisted", ""}:
        if video.availability in _SKIP_AVAILABILITY or "member" in video.availability.lower():
            return VideoStatus.SKIPPED, "", f"availability={video.availability}"

    # Per-VTuber Shorts / minimum duration / title keyword rules
    title_low = (video.title or "").lower()
    url_low = (video.source_url or "").lower()
    if vtuber.skip_shorts:
        is_short = (
            "/shorts/" in url_low
            or "#shorts" in title_low
            or "#short" in title_low
            or (0 < video.duration_sec <= 60)
        )
        if is_short:
            return VideoStatus.SKIPPED, "", "已按规则跳过 Shorts 短视频"

    if vtuber.min_auto_duration_sec > 0 and 0 < video.duration_sec < vtuber.min_auto_duration_sec:
        return (
            VideoStatus.SKIPPED,
            "",
            f"时长 {video.duration_sec}s 短于最短阈值 {vtuber.min_auto_duration_sec}s",
        )

    exclude_kws = _split_filter_keywords(vtuber.title_exclude_keywords)
    for kw in exclude_kws:
        if kw.lower() in title_low:
            return VideoStatus.SKIPPED, "", f"标题命中排除关键词：{kw}"

    include_kws = _split_filter_keywords(vtuber.title_include_keywords)
    if include_kws and not any(kw.lower() in title_low for kw in include_kws):
        return VideoStatus.SKIPPED, "", "标题未命中指定追更关键词"

    # Post-stream cooldown: avoid YouTube transcoding window right after stream ends.
    if video.live_status == "was_live" and cooldown_minutes > 0:
        end_time: datetime | None = None
        if video.release_timestamp:
            end_time = datetime.fromtimestamp(video.release_timestamp, tz=timezone.utc)
        elif video.published_at:
            end_time = _parse_iso_datetime(video.published_at)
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
        node_bin: str = "",
        cooldown_minutes: int = 20,
        live_recheck_minutes: int = 10,
        rss_retries: int = 3,
        rss_backoff_base: float = 0.8,
    ) -> None:
        self.repo = repo
        self.yt_dlp_bin = yt_dlp_bin
        self.proxy = proxy
        self.cookies_file = cookies_file
        self.node_bin = node_bin
        self.cooldown_minutes = cooldown_minutes
        self.live_recheck_minutes = max(3, min(30, int(live_recheck_minutes)))
        self.rss_retries = max(1, int(rss_retries))
        self.rss_backoff_base = max(0.0, float(rss_backoff_base))
        self._last_probe_error: str = ""

    def _fetch_rss_url(self, client: httpx.Client, url: str, *, retries: int | None = None) -> list[DiscoveredVideo]:
        attempts = max(1, self.rss_retries if retries is None else retries)
        for attempt in range(attempts):
            try:
                resp = client.get(url)
            except httpx.TransportError:
                if attempt + 1 < attempts:
                    if self.rss_backoff_base > 0:
                        time.sleep(self.rss_backoff_base * (2**attempt))
                    continue
                raise

            if resp.status_code in _RETRYABLE_RSS_STATUSES and attempt + 1 < attempts:
                delay = self.rss_backoff_base * (2**attempt)
                retry_after = (resp.headers.get("Retry-After") or "").strip()
                if retry_after.isdigit():
                    delay = max(0.2, min(5.0, float(retry_after)))
                if delay > 0:
                    time.sleep(delay)
                continue

            resp.raise_for_status()
            return parse_youtube_rss(resp.text)
        raise RuntimeError("RSS fetch exhausted retries")

    def _fetch_candidates_via_ytdlp(
        self,
        channel_id: str,
        *,
        limit: int = 10,
        timeout: float = 30.0,
    ) -> list[DiscoveredVideo]:
        """Fallback channel discovery via `yt-dlp --flat-playlist` when YouTube RSS returns 503/5xx."""
        targets: list[str] = []
        if channel_id.startswith("UC") and len(channel_id) == 24:
            # Every YouTube channel UC... has a canonical UU... uploads playlist (videos + live VODs)
            targets.append(f"https://www.youtube.com/playlist?list=UU{channel_id[2:]}")
        targets.append(f"https://www.youtube.com/channel/{channel_id}/videos")

        last_err = ""
        for target_url in targets:
            cmd = [
                self.yt_dlp_bin,
                "--flat-playlist",
                "--dump-json",
                "--playlist-end",
                str(max(1, limit)),
                "--no-warnings",
            ]
            cmd.extend(ytdlp_proxy_args(self.proxy))
            with isolated_youtube_cookies_copy(self.cookies_file) as isolated_cookies:
                run_cmd = list(cmd)
                if isolated_cookies:
                    run_cmd.extend(["--cookies", isolated_cookies])
                run_cmd.append(target_url)
                try:
                    completed = _run_cmd(run_cmd, timeout=timeout)
                except (OSError, subprocess.SubprocessError) as exc:
                    last_err = str(exc)
                    continue

            if completed.returncode != 0:
                last_err = (completed.stderr or "").strip() or f"yt-dlp exit {completed.returncode}"
                continue

            results: list[DiscoveredVideo] = []
            seen_ids: set[str] = set()
            for line in completed.stdout.splitlines():
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    item = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                vid = str(item.get("id") or "").strip()
                if not vid or len(vid) != 11 or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                raw_dur = item.get("duration")
                try:
                    dur_sec = int(round(float(raw_dur))) if raw_dur is not None else 0
                except (ValueError, TypeError):
                    dur_sec = 0
                raw_url = str(item.get("webpage_url") or item.get("url") or "").strip()
                cand_url = (
                    f"https://www.youtube.com/shorts/{vid}"
                    if "/shorts/" in raw_url.lower()
                    else f"https://www.youtube.com/watch?v={vid}"
                )
                results.append(
                    DiscoveredVideo(
                        video_id=vid,
                        title=str(item.get("title") or "").strip(),
                        source_url=cand_url,
                        published_at=_extract_published_iso(item),
                        duration_sec=dur_sec,
                        live_status=str(item.get("live_status") or ""),
                        availability=str(item.get("availability") or "public"),
                        release_timestamp=item.get("release_timestamp"),
                        description=str(item.get("description") or ""),
                    )
                )
            return results

        raise RuntimeError(last_err or "yt-dlp fallback failed")

    def fetch_rss_candidates(self, channel_id: str, timeout: float = 15.0) -> list[DiscoveredVideo]:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": True,
            "headers": _RSS_HEADERS,
        }
        apply_httpx_proxy_kwargs(kwargs, self.proxy)
        primary_exc: Exception | None = None

        with httpx.Client(**kwargs) as client:
            try:
                return self._fetch_rss_url(client, url)
            except (httpx.HTTPStatusError, httpx.TransportError, ET.ParseError) as exc:
                primary_exc = exc
                should_fallback = isinstance(exc, (httpx.TransportError, ET.ParseError)) or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response is not None
                    and exc.response.status_code in _RETRYABLE_RSS_STATUSES
                )
                if not should_fallback:
                    raise

            # Secondary Atom RSS via canonical UU... uploads playlist (often healthy even when channel_id shard 503s)
            if channel_id.startswith("UC") and len(channel_id) == 24:
                playlist_rss_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id=UU{channel_id[2:]}"
                try:
                    return self._fetch_rss_url(client, playlist_rss_url, retries=min(2, self.rss_retries))
                except (httpx.HTTPStatusError, httpx.TransportError, ET.ParseError):
                    pass

        # Tertiary fallback via yt-dlp --flat-playlist so YouTube RSS 503 outages stay transparent
        try:
            return self._fetch_candidates_via_ytdlp(channel_id)
        except Exception:  # noqa: BLE001
            if primary_exc is not None:
                raise primary_exc
            raise

    def probe_video_metadata(self, video_url: str, timeout: float = 30.0) -> dict[str, Any]:
        """Run `yt-dlp --dump-json --no-playlist --skip-download` for accurate status/duration."""
        self._last_probe_error = ""
        cmd = [
            self.yt_dlp_bin,
            "--dump-json",
            "--no-playlist",
            "--skip-download",
            "--ignore-no-formats-error",
            "--no-warnings",
        ]
        cmd.extend(ytdlp_proxy_args(self.proxy))
        with isolated_youtube_cookies_copy(self.cookies_file) as isolated_cookies:
            run_cmd = list(cmd)
            if isolated_cookies:
                run_cmd.extend(["--cookies", isolated_cookies])
            run_cmd.extend(_ytdlp_runtime_args(self.node_bin))
            run_cmd.append(video_url)
            try:
                completed = _run_cmd(run_cmd, timeout=timeout)
                stdout = completed.stdout or ""
                stderr = (completed.stderr or "").strip()
            except (OSError, subprocess.SubprocessError) as exc:
                stdout = ""
                stderr = str(exc)
        parsed = _extract_json_from_ytdlp_stdout(stdout)
        if parsed:
            return parsed
        self._last_probe_error = stderr
        if is_live_or_upcoming_error(stderr):
            return {"live_status": infer_live_status_from_error(stderr)}
        yt_vid = parse_youtube_video_id(video_url)
        if yt_vid and not any(tok in stderr.lower() for tok in _PERMANENT_PROBE_ERROR_TOKENS):
            html_meta = probe_youtube_watch_html(yt_vid, proxy=self.proxy, timeout=min(10.0, timeout))
            if html_meta:
                self._last_probe_error = ""
                return html_meta
        return {}

    @staticmethod
    def _is_before_baseline(published_at: str, vtb_created: datetime) -> bool:
        pub_dt = _parse_iso_datetime(published_at)
        if pub_dt is None:
            return False
        raw = (published_at or "").strip()
        # Date-only upload_date timestamps (midnight UTC) must compare by calendar day so
        # videos published the same day the channel was subscribed are never falsely skipped.
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T00:00:00Z)?", raw):
            return pub_dt.date() < vtb_created.date()
        return pub_dt < vtb_created - timedelta(hours=1)

    def poll_vtuber(self, vtuber: VtuberRecord, *, probe_metadata: bool = True) -> list[str]:
        """Poll a single VTuber channel and return newly inserted video IDs."""
        candidates = self.fetch_rss_candidates(vtuber.channel_id)
        inserted: list[str] = []
        all_vtubers = self.repo.list_vtubers()
        vtb_created = _parse_iso_datetime(vtuber.created_at or "")

        db_key = str(self.repo.db.db_path)
        probe_attempted = 0
        probe_failed = 0
        last_probe_err = ""
        for candidate in candidates:
            if self.repo.get_video_by_external_id("youtube", candidate.video_id) is not None:
                continue

            if _is_baseline_skipped(db_key, vtuber.id, vtuber.created_at or "", candidate.video_id):
                continue

            # Skip known live/upcoming items early before spawning yt-dlp probe
            if candidate.live_status in _SKIP_LIVE_STATUSES:
                continue

            # Baseline protection: ignore ancient videos published before the channel was added
            if vtb_created is not None and candidate.published_at:
                if self._is_before_baseline(candidate.published_at, vtb_created):
                    _remember_baseline_skipped(db_key, vtuber.id, vtuber.created_at or "", candidate.video_id)
                    continue

            if probe_metadata:
                self._last_probe_error = ""
                probe_attempted += 1
                try:
                    meta = self.probe_video_metadata(candidate.source_url)
                except (OSError, subprocess.SubprocessError) as exc:
                    probe_failed += 1
                    last_probe_err = str(exc)
                    continue
                if meta and not meta.get("_partial_oembed"):
                    candidate.duration_sec = int(round(float(meta.get("duration") or 0)))
                    candidate.live_status = str(meta.get("live_status") or "")
                    candidate.availability = str(meta.get("availability") or "public")
                    candidate.release_timestamp = meta.get("release_timestamp")
                    candidate.description = str(meta.get("description") or "")
                    if meta.get("title"):
                        candidate.title = str(meta["title"])
                    if not candidate.published_at:
                        candidate.published_at = _extract_published_iso(meta)
                else:
                    # Probe returned empty or partial oEmbed-only data lacking live_status/duration:
                    # skip inserting this cycle so live/private streams aren't mis-enqueued.
                    probe_failed += 1
                    if self._last_probe_error:
                        last_probe_err = self._last_probe_error
                    continue

            # Re-verify baseline protection after probe (essential when fallback candidates lack initial published_at)
            if vtb_created is not None and candidate.published_at:
                if self._is_before_baseline(candidate.published_at, vtb_created):
                    _remember_baseline_skipped(db_key, vtuber.id, vtuber.created_at or "", candidate.video_id)
                    continue

            # Do NOT permanently record currently live / upcoming streams as SKIPPED,
            # so they are cleanly picked up on a future poll once the stream ends (`was_live`).
            if candidate.live_status in _SKIP_LIVE_STATUSES:
                continue

            status, cooldown_until, skip_reason = decide_initial_status(
                candidate,
                vtuber,
                cooldown_minutes=self.cooldown_minutes,
            )
            rec, created = self.repo.upsert_discovered_video(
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
                detected_collab = detect_collab_vtubers(
                    f"{candidate.title}\n{candidate.description}",
                    all_vtubers,
                    host_vtuber_id=vtuber.id,
                )
                if len(detected_collab) >= 2:
                    self.repo.update_video(rec.id, collab_vtuber_ids=detected_collab)
                inserted.append(candidate.video_id)
        if probe_metadata and probe_attempted > 0 and probe_failed == probe_attempted and not inserted:
            hint = f"新视频元数据探测均失败（{probe_failed} 条）：{last_probe_err[:200]}" if last_probe_err else f"新视频元数据探测均未返回有效状态（{probe_failed} 条），稍后自动重试。"
            self.repo.update_vtuber_poll_health(vtuber.id, status="warning", error=hint)
        else:
            self.repo.update_vtuber_poll_health(vtuber.id, status="ok", error="")
        return inserted

    def recover_live_videos(self, *, respect_cooldown: bool = False) -> list[str]:
        """Re-probe FAILED or waiting live/upcoming videos and auto-requeue them once the stream ends."""
        candidates = (
            self.repo.list_videos(status=VideoStatus.FAILED, limit=500)
            + self.repo.list_videos(status=VideoStatus.WAITING_COOLDOWN, limit=500)
        )
        recovered: list[str] = []
        now = datetime.now(timezone.utc)

        for video in candidates:
            if video.platform != "youtube" or not video.source_url.startswith(("http://", "https://")):
                continue
            if video.status == VideoStatus.WAITING_COOLDOWN:
                if video.live_status not in _SKIP_LIVE_STATUSES:
                    continue
                if respect_cooldown and video.cooldown_until:
                    cd_dt = _parse_iso_datetime(video.cooldown_until)
                    if cd_dt is not None and now < cd_dt:
                        continue
            elif video.live_status not in _SKIP_LIVE_STATUSES and not is_live_or_upcoming_error(video.error_msg):
                continue

            self._last_probe_error = ""
            try:
                meta = self.probe_video_metadata(video.source_url)
            except (OSError, subprocess.SubprocessError):
                continue

            # Re-check current DB status before mutating so concurrent manual cancel/retry is never overwritten.
            fresh_video = self.repo.get_video(video.id)
            if fresh_video is None or fresh_video.status not in {VideoStatus.FAILED, VideoStatus.WAITING_COOLDOWN}:
                continue

            probed_live = str(meta.get("live_status") or "") if meta else ""
            availability = str(meta.get("availability") or "public") if meta else "public"
            low_err = (self._last_probe_error or "").lower()
            is_permanent_unavail = (
                availability in _SKIP_AVAILABILITY
                or availability == "unavailable"
                or (not meta and any(tok in low_err for tok in _PERMANENT_PROBE_ERROR_TOKENS))
            )
            if is_permanent_unavail:
                reason = f"直播回放已私密/会员限定或不可用（{availability}）" if availability != "public" else "直播回放已私密、删除或仅限会员，已停止自动重检"
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.SKIPPED,
                    live_status="",
                    cooldown_until="",
                    retry_count=0,
                    next_retry_at="",
                    error_msg=reason,
                )
                continue

            if probed_live in _SKIP_LIVE_STATUSES or is_live_or_upcoming_error(self._last_probe_error):
                next_live = probed_live or infer_live_status_from_error(self._last_probe_error or video.error_msg)
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.WAITING_COOLDOWN,
                    live_status=next_live,
                    cooldown_until=compute_live_recheck_until(self.live_recheck_minutes, now=now),
                    retry_count=0,
                    next_retry_at="",
                    error_msg=friendly_live_wait_message(next_live),
                )
                continue

            # Never promote a live stream to `was_live` on empty or oEmbed-only/incomplete probe results.
            probed_dur = int(round(float(meta.get("duration") or 0))) if meta else 0
            if not meta or meta.get("_partial_oembed") or (not probed_live and probed_dur <= 0):
                keep_live = video.live_status if video.live_status in _SKIP_LIVE_STATUSES else infer_live_status_from_error(video.error_msg)
                self.repo.update_video(
                    video.id,
                    status=VideoStatus.WAITING_COOLDOWN,
                    live_status=keep_live,
                    cooldown_until=compute_live_recheck_until(self.live_recheck_minutes, now=now),
                    retry_count=0,
                    next_retry_at="",
                    error_msg="直播状态暂未完整返回，稍后自动重新检测",
                )
                continue

            discovered = DiscoveredVideo(
                platform=video.platform,
                video_id=video.video_id,
                title=str(meta.get("title") or video.title_orig or video.video_id).strip(),
                source_url=video.source_url,
                published_at=video.published_at,
                duration_sec=probed_dur or video.duration_sec or 0,
                live_status=probed_live or "was_live",
                availability=availability,
                release_timestamp=meta.get("release_timestamp"),
                description=str(meta.get("description") or video.desc_orig or ""),
            )
            vtuber = self.repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
            if vtuber is not None and vtuber.enabled:
                next_status, cooldown_until, skip_reason = decide_initial_status(
                    discovered,
                    vtuber,
                    cooldown_minutes=self.cooldown_minutes,
                    now=now,
                )
                # If stream just transitioned out of live with no release/publish timestamp, still honor cooldown
                if (
                    next_status == VideoStatus.QUEUED_DOWNLOAD
                    and discovered.live_status == "was_live"
                    and self.cooldown_minutes > 0
                    and not discovered.release_timestamp
                    and not discovered.published_at
                ):
                    ready_at = now + timedelta(minutes=self.cooldown_minutes)
                    next_status = VideoStatus.WAITING_COOLDOWN
                    cooldown_until = ready_at.isoformat().replace("+00:00", "Z")
            else:
                # Manually queued / unsubscribed live videos bypass auto-poll keyword/shorts filters
                next_status = VideoStatus.QUEUED_DOWNLOAD
                cooldown_until = ""
                skip_reason = ""
                if discovered.live_status == "was_live" and self.cooldown_minutes > 0:
                    if discovered.release_timestamp:
                        ready_at = datetime.fromtimestamp(discovered.release_timestamp, tz=timezone.utc) + timedelta(
                            minutes=self.cooldown_minutes
                        )
                    else:
                        ready_at = now + timedelta(minutes=self.cooldown_minutes)
                    if now < ready_at:
                        next_status = VideoStatus.WAITING_COOLDOWN
                        cooldown_until = ready_at.isoformat().replace("+00:00", "Z")

            self.repo.update_video(
                video.id,
                title_orig=discovered.title,
                desc_orig=discovered.description,
                duration_sec=discovered.duration_sec,
                live_status=discovered.live_status,
                status=next_status,
                cooldown_until=cooldown_until,
                retry_count=0,
                next_retry_at="",
                error_msg=skip_reason,
            )
            if next_status in {VideoStatus.QUEUED_DOWNLOAD, VideoStatus.WAITING_COOLDOWN}:
                recovered.append(video.video_id)
        return recovered

    def poll_all(self, *, probe_metadata: bool = True) -> dict[str, list[str]]:
        summary: dict[str, list[str]] = {}
        if probe_metadata:
            try:
                recovered = self.recover_live_videos(respect_cooldown=True)
                if recovered:
                    summary["直播回放自动恢复"] = recovered
            except Exception:  # noqa: BLE001 - isolate recovery probe errors
                pass
        self.repo.promote_ready_cooldowns()
        yt_vtubers = [v for v in self.repo.list_vtubers(enabled_only=True) if v.platform == "youtube"]
        for idx, vtuber in enumerate(yt_vtubers):
            if idx > 0 and self.rss_backoff_base > 0:
                time.sleep(min(0.4, self.rss_backoff_base * 0.5))
            try:
                summary[vtuber.name] = self.poll_vtuber(vtuber, probe_metadata=probe_metadata)
            except Exception as exc:  # noqa: BLE001 - isolate single-channel network/RSS failures
                self.repo.update_vtuber_poll_health(vtuber.id, status="error", error=format_poll_error(exc))
                summary[vtuber.name] = []
        return summary
