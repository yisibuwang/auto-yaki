import React from "react";

interface MdSliderProps {
  min: number;
  max: number;
  step?: number;
  value: number;
  onChange: (value: number) => void;
  label?: string;
  style?: React.CSSProperties;
  disabled?: boolean;
}

/**
 * MD3 2024+ / Material 3 Expressive Slider:
 * Supplies `--slider-pct` so Chromium / Edge WebView2 renders the active primary track fill cleanly.
 */
export const MdSlider: React.FC<MdSliderProps> = ({
  min,
  max,
  step = 1,
  value,
  onChange,
  label,
  style,
  disabled = false,
}) => {
  const safeVal = Number.isFinite(value) ? value : min;
  const span = max - min;
  const pct = span > 0 ? Math.max(0, Math.min(100, ((safeVal - min) / span) * 100)) : 0;

  return (
    <input
      type="range"
      className="md-slider"
      min={min}
      max={max}
      step={step}
      value={safeVal}
      disabled={disabled}
      aria-label={label}
      style={{ ...style, ["--slider-pct" as string]: `${pct.toFixed(2)}%` }}
      onChange={(e) => onChange(Number(e.target.value))}
    />
  );
};
