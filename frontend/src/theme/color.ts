/**
 * MD3 Perceptual Tonal Palette Helpers (HCT-inspired WCAG AA contrast derivation)
 * Derives both light and dark container/on-container color roles from any VTuber oshi hex color.
 */
import type React from "react";

export function parseHex(hex: string): [number, number, number] {
  const clean = (hex || "#FF7EB6").replace("#", "").trim();
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) return [255, 126, 182];
  return [
    parseInt(clean.slice(0, 2), 16),
    parseInt(clean.slice(2, 4), 16),
    parseInt(clean.slice(4, 6), 16),
  ];
}

function toLinear(c: number): number {
  const v = c / 255;
  return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
}

function relativeLuminance(r: number, g: number, b: number): number {
  return 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);
}

function contrastRatio(rgb1: [number, number, number], rgb2: [number, number, number]): number {
  const l1 = relativeLuminance(...rgb1);
  const l2 = relativeLuminance(...rgb2);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  const rn = r / 255;
  const gn = g / 255;
  const bn = b / 255;
  const max = Math.max(rn, gn, bn);
  const min = Math.min(rn, gn, bn);
  const l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h = 0;
  if (max === rn) h = (gn - bn) / d + (gn < bn ? 6 : 0);
  else if (max === gn) h = (bn - rn) / d + 2;
  else h = (rn - gn) / d + 4;
  return [h / 6, s, l];
}

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  if (s === 0) {
    const v = Math.round(l * 255);
    return [v, v, v];
  }
  const hue2rgb = (p: number, q: number, t: number) => {
    let tt = t;
    if (tt < 0) tt += 1;
    if (tt > 1) tt -= 1;
    if (tt < 1 / 6) return p + (q - p) * 6 * tt;
    if (tt < 1 / 2) return q;
    if (tt < 2 / 3) return p + (q - p) * (2 / 3 - tt) * 6;
    return p;
  };
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const p = 2 * l - q;
  return [
    Math.round(hue2rgb(p, q, h + 1 / 3) * 255),
    Math.round(hue2rgb(p, q, h) * 255),
    Math.round(hue2rgb(p, q, h - 1 / 3) * 255),
  ];
}

function rgbCss(rgb: [number, number, number]): string {
  return `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`;
}

/**
 * Generates CSS custom properties consumed by `.md-oshi-pill` so the tonal container
 * automatically adapts between Light & Dark themes while guaranteeing WCAG AA (>= 4.5:1) contrast.
 */
export function oshiTonalVars(hex: string): React.CSSProperties {
  const [r, g, b] = parseHex(hex);
  const [h, rawS] = rgbToHsl(r, g, b);
  const s = rawS < 0.05 ? 0 : Math.min(0.85, Math.max(0.28, rawS));

  // Light theme tonal pair (MD3 Tone 90 container / Tone 15-25 on-container)
  const lightBg = hslToRgb(h, Math.min(0.75, s), 0.91);
  let lightFgL = 0.24;
  let lightFg = hslToRgb(h, Math.min(0.8, s), lightFgL);
  while (contrastRatio(lightBg, lightFg) < 5.2 && lightFgL > 0.08) {
    lightFgL -= 0.03;
    lightFg = hslToRgb(h, Math.min(0.8, s), lightFgL);
  }
  const lightBorder = hslToRgb(h, Math.min(0.65, s), 0.74);

  // Dark theme tonal pair (MD3 Tone 25 container / Tone 90 on-container)
  const darkBg = hslToRgb(h, Math.min(0.58, s), 0.24);
  let darkFgL = 0.86;
  let darkFg = hslToRgb(h, Math.min(0.75, s), darkFgL);
  while (contrastRatio(darkBg, darkFg) < 5.2 && darkFgL < 0.96) {
    darkFgL += 0.03;
    darkFg = hslToRgb(h, Math.min(0.75, s), darkFgL);
  }
  const darkBorder = hslToRgb(h, Math.min(0.55, s), 0.44);

  return {
    ["--oshi-bg-light" as string]: rgbCss(lightBg),
    ["--oshi-fg-light" as string]: rgbCss(lightFg),
    ["--oshi-border-light" as string]: rgbCss(lightBorder),
    ["--oshi-bg-dark" as string]: rgbCss(darkBg),
    ["--oshi-fg-dark" as string]: rgbCss(darkFg),
    ["--oshi-border-dark" as string]: rgbCss(darkBorder),
  };
}

/**
 * Pick an accessible foreground color (#111116 or #ffffff) over a solid oshi accent fill (e.g. Avatar initial).
 */
export function oshiOnSolidColor(hex: string): string {
  const rgb = parseHex(hex);
  const whiteContrast = contrastRatio(rgb, [255, 255, 255]);
  const darkContrast = contrastRatio(rgb, [17, 17, 22]);
  return whiteContrast >= darkContrast ? "#ffffff" : "#111116";
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(val >= 10 || idx <= 1 ? 1 : 2)} ${units[idx]}`;
}

export function formatDuration(sec: number): string {
  if (!sec || sec <= 0 || !Number.isFinite(sec)) return "--:--";
  const total = Math.max(0, Math.round(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}
