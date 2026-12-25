import React from "react";
import { Icon } from "./Icon";

interface MdSwitchProps {
  checked: boolean;
  onChange: () => void;
  disabled?: boolean;
  label?: string;
  title?: string;
}

/**
 * Official Material Design 3 Switch component:
 * - role="switch" & aria-checked for full keyboard/screen-reader accessibility
 * - Embedded checkmark icon inside the 24dp checked handle
 * - 40dp hover/pressed state layer halo & 28dp pressed thumb
 */
export const MdSwitch: React.FC<MdSwitchProps> = ({
  checked,
  onChange,
  disabled = false,
  label,
  title,
}) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    aria-label={label || title}
    title={title}
    disabled={disabled}
    className={`md-switch ${checked ? "checked" : ""}`}
    onClick={onChange}
  >
    <span className="md-switch-icon" aria-hidden="true">
      <Icon name="check" size={14} />
    </span>
  </button>
);
