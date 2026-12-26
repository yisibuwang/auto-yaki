"""Unified network proxy resolution supporting `system`, `custom`, and `none` (direct) modes."""

from __future__ import annotations

import re
import sys
import urllib.request
from typing import Any

import httpx

DIRECT_PROXY_SENTINEL = "direct"
_WIN_PROXY_MAP_RE = re.compile(r"^(?:https?|socks\d*h?)=", re.IGNORECASE)


def _normalize_scheme(url: str) -> str:
    if url.lower().startswith("socks://"):
        return "socks5://" + url[len("socks://") :]
    return url


def normalize_proxy_url(raw: str) -> str:
    """Normalize raw Windows registry or user-entered proxy strings into a standard URL."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text.lower() == DIRECT_PROXY_SENTINEL:
        return DIRECT_PROXY_SENTINEL

    # Windows ProxyServer may be formatted as "http=127.0.0.1:7890;https=127.0.0.1:7890;socks=..."
    # Only parse as key=value pairs when formatted that way (do NOT split URLs whose passwords contain ';').
    if _WIN_PROXY_MAP_RE.match(text):
        pairs: dict[str, str] = {}
        for part in text.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                k_low = k.strip().lower()
                v_clean = v.strip()
                if v_clean:
                    pairs[k_low] = v_clean
        for key, scheme in (
            ("https", "http"),
            ("http", "http"),
            ("socks5h", "socks5h"),
            ("socks5", "socks5"),
            ("socks", "socks5"),
        ):
            if key in pairs:
                val = pairs[key]
                return _normalize_scheme(val) if "://" in val else f"{scheme}://{val}"
        return ""

    if "://" not in text:
        return f"http://{text}"
    return _normalize_scheme(text)


def detect_system_proxy() -> str:
    """Detect the currently active OS / environment HTTP(S) proxy URL (or '' if none)."""
    # 1) Direct Windows Internet Settings registry probe (reflects live Clash / v2ray / OS toggle)
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                if int(enabled or 0) == 1:
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                    normalized = normalize_proxy_url(str(server or ""))
                    if normalized and normalized != DIRECT_PROXY_SENTINEL:
                        return normalized
        except OSError:
            pass

    # 2) Fallback to standard environment / OS proxy lookup
    try:
        proxies = urllib.request.getproxies()
        for key in ("https", "http", "all"):
            val = proxies.get(key)
            if val:
                normalized = normalize_proxy_url(str(val))
                if normalized and normalized != DIRECT_PROXY_SENTINEL:
                    return normalized
    except Exception:  # noqa: BLE001
        pass
    return ""


def resolve_proxy_info(repo: Any) -> dict[str, str]:
    """Resolve effective proxy mode, custom value, detected system proxy, and active URL."""
    raw_mode = str(repo.get_setting("proxy_mode", "") or "").strip().lower()
    custom_raw = str(repo.get_setting("proxy", "") or "").strip()

    if raw_mode in {"system", "custom", "none"}:
        mode = raw_mode
    else:
        # Backward compatibility: existing custom proxy stays custom; fresh installs follow system proxy
        mode = "custom" if custom_raw else "system"

    system_proxy = detect_system_proxy()
    custom_proxy = normalize_proxy_url(custom_raw) if custom_raw else ""

    if mode == "none":
        effective = ""
        client_proxy = DIRECT_PROXY_SENTINEL
    elif mode == "custom":
        effective = custom_proxy
        client_proxy = custom_proxy or DIRECT_PROXY_SENTINEL
    else:
        effective = system_proxy
        client_proxy = system_proxy

    return {
        "mode": mode,
        "custom_proxy": custom_raw,
        "system_proxy": system_proxy,
        "effective_proxy": effective,
        "client_proxy": client_proxy,
    }


def resolve_effective_proxy(repo: Any) -> str:
    """Return the proxy parameter to pass into HTTP clients and yt-dlp (`''`, `'http://...'`, or `'direct'`)."""
    return resolve_proxy_info(repo)["client_proxy"]


def is_valid_proxy_url(raw: str) -> bool:
    norm = normalize_proxy_url(raw)
    if not norm or norm.lower() == DIRECT_PROXY_SENTINEL:
        return True
    try:
        parsed = httpx.URL(norm)
        return parsed.scheme.lower() in {"http", "https", "socks5", "socks5h"} and bool(parsed.host)
    except Exception:  # noqa: BLE001
        return False


def apply_httpx_proxy_kwargs(kwargs: dict[str, Any], proxy: str = "") -> dict[str, Any]:
    """Mutate and return `httpx.Client` kwargs honoring `direct`, explicit URL, or default."""
    cleaned = (proxy or "").strip()
    if cleaned.lower() == DIRECT_PROXY_SENTINEL:
        kwargs["trust_env"] = False
    elif cleaned:
        norm = normalize_proxy_url(cleaned)
        if norm and norm.lower() != DIRECT_PROXY_SENTINEL and is_valid_proxy_url(norm):
            kwargs["proxy"] = norm
            kwargs["trust_env"] = False
    return kwargs


def ytdlp_proxy_args(proxy: str = "") -> list[str]:
    """Return `yt-dlp` CLI arguments honoring `direct` (`--proxy ""`) or explicit URL."""
    cleaned = (proxy or "").strip()
    if cleaned.lower() == DIRECT_PROXY_SENTINEL:
        return ["--proxy", ""]
    if cleaned:
        norm = normalize_proxy_url(cleaned)
        if norm and norm.lower() != DIRECT_PROXY_SENTINEL:
            return ["--proxy", norm]
    return []
