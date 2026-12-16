"""ASS stylesheet generator and multi-speaker track colorizer compatible with Nonoka EditDocument."""

from __future__ import annotations

import copy
from typing import Any, Mapping

from pydantic import BaseModel

ASS_FORMAT_HEADER = (
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
    "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
    "Alignment, MarginL, MarginR, MarginV, Encoding"
)


def hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """Convert `#RRGGBB` to ASS `&HAABBGGRR`."""
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {hex_color!r}")
    r = int(cleaned[0:2], 16)
    g = int(cleaned[2:4], 16)
    b = int(cleaned[4:6], 16)
    a = max(0, min(255, alpha))
    return f"&H{a:02X}{b:02X}{g:02X}{r:02X}"


def format_ass_timestamp(seconds: float) -> str:
    """Format seconds as `H:MM:SS.cc` (centiseconds)."""
    total_cs = max(0, int(round(seconds * 100)))
    cs = total_cs % 100
    total_sec = total_cs // 100
    sec = total_sec % 60
    total_min = total_sec // 60
    minutes = total_min % 60
    hours = total_min // 60
    return f"{hours}:{minutes:02d}:{sec:02d}.{cs:02d}"


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as `HH:MM:SS,mmm`."""
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    sec = total_sec % 60
    total_min = total_sec // 60
    minutes = total_min % 60
    hours = total_min // 60
    return f"{hours:02d}:{minutes:02d}:{sec:02d},{ms:03d}"


def _escape_ass_text(text: str) -> str:
    return (
        text.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", r"\N")
        .replace("\n", r"\N")
        .strip()
    )


class StyleProfile(BaseModel):
    font_cn: str = "Noto Sans SC"
    font_jp: str = "Noto Sans JP"
    fontsize_cn: int = 62
    fontsize_jp: int = 38
    color_mode: str = "outline"  # "outline" (white text + oshi outline) | "primary" (oshi text + dark outline)
    margin_v_cn: int = 36
    margin_v_jp: int = 104
    play_res_x: int = 1920
    play_res_y: int = 1080


def _build_style_line(
    name: str,
    *,
    font: str,
    fontsize: int,
    accent_hex: str,
    color_mode: str,
    margin_v: int,
    outline: float,
    bold: int = -1,
) -> str:
    accent = hex_to_ass_color(accent_hex, alpha=0)
    white = "&H00FFFFFF"
    dark_outline = "&H00181818"
    shadow = "&H80000000"
    if color_mode == "primary":
        primary, outline_col = accent, dark_outline
    else:
        primary, outline_col = white, accent
    return (
        f"Style: {name},{font},{fontsize},{primary},&H000000FF,{outline_col},{shadow},"
        f"{bold},0,0,0,100,100,0,0,1,{outline:.1f},1.2,2,40,40,{margin_v},1"
    )


def build_styles_section(
    *,
    primary_color: str,
    secondary_color: str = "#6B7280",
    extra_speaker_colors: Mapping[str, str] | None = None,
    profile: StyleProfile | None = None,
) -> str:
    """Generate a Nonoka-compatible `[V4+ Styles]` stylesheet."""
    prof = profile or StyleProfile()
    lines = ["[V4+ Styles]", ASS_FORMAT_HEADER]

    def _add_pair(cn_name: str, jp_name: str, color_hex: str) -> None:
        lines.append(
            _build_style_line(
                cn_name,
                font=prof.font_cn,
                fontsize=prof.fontsize_cn,
                accent_hex=color_hex,
                color_mode=prof.color_mode,
                margin_v=prof.margin_v_cn,
                outline=3.5,
                bold=-1,
            )
        )
        lines.append(
            _build_style_line(
                jp_name,
                font=prof.font_jp,
                fontsize=prof.fontsize_jp,
                accent_hex=color_hex,
                color_mode=prof.color_mode,
                margin_v=prof.margin_v_jp,
                outline=2.4,
                bold=0,
            )
        )

    # Default Nonoka aliases + explicit main/guest styles
    _add_pair("cn", "origin", primary_color)
    _add_pair("Main_CN", "Main_JP", primary_color)
    _add_pair("Guest_CN", "Guest_JP", secondary_color)

    for style_key, color_hex in (extra_speaker_colors or {}).items():
        safe_key = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in style_key)
        _add_pair(f"Spk_{safe_key}_CN", f"Spk_{safe_key}_JP", color_hex)

    return "\n".join(lines) + "\n"


def colorize_document(
    document: Mapping[str, Any],
    *,
    main_speaker_name: str,
    primary_color: str,
    secondary_color: str = "#6B7280",
    track_speaker_colors: Mapping[str, tuple[str, str]] | None = None,
    profile: StyleProfile | None = None,
    show_source_lane: bool = True,
) -> dict[str, Any]:
    """Return a copy of a Nonoka EditDocument with speaker colors bound to styles.

    `track_speaker_colors` optionally maps `track_id` (e.g. `"diar1"`) -> `(display_name, hex_color)`
    for Phase 4 voiceprint-matched multi-VTB collabs. Unmapped tracks use `Guest_CN` / `Guest_JP`.
    """
    updated = copy.deepcopy(dict(document))

    extra_colors: dict[str, str] = {}
    for track_id, (_disp, color_hex) in (track_speaker_colors or {}).items():
        extra_colors[track_id] = color_hex

    updated["styles"] = build_styles_section(
        primary_color=primary_color,
        secondary_color=secondary_color,
        extra_speaker_colors=extra_colors,
        profile=profile,
    )

    meta = copy.deepcopy(updated.get("track_meta") or {})
    meta["name"] = main_speaker_name
    meta["zh"] = {**(meta.get("zh") or {}), "hidden": False, "style": "Main_CN"}
    meta["ja"] = {**(meta.get("ja") or {}), "hidden": not show_source_lane, "style": "Main_JP"}
    updated["track_meta"] = meta

    tracks = list(updated.get("tracks") or [])
    for track in tracks:
        tid = str(track.get("id") or "")
        if track_speaker_colors and tid in track_speaker_colors:
            disp_name, _color = track_speaker_colors[tid]
            safe_key = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in tid)
            track["name"] = disp_name
            cn_style, jp_style = f"Spk_{safe_key}_CN", f"Spk_{safe_key}_JP"
        else:
            cn_style, jp_style = "Guest_CN", "Guest_JP"
        track["zh"] = {**(track.get("zh") or {}), "hidden": False, "style": cn_style}
        track["ja"] = {**(track.get("ja") or {}), "hidden": not show_source_lane, "style": jp_style}
    updated["tracks"] = tracks
    return updated


def render_document_to_ass(
    document: Mapping[str, Any],
    *,
    title: str = "Auto-Yaki Subtitles",
    profile: StyleProfile | None = None,
) -> str:
    """Compile a colorized Nonoka EditDocument into a complete `.ass` script."""
    prof = profile or StyleProfile()
    styles_block = str(document.get("styles") or "").strip()
    if not styles_block:
        styles_block = build_styles_section(primary_color="#FF7EB6", profile=prof).strip()

    events: list[tuple[float, int, str]] = []

    def _collect(segments: list[Mapping[str, Any]], meta: Mapping[str, Any], track_order: int) -> None:
        zh_meta = meta.get("zh") or {}
        ja_meta = meta.get("ja") or {}
        zh_hidden = bool(zh_meta.get("hidden", False))
        ja_hidden = bool(ja_meta.get("hidden", False))
        zh_style = str(zh_meta.get("style") or "Main_CN")
        ja_style = str(ja_meta.get("style") or "Main_JP")
        speaker_name = str(meta.get("name") or "").replace(",", " ")

        for seg in segments:
            t0 = float(seg.get("t0", 0.0))
            t1 = float(seg.get("t1", t0))
            if t1 <= t0:
                continue
            start_s = format_ass_timestamp(t0)
            end_s = format_ass_timestamp(t1)
            ja_text = _escape_ass_text(str(seg.get("ja") or ""))
            zh_text = _escape_ass_text(str(seg.get("zh") or ""))

            if not ja_hidden and ja_text:
                events.append(
                    (
                        t0,
                        track_order * 2,
                        f"Dialogue: 0,{start_s},{end_s},{ja_style},{speaker_name},0,0,0,,{ja_text}",
                    )
                )
            if not zh_hidden and zh_text:
                events.append(
                    (
                        t0,
                        track_order * 2 + 1,
                        f"Dialogue: 1,{start_s},{end_s},{zh_style},{speaker_name},0,0,0,,{zh_text}",
                    )
                )

    main_meta = document.get("track_meta") or {
        "name": "Main",
        "ja": {"hidden": False, "style": "Main_JP"},
        "zh": {"hidden": False, "style": "Main_CN"},
    }
    _collect(list(document.get("subtitles") or []), main_meta, 0)

    for idx, track in enumerate(document.get("tracks") or [], start=1):
        _collect(list(track.get("segs") or []), track, idx)

    events.sort(key=lambda item: (item[0], item[1]))

    header = "\n".join(
        [
            "[Script Info]",
            f"Title: {title}",
            "ScriptType: v4.00+",
            "WrapStyle: 0",
            "ScaledBorderAndShadow: yes",
            f"PlayResX: {prof.play_res_x}",
            f"PlayResY: {prof.play_res_y}",
            "",
            styles_block,
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    body = "\n".join(line for _, _, line in events)
    return f"{header}\n{body}\n"


def render_document_to_srt(document: Mapping[str, Any], *, bilingual: bool = True) -> str:
    """Export clean SRT archive (preserved even after large video cleanup)."""
    cues: list[tuple[float, float, str, str]] = []
    for seg in document.get("subtitles") or []:
        cues.append(
            (
                float(seg.get("t0", 0.0)),
                float(seg.get("t1", 0.0)),
                str(seg.get("zh") or "").strip(),
                str(seg.get("ja") or "").strip(),
            )
        )
    for track in document.get("tracks") or []:
        for seg in track.get("segs") or []:
            cues.append(
                (
                    float(seg.get("t0", 0.0)),
                    float(seg.get("t1", 0.0)),
                    str(seg.get("zh") or "").strip(),
                    str(seg.get("ja") or "").strip(),
                )
            )
    cues.sort(key=lambda c: (c[0], c[1]))
    blocks: list[str] = []
    idx = 1
    for t0, t1, zh, ja in cues:
        if t1 <= t0:
            continue
        lines = [line for line in ([zh, ja] if bilingual else [zh or ja]) if line]
        if not lines:
            continue
        blocks.append(f"{idx}\n{format_srt_timestamp(t0)} --> {format_srt_timestamp(t1)}\n" + "\n".join(lines))
        idx += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def sample_subtitle_lines(document: Mapping[str, Any], *, max_samples: int = 6) -> list[dict[str, str]]:
    """Pick evenly spaced bilingual samples for review UI & phone push notifications."""
    all_segs: list[Mapping[str, Any]] = list(document.get("subtitles") or [])
    for track in document.get("tracks") or []:
        all_segs.extend(track.get("segs") or [])
    all_segs.sort(key=lambda s: float(s.get("t0", 0.0)))
    valid = [s for s in all_segs if str(s.get("zh") or s.get("ja") or "").strip()]
    if not valid:
        return []
    if len(valid) <= max_samples:
        chosen = valid
    else:
        step = (len(valid) - 1) / max(1, max_samples - 1)
        chosen = [valid[int(round(i * step))] for i in range(max_samples)]
    return [
        {
            "time": format_ass_timestamp(float(s.get("t0", 0.0))),
            "ja": str(s.get("ja") or "").strip(),
            "zh": str(s.get("zh") or "").strip(),
        }
        for s in chosen
    ]
