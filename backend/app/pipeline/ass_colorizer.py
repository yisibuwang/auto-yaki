"""ASS stylesheet generator and multi-speaker track colorizer compatible with Nonoka EditDocument."""

from __future__ import annotations

import copy
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field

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


class LaneStyle(BaseModel):
    """Granular ASS typography, color, outline, shadow, and position config for a single lane (zh or ja)."""

    model_config = ConfigDict(extra="ignore")

    visible: bool = True
    font: str = "Noto Sans SC"
    fontsize: int = Field(default=62, ge=12, le=180)
    spacing: float = Field(default=0.0, ge=-10.0, le=40.0)
    bold: bool = True
    italic: bool = False
    underline: bool = False
    strikeout: bool = False
    alignment: int = Field(default=2, ge=1, le=9)  # ASS numpad 1..9
    margin_v: int = Field(default=36, ge=0, le=600)
    margin_lr: int = Field(default=40, ge=0, le=400)
    text_color_mode: str = "fixed"  # "fixed" | "oshi"
    text_color: str = "#FFFFFF"
    outline_color_mode: str = "oshi"  # "oshi" | "fixed"
    outline_color: str = "#181818"
    outline: float = Field(default=3.5, ge=0.0, le=16.0)
    shadow: float = Field(default=1.2, ge=0.0, le=16.0)
    shadow_alpha: int = Field(default=128, ge=0, le=255)
    back_color: str = "#000000"


def default_zh_lane() -> LaneStyle:
    return LaneStyle(
        visible=True,
        font="Noto Sans SC",
        fontsize=62,
        spacing=0.0,
        bold=True,
        alignment=2,
        margin_v=36,
        margin_lr=40,
        text_color_mode="fixed",
        text_color="#FFFFFF",
        outline_color_mode="oshi",
        outline_color="#181818",
        outline=3.5,
        shadow=1.2,
        shadow_alpha=128,
        back_color="#000000",
    )


def default_ja_lane() -> LaneStyle:
    return LaneStyle(
        visible=True,
        font="Noto Sans JP",
        fontsize=38,
        spacing=0.0,
        bold=False,
        alignment=2,
        margin_v=104,
        margin_lr=40,
        text_color_mode="fixed",
        text_color="#FFFFFF",
        outline_color_mode="oshi",
        outline_color="#181818",
        outline=2.4,
        shadow=1.2,
        shadow_alpha=128,
        back_color="#000000",
    )


class StyleProfile(BaseModel):
    """Unified subtitle style configuration (supports both granular `zh`/`ja` lanes and legacy flat fields)."""

    model_config = ConfigDict(extra="ignore")

    # Legacy flat fields (kept for full backward compatibility)
    font_cn: str = "Noto Sans SC"
    font_jp: str = "Noto Sans JP"
    fontsize_cn: int = 62
    fontsize_jp: int = 38
    color_mode: str = "outline"  # "outline" (white text + oshi outline) | "primary" (oshi text + dark outline)
    margin_v_cn: int = 36
    margin_v_jp: int = 104
    play_res_x: int = 1920
    play_res_y: int = 1080
    # Granular per-lane overrides
    zh: LaneStyle | None = None
    ja: LaneStyle | None = None

    def resolve_lanes(self, *, show_source_lane: bool | None = None) -> tuple[LaneStyle, LaneStyle]:
        """Resolve effective `(zh_lane, ja_lane)` from granular settings or legacy flat fields."""
        if self.zh is not None:
            zh_lane = self.zh
        else:
            use_oshi_text = self.color_mode == "primary"
            zh_lane = LaneStyle(
                visible=True,
                font=self.font_cn,
                fontsize=self.fontsize_cn,
                bold=True,
                alignment=2,
                margin_v=self.margin_v_cn,
                margin_lr=40,
                text_color_mode="oshi" if use_oshi_text else "fixed",
                text_color="#FFFFFF",
                outline_color_mode="fixed" if use_oshi_text else "oshi",
                outline_color="#181818",
                outline=3.5,
                shadow=1.2,
                shadow_alpha=128,
            )

        if self.ja is not None:
            ja_lane = self.ja
            if show_source_lane is False and self.ja.visible:
                # Honor explicit caller override only when granular `ja` was not explicitly saved
                ja_lane = self.ja
        else:
            use_oshi_text = self.color_mode == "primary"
            ja_lane = LaneStyle(
                visible=True if show_source_lane is None else bool(show_source_lane),
                font=self.font_jp,
                fontsize=self.fontsize_jp,
                bold=False,
                alignment=2,
                margin_v=self.margin_v_jp,
                margin_lr=40,
                text_color_mode="oshi" if use_oshi_text else "fixed",
                text_color="#FFFFFF",
                outline_color_mode="fixed" if use_oshi_text else "oshi",
                outline_color="#181818",
                outline=2.4,
                shadow=1.2,
                shadow_alpha=128,
            )
        return zh_lane, ja_lane


def _safe_ass_color(hex_color: str, fallback_hex: str, alpha: int = 0) -> str:
    try:
        return hex_to_ass_color(hex_color, alpha=alpha)
    except ValueError:
        return hex_to_ass_color(fallback_hex, alpha=alpha)


def _build_lane_style_line(name: str, lane: LaneStyle, *, accent_hex: str) -> str:
    accent = _safe_ass_color(accent_hex, "#FF7EB6", alpha=0)
    primary = (
        accent
        if lane.text_color_mode == "oshi"
        else _safe_ass_color(lane.text_color, "#FFFFFF", alpha=0)
    )
    outline_col = (
        accent
        if lane.outline_color_mode == "oshi"
        else _safe_ass_color(lane.outline_color, "#181818", alpha=0)
    )
    back_col = _safe_ass_color(lane.back_color, "#000000", alpha=lane.shadow_alpha)
    bold_flag = -1 if lane.bold else 0
    italic_flag = -1 if lane.italic else 0
    underline_flag = -1 if lane.underline else 0
    strike_flag = -1 if lane.strikeout else 0
    spacing_str = f"{lane.spacing:g}" if lane.spacing != 0 else "0"
    return (
        f"Style: {name},{lane.font},{lane.fontsize},{primary},&H000000FF,{outline_col},{back_col},"
        f"{bold_flag},{italic_flag},{underline_flag},{strike_flag},100,100,{spacing_str},0,1,"
        f"{lane.outline:.1f},{lane.shadow:.1f},{lane.alignment},{lane.margin_lr},{lane.margin_lr},{lane.margin_v},1"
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
    zh_lane, ja_lane = prof.resolve_lanes()
    lines = ["[V4+ Styles]", ASS_FORMAT_HEADER]

    def _add_pair(cn_name: str, jp_name: str, color_hex: str) -> None:
        lines.append(_build_lane_style_line(cn_name, zh_lane, accent_hex=color_hex))
        lines.append(_build_lane_style_line(jp_name, ja_lane, accent_hex=color_hex))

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
    show_source_lane: bool | None = None,
) -> dict[str, Any]:
    """Return a copy of a Nonoka EditDocument with speaker colors & granular lane visibility bound to styles."""
    prof = profile or StyleProfile()
    zh_lane, ja_lane = prof.resolve_lanes(show_source_lane=show_source_lane)
    zh_hidden = not zh_lane.visible
    ja_hidden = not ja_lane.visible

    updated = copy.deepcopy(dict(document))

    extra_colors: dict[str, str] = {}
    for track_id, (_disp, color_hex) in (track_speaker_colors or {}).items():
        extra_colors[track_id] = color_hex

    generated_styles = build_styles_section(
        primary_color=primary_color,
        secondary_color=secondary_color,
        extra_speaker_colors=extra_colors,
        profile=prof,
    )
    # Preserve non-conflicting existing styles (e.g. Nonoka OCR screen-text styles)
    generated_names = {
        ln.split(":", 1)[1].split(",", 1)[0].strip()
        for ln in generated_styles.splitlines()
        if ln.startswith("Style:")
    }
    preserved_lines: list[str] = []
    for raw_ln in str(document.get("styles") or "").splitlines():
        if raw_ln.startswith("Style:"):
            sname = raw_ln.split(":", 1)[1].split(",", 1)[0].strip()
            if sname and sname not in generated_names:
                preserved_lines.append(raw_ln)
    if preserved_lines:
        generated_styles = generated_styles.rstrip("\n") + "\n" + "\n".join(preserved_lines) + "\n"
    updated["styles"] = generated_styles

    meta = copy.deepcopy(updated.get("track_meta") or {})
    meta["name"] = main_speaker_name
    meta["zh"] = {**(meta.get("zh") or {}), "hidden": zh_hidden, "style": "Main_CN"}
    meta["ja"] = {**(meta.get("ja") or {}), "hidden": ja_hidden, "style": "Main_JP"}
    updated["track_meta"] = meta

    tracks = list(updated.get("tracks") or [])
    for track in tracks:
        tid = str(track.get("id") or "")
        # Keep Nonoka on-screen text OCR tracks untouched so their positioning/styles stay intact
        if tid.startswith("ocr"):
            continue
        if track_speaker_colors and tid in track_speaker_colors:
            disp_name, _color = track_speaker_colors[tid]
            safe_key = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in tid)
            track["name"] = disp_name
            cn_style, jp_style = f"Spk_{safe_key}_CN", f"Spk_{safe_key}_JP"
        else:
            cn_style, jp_style = "Guest_CN", "Guest_JP"
        track["zh"] = {**(track.get("zh") or {}), "hidden": zh_hidden, "style": cn_style}
        track["ja"] = {**(track.get("ja") or {}), "hidden": ja_hidden, "style": jp_style}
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

    _collect(list(document.get("subtitles") or []), document.get("track_meta") or {}, 0)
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
    """Compile a Nonoka EditDocument into a standard UTF-8 `.srt` subtitle file."""
    rows: list[tuple[float, float, str, str]] = []

    def _gather(segments: list[Mapping[str, Any]]) -> None:
        for seg in segments:
            t0 = float(seg.get("t0", 0.0))
            t1 = float(seg.get("t1", t0))
            if t1 <= t0:
                continue
            rows.append((t0, t1, str(seg.get("zh") or "").strip(), str(seg.get("ja") or "").strip()))

    _gather(list(document.get("subtitles") or []))
    for track in document.get("tracks") or []:
        _gather(list(track.get("segs") or []))

    rows.sort(key=lambda item: item[0])
    blocks: list[str] = []
    index = 1
    for t0, t1, zh, ja in rows:
        if bilingual:
            text = "\n".join(part for part in (zh, ja) if part)
        else:
            text = zh or ja
        if not text:
            continue
        blocks.append(f"{index}\n{format_srt_timestamp(t0)} --> {format_srt_timestamp(t1)}\n{text}")
        index += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def sample_subtitle_lines(document: Mapping[str, Any], max_samples: int = 8) -> list[dict[str, str]]:
    """Extract evenly spaced subtitle samples for mobile notification & review workbench."""
    all_segs: list[dict[str, Any]] = list(document.get("subtitles") or [])
    for track in document.get("tracks") or []:
        all_segs.extend(track.get("segs") or [])
    all_segs.sort(key=lambda s: float(s.get("t0", 0.0)))
    if not all_segs:
        return []
    step = max(1, len(all_segs) // max(1, max_samples))
    picked = all_segs[::step][:max_samples]
    return [
        {
            "time": format_ass_timestamp(float(seg.get("t0", 0.0))),
            "ja": str(seg.get("ja") or "").strip(),
            "zh": str(seg.get("zh") or "").strip(),
        }
        for seg in picked
    ]
