"""Enumerate installed system fonts on Windows for the ASS subtitle style editor."""

from __future__ import annotations

import re
import sys
import threading
import time

_SUFFIX_RE = re.compile(r"\s*\((?:TrueType|OpenType|All res|VGA res|8514 res|Type 1)\)\s*$", re.IGNORECASE)
_STYLE_WEIGHT_RE = re.compile(
    r"(?:\s+(?:Bold|Italic|Oblique|Light|Regular|Medium|Semi\s*Bold|Demi\s*Bold|Extra\s*Bold|"
    r"Ultra\s*Light|Extra\s*Light|Black|Heavy|Thin|Narrow|Condensed|Extended|Book|Roman))+$",
    re.IGNORECASE,
)

_FONT_CACHE_LOCK = threading.Lock()
_FONT_CACHE_TTL_SEC = 60.0
_FONT_CACHE: tuple[float, list[str]] = (0.0, [])

_PINNED_CJK_FONTS = [
    "Noto Sans SC",
    "Noto Serif SC",
    "Microsoft YaHei",
    "Microsoft YaHei UI",
    "SimHei",
    "SimSun",
    "KaiTi",
    "FangSong",
    "Source Han Sans SC",
    "HarmonyOS Sans SC",
    "PingFang SC",
    "方正准圆_GBK",
    "方正兰亭黑_GBK",
    "Noto Sans JP",
    "Meiryo",
    "Yu Gothic",
    "Arial",
]


def _scan_system_fonts() -> list[str]:
    found: list[str] = []
    seen_lower: set[str] = set()

    def _add(raw_name: str) -> None:
        cleaned = _SUFFIX_RE.sub("", raw_name).strip()
        # Registry entries for TTC collections sometimes separate faces with " & "
        for part in cleaned.split(" & "):
            name = part.strip()
            if not name or name.startswith("@"):
                continue
            # Strip trailing weight/style suffixes (e.g. "Microsoft YaHei Bold" -> "Microsoft YaHei")
            family = _STYLE_WEIGHT_RE.sub("", name).strip() or name
            key = family.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                found.append(family)

    if sys.platform == "win32":
        try:
            import winreg

            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts") as key:
                        idx = 0
                        while True:
                            try:
                                val_name, _val_data, _val_type = winreg.EnumValue(key, idx)
                                idx += 1
                                _add(str(val_name))
                            except OSError:
                                break
                except OSError:
                    continue
        except ImportError:
            pass

    if not found:
        return list(_PINNED_CJK_FONTS)

    found.sort(key=lambda s: s.lower())
    installed_by_lower = {item.lower(): item for item in found}

    # Prioritize commonly used subtitle fonts ONLY when actually installed on this machine
    prioritized: list[str] = []
    prio_lower: set[str] = set()
    for pinned in _PINNED_CJK_FONTS:
        actual = installed_by_lower.get(pinned.lower())
        if actual and pinned.lower() not in prio_lower:
            prioritized.append(actual)
            prio_lower.add(pinned.lower())
    for item in found:
        if item.lower() not in prio_lower:
            prioritized.append(item)
            prio_lower.add(item.lower())
    return prioritized


def list_system_fonts(*, force_refresh: bool = False) -> list[str]:
    """Return a deduplicated list of available font family names with a 60s TTL cache."""
    global _FONT_CACHE
    now = time.monotonic()
    with _FONT_CACHE_LOCK:
        cached_at, cached_fonts = _FONT_CACHE
        if not force_refresh and cached_fonts and (now - cached_at) < _FONT_CACHE_TTL_SEC:
            return list(cached_fonts)
    fonts = _scan_system_fonts()
    with _FONT_CACHE_LOCK:
        _FONT_CACHE = (time.monotonic(), list(fonts))
    return fonts
