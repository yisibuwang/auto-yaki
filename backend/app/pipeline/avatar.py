"""YouTube channel avatar discovery, safe preview proxying, and local caching for VTB profiles."""

from __future__ import annotations

import html
import io
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image

from ..system.process import hidden_subprocess_kwargs, run_subprocess_tree
from ..system.proxy import apply_httpx_proxy_kwargs, ytdlp_proxy_args

_REAL_SUBPROCESS_RUN = subprocess.run

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "ja,zh-CN;q=0.9,en;q=0.8",
    # Skip the EU cookie-consent interstitial so the real channel HTML is returned
    "Cookie": "SOCS=CAI; CONSENT=YES+1",
}

_OG_IMAGE_RE = re.compile(r'<meta\s+property="og:image"\s+content="([^"]+)"', re.IGNORECASE)
_LINK_IMAGE_RE = re.compile(r'<link\s+itemprop="thumbnailUrl"\s+href="([^"]+)"', re.IGNORECASE)
_JSON_AVATAR_RE = re.compile(r'"avatar"\s*:\s*\{\s*"thumbnails"\s*:\s*\[\s*\{\s*"url"\s*:\s*"([^"]+)"')
_SIZE_SUFFIX_RE = re.compile(r"=s\d+[^/?#]*$")

# Only Google image CDNs are ever fetched through the preview proxy (prevents SSRF to local services)
_ALLOWED_AVATAR_HOST_SUFFIXES = (".ggpht.com", ".googleusercontent.com", ".ytimg.com")

AVATAR_SIZE = 256
AVATAR_MAX_BYTES = 8 * 1024 * 1024
AVATAR_REFRESH_AGE_SEC = 7 * 24 * 3600


def is_allowed_avatar_host(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    return any(host == s.lstrip(".") or host.endswith(s) for s in _ALLOWED_AVATAR_HOST_SUFFIXES)


def normalize_avatar_url(url: str, size: int = AVATAR_SIZE) -> str:
    """Normalize protocol-relative / oversized yt3 avatar URLs to a crisp square of `size` px."""
    clean = html.unescape((url or "").strip())
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = "https:" + clean
    if not clean.startswith(("http://", "https://")):
        return ""
    host = (urlparse(clean).hostname or "").lower()
    if host.startswith("yt3.") and _SIZE_SUFFIX_RE.search(clean):
        clean = _SIZE_SUFFIX_RE.sub(f"=s{int(size)}-c-k-c0x00ffffff-no-rj", clean)
    return clean


def extract_avatar_url_from_html(body: str) -> str:
    """Extract the channel avatar from YouTube channel page HTML (og:image > ytInitialData avatar)."""
    for pat in (_OG_IMAGE_RE, _JSON_AVATAR_RE, _LINK_IMAGE_RE):
        m = pat.search(body or "")
        if m:
            raw = m.group(1).replace("\\u0026", "&").replace("\\/", "/")
            url = normalize_avatar_url(raw)
            if url:
                return url
    return ""


def pick_avatar_from_ytdlp_meta(meta: dict[str, Any]) -> str:
    """Pick the best square avatar from a yt-dlp channel JSON `thumbnails` list."""
    thumbs = meta.get("thumbnails") or []
    if not isinstance(thumbs, list):
        return ""
    best = ""
    best_score = -1
    for t in thumbs:
        if not isinstance(t, dict) or not t.get("url"):
            continue
        tid = str(t.get("id") or "")
        w = int(t.get("width") or 0)
        h = int(t.get("height") or 0)
        if tid == "avatar_uncropped":
            return normalize_avatar_url(str(t["url"]))
        if w and h and w == h:
            score = w
            if score > best_score:
                best_score = score
                best = str(t["url"])
    return normalize_avatar_url(best) if best else ""


def fetch_channel_avatar_url(
    channel_url: str,
    *,
    proxy: str = "",
    yt_dlp_bin: str = "",
    timeout: float = 15.0,
) -> str:
    """Resolve a channel homepage URL into its avatar image URL (HTML scrape, then yt-dlp fallback)."""
    target = (channel_url or "").strip()
    if not target:
        return ""
    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True, "headers": BROWSER_HEADERS}
    apply_httpx_proxy_kwargs(kwargs, proxy)
    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(target)
            if resp.status_code < 400 and resp.text:
                found = extract_avatar_url_from_html(resp.text)
                if found:
                    return found
    except Exception:  # noqa: BLE001 - fall back to yt-dlp
        pass

    if yt_dlp_bin:
        cmd = [
            yt_dlp_bin,
            "--dump-single-json",
            "--flat-playlist",
            "--playlist-items",
            "0",
            "--skip-download",
            "--no-warnings",
        ]
        cmd.extend(ytdlp_proxy_args(proxy))
        cmd.append(target)
        try:
            if subprocess.run is not _REAL_SUBPROCESS_RUN:
                completed = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=max(30.0, timeout),
                    check=False,
                    **hidden_subprocess_kwargs(),
                )
            else:
                completed = run_subprocess_tree(cmd, timeout=max(30.0, timeout))
            if completed.returncode == 0 and completed.stdout.strip():
                return pick_avatar_from_ytdlp_meta(json.loads(completed.stdout.splitlines()[0]))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, IndexError, ValueError):
            pass
    return ""


def download_image_bytes(url: str, *, proxy: str = "", timeout: float = 15.0) -> tuple[bytes, str]:
    """Download an avatar image from an allow-listed Google CDN host with pre-hop SSRF & size guards."""
    current_url = (url or "").strip()
    if not is_allowed_avatar_host(current_url):
        raise ValueError("仅允许加载 YouTube 官方头像 CDN 图片")
    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": False, "headers": BROWSER_HEADERS}
    apply_httpx_proxy_kwargs(kwargs, proxy)
    data = bytearray()
    ctype = "image/jpeg"
    with httpx.Client(**kwargs) as client:
        for _hop in range(5):
            if not is_allowed_avatar_host(current_url):
                raise ValueError("头像地址被重定向到非 YouTube CDN 域名")
            with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        raise ValueError("头像重定向缺少目标地址")
                    current_url = urljoin(current_url, loc)
                    continue
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip() or "image/jpeg"
                if not ctype.startswith("image/"):
                    raise ValueError(f"头像地址返回的不是图片（{ctype}）")
                data = bytearray()
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    data.extend(chunk)
                    if len(data) > AVATAR_MAX_BYTES:
                        raise ValueError("头像图片体积超过上限")
                break
        else:
            raise ValueError("头像地址重定向次数过多")
    if not data:
        raise ValueError("头像图片为空")
    return bytes(data), ctype


def save_square_avatar(data: bytes, dest: Path, size: int = AVATAR_SIZE) -> Path:
    """Validate, center-crop to square, resize, and atomically save the avatar as PNG."""
    with Image.open(io.BytesIO(data)) as img:
        img.load()
        rgba = img.convert("RGBA")
    w, h = rgba.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    square = rgba.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        square.save(tmp, format="PNG", optimize=True)
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                tmp.replace(dest)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.04 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dest


def avatar_path_for(avatars_dir: Path, vtuber_id: int) -> Path:
    return avatars_dir / f"vtb_{int(vtuber_id)}.png"


def cache_vtuber_avatar(
    *,
    repo: Any,
    avatars_dir: Path,
    vtuber_id: int,
    proxy: str = "",
    yt_dlp_bin: str = "",
    avatar_url: str = "",
) -> dict[str, Any]:
    """Resolve (if needed) + download + cache one VTB avatar and persist `avatar_url`.

    Returns `{"ok": bool, "avatar_url": str, "error": str}`.
    """
    from ..db.models import VtuberUpdate  # local import avoids a cycle at module import time

    vtb = repo.get_vtuber(vtuber_id)
    if vtb is None:
        return {"ok": False, "avatar_url": "", "error": "VTuber not found"}
    dest = avatar_path_for(avatars_dir, vtuber_id)
    hint = normalize_avatar_url(avatar_url) if avatar_url else ""
    candidates: list[str] = [hint] if hint and is_allowed_avatar_host(hint) else []
    last_error = ""
    url = ""
    for attempt in range(2):
        if attempt == 1 or not candidates:
            # Stored/hinted URL missing or expired -> re-resolve from the channel homepage
            fresh = fetch_channel_avatar_url(vtb.channel_url, proxy=proxy, yt_dlp_bin=yt_dlp_bin)
            if not fresh or fresh in candidates:
                break
            candidates.append(fresh)
        url = candidates[-1]
        try:
            data, _ctype = download_image_bytes(url, proxy=proxy)
            save_square_avatar(data, dest)
            last_error = ""
            break
        except Exception as exc:  # noqa: BLE001
            last_error = f"头像下载失败：{exc}"
            url = ""
    if not url:
        return {
            "ok": False,
            "avatar_url": "",
            "error": last_error or "未能从频道主页解析到头像（请检查网络/代理）",
        }
    if vtb.avatar_url != url:
        repo.update_vtuber(vtuber_id, VtuberUpdate(avatar_url=url))
    return {"ok": True, "avatar_url": url, "error": ""}


def backfill_missing_avatars(
    *,
    repo: Any,
    avatars_dir: Path,
    proxy_resolver: Callable[[], str],
    yt_dlp_resolver: Callable[[], str] | None = None,
    on_updated: Callable[[int], None] | None = None,
    stop_event: threading.Event | None = None,
    max_age_sec: int = AVATAR_REFRESH_AGE_SEC,
) -> int:
    """Cache avatars that are missing or older than `max_age_sec` (VTBs occasionally change avatars)."""
    updated = 0
    now = time.time()
    for vtb in repo.list_vtubers():
        if stop_event is not None and stop_event.is_set():
            break
        path = avatar_path_for(avatars_dir, vtb.id)
        existed = False
        try:
            existed = path.is_file()
            fresh = existed and (now - path.stat().st_mtime) < max_age_sec
        except OSError:
            fresh = False
        if fresh:
            continue
        res = cache_vtuber_avatar(
            repo=repo,
            avatars_dir=avatars_dir,
            vtuber_id=vtb.id,
            proxy=proxy_resolver(),
            yt_dlp_bin=yt_dlp_resolver() if yt_dlp_resolver else "",
            avatar_url="" if existed else vtb.avatar_url,
        )
        if res["ok"]:
            updated += 1
            if on_updated is not None:
                on_updated(vtb.id)
    return updated
