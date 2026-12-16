/**
 * Dynamic MD3 tonal accent helpers derived from each VTuber's oshi hex color.
 */

export function parseHex(hex: string): [number, number, number] {
  const clean = (hex || "#FF7EB6").replace("#", "").trim();
  if (clean.length !== 6) return [255, 126, 182];
  return [
    parseInt(clean.slice(0, 2), 16),
    parseInt(clean.slice(2, 4), 16),
    parseInt(clean.slice(4, 6), 16),
  ];
}

export function oshiTonalStyle(hex: string): { backgroundColor: string; color: string; borderColor: string } {
  const [r, g, b] = parseHex(hex);
  const lum = 0.299 * r + 0.587 * g + 0.114 * b;
  return {
    backgroundColor: `rgba(${r}, ${g}, ${b}, 0.16)`,
    borderColor: `rgba(${r}, ${g}, ${b}, 0.45)`,
    color: lum > 185 ? `rgb(${Math.max(0, r - 95)}, ${Math.max(0, g - 95)}, ${Math.max(0, b - 95)})` : hex,
  };
}

export function formatBytes(bytes: number): string {
  if (bytes <= 0) return "0 B";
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
  if (!sec || sec <= 0) return "--:--";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}
