"""Enumerate installed system fonts on Windows for the ASS subtitle style editor."""

from __future__ import annotations

import re
import sys
from functools import lru_cache

_SUFFIX_RE = re.compile(r"\s*\((?:TrueType|OpenType|All res|VGA res|8514 res|Type 1)\)\s*$", re.IGNORECASE)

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


@lru_cache(maxsize=1)
def list_system_fonts() -> list[str]:
    """Return a deduplicated list of available font family names (Windows Registry + safe CJK defaults)."""
    found: list[str] = []
    seen_lower: set[str] = set()

    def _add(raw_name: str) -> None:
        cleaned = _SUFFIX_RE.sub("", raw_name).strip()
        # Registry entries for TTC collections sometimes separate faces with " & "
        for part in cleaned.split(" & "):
            name = part.strip()
            if not name or name.startswith("@"):
                continue
            key = name.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                found.append(name)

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

    found.sort(key=lambda s: s.lower())

    # Surface commonly used subtitle fonts first while keeping all installed fonts selectable
    prioritized: list[str] = []
    prio_lower: set[str] = set()
    for pinned in _PINNED_CJK_FONTS:
        prioritized.append(pinned)
        prio_lower.add(pinned.lower())
    for item in found:
        if item.lower() not in prio_lower:
            prioritized.append(item)
            prio_lower.add(item.lower())
    return prioritized
