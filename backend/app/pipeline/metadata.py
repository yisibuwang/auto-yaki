"""LLM title/description translation and Pillow cover badge compositing."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

from ..adapters.base import SubtitleEngineAdapter

_WINDOWS_CJK_FONTS = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\NotoSansSC-Bold.otf",
)


class MetadataResult(BaseModel):
    title_zh: str
    desc_zh: str
    title_zh_raw: str = ""
    summary_zh_raw: str = ""
    used_llm: bool = False


def parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return (255, 126, 182)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def contrasting_text_color(rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
    """WCAG relative luminance heuristic for readable pill badge foreground."""
    r, g, b = rgb
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return (24, 24, 28, 255) if luminance > 170 else (255, 255, 255, 255)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in _WINDOWS_CJK_FONTS:
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_cover_badge(
    source_image: Path,
    output_image: Path,
    *,
    badge_text: str = "",
    accent_hex: str = "#FF7EB6",
    position: str = "top-left",  # top-left | top-right | bottom-left | bottom-right
) -> Path:
    """Normalize cover to 16:9 (1280x720) and optionally composite a rounded pill badge.

    When `badge_text` is blank, outputs a clean 16:9 cover with zero extra stickers or text.
    """
    if not source_image.is_file():
        raise FileNotFoundError(f"Source thumbnail not found: {source_image}")
    output_image.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(source_image) as im:
        base = im.convert("RGBA")
        target_w, target_h = 1280, 720
        src_ratio = base.width / max(1, base.height)
        target_ratio = target_w / target_h
        if abs(src_ratio - target_ratio) > 0.02:
            if src_ratio > target_ratio:
                new_w = int(round(base.height * target_ratio))
                left = (base.width - new_w) // 2
                base = base.crop((left, 0, left + new_w, base.height))
            else:
                new_h = int(round(base.width / target_ratio))
                top = (base.height - new_h) // 2
                base = base.crop((0, top, base.width, top + new_h))
        if (base.width, base.height) != (target_w, target_h):
            base = base.resize((target_w, target_h), Image.Resampling.LANCZOS)

        label = (badge_text or "").strip()
        if not label:
            base.convert("RGB").save(output_image, format="JPEG", quality=92, optimize=True)
            return output_image

        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = _load_font(44)
        bbox = draw.textbbox((0, 0), label, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        pad_x, pad_y = 28, 16
        pill_w = text_w + pad_x * 2
        pill_h = text_h + pad_y * 2
        margin = 32

        if position == "top-right":
            x0, y0 = target_w - margin - pill_w, margin
        elif position == "bottom-left":
            x0, y0 = margin, target_h - margin - pill_h
        elif position == "bottom-right":
            x0, y0 = target_w - margin - pill_w, target_h - margin - pill_h
        else:
            x0, y0 = margin, margin
        x1, y1 = x0 + pill_w, y0 + pill_h

        rgb = parse_hex_rgb(accent_hex)
        # Soft drop shadow
        draw.rounded_rectangle(
            (x0 + 3, y0 + 5, x1 + 3, y1 + 5),
            radius=pill_h // 2,
            fill=(0, 0, 0, 110),
        )
        # Pill body + subtle rim
        draw.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=pill_h // 2,
            fill=(rgb[0], rgb[1], rgb[2], 235),
            outline=(255, 255, 255, 190),
            width=3,
        )
        fg = contrasting_text_color(rgb)
        draw.text((x0 + pad_x - bbox[0], y0 + pad_y - bbox[1]), label, font=font, fill=fg)

        composited = Image.alpha_composite(base, overlay).convert("RGB")
        composited.save(output_image, format="JPEG", quality=92, optimize=True)
    return output_image


def load_info_json(info_json_path: Path | None) -> dict[str, Any]:
    if info_json_path is None or not info_json_path.is_file():
        return {}
    try:
        return json.loads(info_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _normalize_date(published_at: str) -> str:
    raw = (published_at or "").strip()
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return raw[:10]
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return raw


def build_compliant_title(
    translated_title: str,
    *,
    prefix: str = "【AI熟肉】",
    vtuber_name: str = "",
    title_template: str = "",
    orig_title: str = "",
    author: str = "",
    published_at: str = "",
) -> str:
    cleaned_zh = translated_title.strip().replace("\n", " ")
    cleaned_orig = (orig_title or translated_title).strip().replace("\n", " ")
    vtb = vtuber_name.strip()
    pref = prefix.strip()

    if title_template.strip():
        mapping = {
            "prefix": pref,
            "vtuber_name": vtb or author.strip(),
            "title_zh": cleaned_zh or cleaned_orig,
            "orig_title": cleaned_orig,
            "author": author.strip() or vtb,
            "date": _normalize_date(published_at),
        }
        try:
            # Avoid duplicating `{vtuber_name}｜` if `{title_zh}` already contains it
            tpl_str = title_template
            if mapping["vtuber_name"] and mapping["vtuber_name"] in mapping["title_zh"]:
                tpl_str = tpl_str.replace("{vtuber_name}｜", "").replace("{vtuber_name}|", "")
            elif not mapping["vtuber_name"]:
                tpl_str = tpl_str.replace("{vtuber_name}｜", "").replace("{vtuber_name}|", "")
            rendered = tpl_str.format_map(mapping).strip()
            rendered = rendered.replace("｜｜", "｜").strip("｜| ")
            if rendered:
                return rendered[:80]
        except Exception:  # noqa: BLE001 - safe fallback below
            pass

    cleaned = cleaned_zh
    if pref and not cleaned.startswith(pref):
        if vtb and vtb not in cleaned:
            cleaned = f"{pref}{vtb}｜{cleaned}"
        else:
            cleaned = f"{pref}{cleaned}"
    return cleaned[:80]


def build_compliant_description(
    summary_zh: str,
    *,
    source_url: str,
    author: str,
    published_at: str,
    orig_title: str,
    vtuber_name: str = "",
    desc_template: str = "",
) -> str:
    if desc_template.strip():
        mapping = {
            "summary": summary_zh.strip(),
            "orig_title": orig_title,
            "author": author or vtuber_name,
            "published_at": published_at,
            "source_url": source_url,
            "vtuber_name": vtuber_name or author,
        }
        try:
            rendered = desc_template.format_map(mapping).strip()
            if source_url and source_url not in rendered:
                rendered = f"{rendered}\n原链接：{source_url}"
            return rendered[:2000]
        except Exception:  # noqa: BLE001 - fall back to default template on bad format braces
            pass

    lines = []
    if summary_zh.strip():
        lines.append(summary_zh.strip())
        lines.append("")
    lines.extend(
        [
            "──────── 原视频信息 ────────",
            f"原标题：{orig_title}",
            f"原作者：{author}" if author else "",
            f"发布时间：{published_at}" if published_at else "",
            f"原链接：{source_url}",
            "",
            "※ 声明：本视频为转载搬运，字幕由 AI 辅助听译与自动分色生成，非人工精翻；如有错漏欢迎在评论区或弹幕指正。",
        ]
    )
    text = "\n".join(line for line in lines if line is not None)
    return text[:2000]


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first valid JSON object from an LLM response (handling markdown fences & prose)."""
    raw = (text or "").strip()
    if not raw:
        return None
    # 1) Prefer fenced ```json ... ``` block when present
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.IGNORECASE)
    if fence:
        try:
            parsed = json.loads(fence.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    # 2) Direct JSON parse
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # 3) Fallback to outer `{ ... }` span
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def translate_metadata(
    *,
    orig_title: str,
    orig_desc: str,
    source_url: str,
    author: str,
    published_at: str,
    vtuber_name: str = "",
    title_prefix: str = "【AI熟肉】",
    title_template: str = "",
    desc_template: str = "",
    adapter: SubtitleEngineAdapter | None = None,
) -> MetadataResult:
    """Translate YouTube title & description via Nonoka's LLM route, with safe fallback."""
    translated_title = orig_title
    summary_zh = ""
    used_llm = False

    if adapter is not None:
        prompt = (
            "请将下面 VTuber 视频的日文/外文标题和简介翻译为自然流畅的中文，适合 B 站观众阅读。\n"
            "严格返回 JSON 对象，包含两个字符串字段：title_zh（不含【AI熟肉】前缀，不超过55字）和 summary_zh（简洁中文简介，不超过300字）。\n\n"
            f"VTB名称：{vtuber_name or author}\n"
            f"原标题：{orig_title}\n"
            f"原简介：\n{orig_desc[:1500]}"
        )
        try:
            resp = adapter.llm_complete(
                role="lightweight",
                messages=[
                    {"role": "system", "content": "你是专业的 VTuber 熟肉搬运文案助手，只输出合法 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=1024,
                temperature=0.3,
            )
            content = str(resp.get("content") or "").strip()
            parsed = extract_json_object(content)
            if isinstance(parsed, dict):
                if parsed.get("title_zh"):
                    translated_title = str(parsed["title_zh"])
                if parsed.get("summary_zh"):
                    summary_zh = str(parsed["summary_zh"])
                used_llm = True
        except Exception:  # noqa: BLE001 - safe fallback to original title
            pass

    final_title = build_compliant_title(
        translated_title,
        prefix=title_prefix,
        vtuber_name=vtuber_name,
        title_template=title_template,
        orig_title=orig_title,
        author=author or vtuber_name,
        published_at=published_at,
    )
    final_desc = build_compliant_description(
        summary_zh,
        source_url=source_url,
        author=author or vtuber_name,
        published_at=published_at,
        orig_title=orig_title,
        vtuber_name=vtuber_name,
        desc_template=desc_template,
    )
    return MetadataResult(
        title_zh=final_title,
        desc_zh=final_desc,
        title_zh_raw=translated_title.strip(),
        summary_zh_raw=summary_zh.strip(),
        used_llm=used_llm,
    )
