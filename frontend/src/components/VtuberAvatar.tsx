import React, { useEffect, useState } from "react";
import type { Vtuber } from "../api/types";
import { oshiOnSolidColor } from "../theme/color";

interface Props {
  vtuber?: Pick<Vtuber, "id" | "name" | "primary_color" | "avatar_cached" | "avatar_version"> | null;
  previewSrc?: string;
  fallbackName?: string;
  primaryColor?: string;
  size?: number;
  ring?: boolean;
}

export const VtuberAvatar: React.FC<Props> = ({
  vtuber,
  previewSrc,
  fallbackName,
  primaryColor,
  size = 42,
  ring = true,
}) => {
  const rawColor = (primaryColor || vtuber?.primary_color || "").trim();
  const validHex = /^#[0-9A-Fa-f]{6}$/.test(rawColor) ? rawColor : "";
  const color = validHex || "var(--md-sys-color-primary)";
  const onSolid = validHex ? oshiOnSolidColor(validHex) : "var(--md-sys-color-on-primary)";
  const label = (fallbackName ?? vtuber?.name ?? "?").trim();
  const initial = label ? label.slice(0, 1) : "?";
  const computedSrc =
    previewSrc ||
    (vtuber && vtuber.avatar_cached
      ? `/api/vtubers/${vtuber.id}/avatar?v=${vtuber.avatar_version || 1}`
      : "");

  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [computedSrc]);

  const commonStyle: React.CSSProperties = {
    width: size,
    height: size,
    borderRadius: "50%",
    flexShrink: 0,
    boxSizing: "border-box",
  };

  if (computedSrc && !failed) {
    return (
      <img
        src={computedSrc}
        alt={label || "VTB avatar"}
        onError={() => setFailed(true)}
        style={{
          ...commonStyle,
          objectFit: "cover",
          display: "block",
          background: "var(--md-sys-color-surface-container-highest)",
          border: ring ? `2px solid ${color}` : undefined,
        }}
      />
    );
  }

  return (
    <span
      style={{
        ...commonStyle,
        background: color,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        color: onSolid,
        fontWeight: 700,
        fontSize: Math.max(11, Math.round(size * 0.42)),
      }}
    >
      {initial}
    </span>
  );
};
