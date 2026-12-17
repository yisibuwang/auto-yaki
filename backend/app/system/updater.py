"""GitHub Releases update checker for Auto-Yaki."""

from __future__ import annotations

import re
from typing import Any

import httpx

from .proxy import apply_httpx_proxy_kwargs

APP_VERSION = "V1.0"
GITHUB_REPO = "yisibuwang/auto-yaki"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

_VER_NUM_RE = re.compile(r"\d+")


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    """Normalize version strings like 'V1.0', 'v1.0.0', '1.2.3-beta' into comparable integer tuples."""
    core = raw.strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    nums = [int(n) for n in _VER_NUM_RE.findall(core)]
    if not nums:
        return (0,)
    # Trim trailing zeros so V1.0 == v1.0.0
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    return parse_version_tuple(latest) > parse_version_tuple(current)


def check_github_update(
    *,
    current_version: str = APP_VERSION,
    proxy: str = "",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Query GitHub Releases API for the latest published version of Auto-Yaki."""
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Auto-Yaki/{current_version.lstrip('vV')}",
        },
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)

    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(GITHUB_LATEST_API_URL)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"检查更新失败（请检查网络或代理设置）：{exc}",
        }

    if resp.status_code == 404:
        return {
            "status": "up_to_date",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"当前已是最新版本（{current_version}）。",
        }

    if resp.status_code >= 400:
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"GitHub API 返回状态码 {resp.status_code}，请稍后重试。",
        }

    try:
        data = resp.json()
    except ValueError:
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": "解析 GitHub Release 响应失败。",
        }

    tag = str(data.get("tag_name") or "").strip() or current_version
    release_name = str(data.get("name") or tag).strip()
    release_notes = str(data.get("body") or "").strip()
    release_url = str(data.get("html_url") or GITHUB_RELEASES_URL).strip()
    published_at = str(data.get("published_at") or "").strip()
    has_update = is_newer_version(tag, current_version)

    return {
        "status": "update_available" if has_update else "up_to_date",
        "current_version": current_version,
        "latest_version": tag,
        "has_update": has_update,
        "release_name": release_name,
        "release_notes": release_notes[:2000],
        "release_url": release_url,
        "published_at": published_at,
        "message": (
            f"发现新版本 {tag}（当前 {current_version}），点击前往 GitHub 下载。"
            if has_update
            else f"当前已是最新版本（{current_version}）。"
        ),
    }
