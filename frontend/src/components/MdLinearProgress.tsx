import React from "react";

interface MdLinearProgressProps {
  value: number;
  label?: string;
  onContainer?: boolean;
}

/**
 * Official MD3 2024+ / Material 3 Expressive Linear Progress Indicator:
 * - Rounded active bar separated by a 4dp track gap from the inactive track
 * - Trailing 4dp circular stop indicator on the inactive track
 * - High-contrast `onContainer` mode for primary/error container surfaces
 */
export const MdLinearProgress: React.FC<MdLinearProgressProps> = ({
  value,
  label,
  onContainer = false,
}) => {
  const clamped = Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : 0;
  const isComplete = clamped >= 99.5;

  return (
    <div
      className={`md-progress${isComplete ? " complete" : ""}${onContainer ? " on-container" : ""}`}
      role="progressbar"
      aria-label={label || "进度"}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(clamped)}
    >
      {clamped > 0 && (
        <div
          className="md-progress-active"
          style={{ width: isComplete ? "100%" : `${Math.max(2, clamped)}%` }}
        />
      )}
      {!isComplete && <div className="md-progress-inactive" />}
    </div>
  );
};
