import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Icon, type IconName } from "./Icon";

export type DialogTone = "primary" | "danger" | "warning";

export interface ConfirmOptions {
  title: string;
  message: string;
  details?: string[];
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: DialogTone;
  icon?: IconName;
}

export interface ChooseAction {
  id: string;
  label: string;
  variant?: "filled" | "tonal" | "outlined" | "danger" | "text";
}

export interface ChooseOptions {
  title: string;
  message: string;
  details?: string[];
  actions: ChooseAction[];
  tone?: DialogTone;
  icon?: IconName;
}

export interface PromptOptions {
  title: string;
  message?: string;
  defaultValue?: string;
  placeholder?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  icon?: IconName;
}

interface DialogContextValue {
  confirm: (opts: ConfirmOptions) => Promise<boolean>;
  choose: (opts: ChooseOptions) => Promise<string | null>;
  prompt: (opts: PromptOptions) => Promise<string | null>;
}

type PendingDialog =
  | { kind: "confirm"; opts: ConfirmOptions; resolve: (v: boolean) => void }
  | { kind: "choose"; opts: ChooseOptions; resolve: (v: string | null) => void }
  | { kind: "prompt"; opts: PromptOptions; resolve: (v: string | null) => void };

const DialogContext = createContext<DialogContextValue | null>(null);

function iconContainerStyle(tone: DialogTone = "primary"): React.CSSProperties {
  if (tone === "danger") {
    return {
      background: "var(--md-sys-color-error-container)",
      color: "var(--md-sys-color-on-error-container)",
    };
  }
  if (tone === "warning") {
    return {
      background: "var(--md-sys-color-warning-container)",
      color: "var(--md-sys-color-on-warning-container)",
    };
  }
  return {
    background: "var(--md-sys-color-primary-container)",
    color: "var(--md-sys-color-on-primary-container)",
  };
}

export const DialogProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [active, setActive] = useState<PendingDialog | null>(null);
  const activeRef = useRef<PendingDialog | null>(null);
  const [promptVal, setPromptVal] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);

  const settle = useCallback((result: unknown) => {
    const prev = activeRef.current;
    activeRef.current = null;
    setActive(null);
    if (!prev) return;
    if (prev.kind === "confirm") {
      prev.resolve(Boolean(result));
    } else {
      prev.resolve(result == null ? null : String(result));
    }
  }, []);

  const openDialog = useCallback((next: PendingDialog) => {
    const prev = activeRef.current;
    activeRef.current = next;
    setActive(next);
    if (prev) {
      if (prev.kind === "confirm") {
        prev.resolve(false);
      } else {
        prev.resolve(null);
      }
    }
  }, []);

  const confirm = useCallback(
    (opts: ConfirmOptions) => {
      return new Promise<boolean>((resolve) => {
        openDialog({ kind: "confirm", opts, resolve });
      });
    },
    [openDialog]
  );

  const choose = useCallback(
    (opts: ChooseOptions) => {
      return new Promise<string | null>((resolve) => {
        openDialog({ kind: "choose", opts, resolve });
      });
    },
    [openDialog]
  );

  const prompt = useCallback(
    (opts: PromptOptions) => {
      setPromptVal(opts.defaultValue ?? "");
      return new Promise<string | null>((resolve) => {
        openDialog({ kind: "prompt", opts, resolve });
      });
    },
    [openDialog]
  );

  useEffect(() => {
    if (!active) return;
    prevFocusRef.current = document.activeElement as HTMLElement | null;
    const focusTimer = window.setTimeout(() => {
      if (active.kind === "prompt" && inputRef.current) {
        inputRef.current.focus();
        inputRef.current.select();
      } else {
        const focusables = dialogRef.current?.querySelectorAll<HTMLElement>(
          'button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        if (focusables && focusables.length > 0) {
          focusables[focusables.length - 1].focus();
        } else {
          dialogRef.current?.focus();
        }
      }
    }, 20);

    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        settle(active.kind === "confirm" ? false : null);
        return;
      }
      if (ev.key === "Tab" && dialogRef.current) {
        const focusables = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
          )
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const cur = document.activeElement as HTMLElement | null;
        if (ev.shiftKey) {
          if (!cur || cur === first || !dialogRef.current.contains(cur)) {
            ev.preventDefault();
            last.focus();
          }
        } else if (!cur || cur === last || !dialogRef.current.contains(cur)) {
          ev.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener("keydown", onKey);
      const prev = prevFocusRef.current;
      prevFocusRef.current = null;
      if (prev && prev.isConnected) {
        prev.focus();
      }
    };
  }, [active, settle]);

  const tone: DialogTone =
    active?.kind === "confirm" || active?.kind === "choose" ? active.opts.tone || "primary" : "primary";
  const iconName: IconName =
    active?.opts.icon ||
    (tone === "danger" ? "error" : tone === "warning" ? "warning" : active?.kind === "prompt" ? "edit" : "info");

  return (
    <DialogContext.Provider value={{ confirm, choose, prompt }}>
      {children}
      {active &&
        createPortal(
          <div
            className="md-dialog-scrim"
            onClick={() => settle(active.kind === "confirm" ? false : null)}
          >
            <div
              ref={dialogRef}
              tabIndex={-1}
              className="md-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby="md-confirm-dialog-title"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="md-row" style={{ gap: 12, alignItems: "flex-start" }}>
                <span
                  style={{
                    width: 42,
                    height: 42,
                    borderRadius: "var(--md-sys-shape-md)",
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    flexShrink: 0,
                    ...iconContainerStyle(tone),
                  }}
                >
                  <Icon name={iconName} size={22} filled />
                </span>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <h3 id="md-confirm-dialog-title" className="md-title-large" style={{ fontSize: 18 }}>
                    {active.opts.title}
                  </h3>
                  {active.opts.message && (
                    <p
                      className="md-card-subtitle"
                      style={{ margin: "6px 0 0", fontSize: 13.5, lineHeight: 1.6, whiteSpace: "pre-line" }}
                    >
                      {active.opts.message}
                    </p>
                  )}
                </div>
              </div>

              {(active.kind === "confirm" || active.kind === "choose") &&
                active.opts.details &&
                active.opts.details.length > 0 && (
                  <ul
                    style={{
                      margin: 0,
                      padding: "10px 14px 10px 28px",
                      borderRadius: 12,
                      background: "var(--md-sys-color-surface-container-lowest)",
                      border: "1px solid var(--md-sys-color-outline-variant)",
                      fontSize: 13,
                      lineHeight: 1.65,
                      color: "var(--md-sys-color-on-surface-variant)",
                    }}
                  >
                    {active.opts.details.map((line, i) => (
                      <li key={i}>{line}</li>
                    ))}
                  </ul>
                )}

              {active.kind === "prompt" && (
                <input
                  ref={inputRef}
                  className="md-input"
                  value={promptVal}
                  placeholder={active.opts.placeholder || ""}
                  onChange={(e) => setPromptVal(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                      e.preventDefault();
                      const trimmed = promptVal.trim();
                      if (trimmed) {
                        settle(trimmed);
                      }
                    }
                  }}
                />
              )}

              <div
                className="md-row"
                style={{ justifyContent: "flex-end", gap: 8, flexWrap: "wrap", marginTop: 4 }}
              >
                {active.kind === "confirm" && (
                  <>
                    <button type="button" className="md-btn text" onClick={() => settle(false)}>
                      {active.opts.cancelLabel || "取消"}
                    </button>
                    <button
                      type="button"
                      className={`md-btn ${tone === "danger" ? "danger" : "filled"}`}
                      onClick={() => settle(true)}
                    >
                      {active.opts.confirmLabel || "确定"}
                    </button>
                  </>
                )}

                {active.kind === "prompt" && (
                  <>
                    <button type="button" className="md-btn text" onClick={() => settle(null)}>
                      {active.opts.cancelLabel || "取消"}
                    </button>
                    <button
                      type="button"
                      className="md-btn filled"
                      disabled={!promptVal.trim()}
                      onClick={() => settle(promptVal.trim())}
                    >
                      {active.opts.confirmLabel || "确定"}
                    </button>
                  </>
                )}

                {active.kind === "choose" &&
                  active.opts.actions.map((act) => (
                    <button
                      key={act.id}
                      type="button"
                      className={`md-btn ${act.variant || "tonal"}`}
                      onClick={() => settle(act.id)}
                    >
                      {act.label}
                    </button>
                  ))}
              </div>
            </div>
          </div>,
          document.body
        )}
    </DialogContext.Provider>
  );
};

export function useDialog(): DialogContextValue {
  const ctx = useContext(DialogContext);
  if (!ctx) {
    throw new Error("useDialog must be used within a DialogProvider");
  }
  return ctx;
}
