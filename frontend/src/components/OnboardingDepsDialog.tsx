import React, { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import type { SystemStatus } from "../api/types";
import { Icon } from "./Icon";

export interface DepCheckItem {
  id: string;
  label: string;
  ready: boolean;
  optional: boolean;
  summary: string;
}

export function buildDependencyChecks(system: SystemStatus): DepCheckItem[] {
  const backendLabel = system.engine_backend === "finesub" ? "FineSub CLI" : "Nonoka Sub X";
  const aiReady = Boolean(
    system.can_run_ai ||
      system.nonoka.status === "READY" ||
      system.nonoka.status === "CONFLICT_DESKTOP_RUNNING"
  );
  const ytDlpReady = Boolean(system.tools?.yt_dlp);
  const ffmpegReady = Boolean(system.tools?.ffmpeg);
  const biliupReady = Boolean(system.tools?.biliup_available);

  return [
    {
      id: "ai_engine",
      label: `AI 字幕引擎（${backendLabel}）`,
      ready: aiReady,
      optional: false,
      summary:
        system.nonoka.status === "CONFLICT_DESKTOP_RUNNING"
          ? "已安装，检测到桌面端正在运行，执行任务前关闭即可"
          : aiReady
            ? "已检测到可用运行环境"
            : "负责 AI 听译、翻译与说话人分轨（需用户单独安装）",
    },
    {
      id: "yt_dlp",
      label: "yt-dlp（视频下载与追更）",
      ready: ytDlpReady,
      optional: false,
      summary: ytDlpReady ? "已就绪" : "用于自动追更频道、下载原视频与元数据，可在环境配置一键安装",
    },
    {
      id: "ffmpeg",
      label: "FFmpeg（字幕压制与音视频处理）",
      ready: ffmpegReady,
      optional: false,
      summary: ffmpegReady ? "已就绪" : "用于剪辑、声纹切片与硬字幕压制，可在环境配置一键安装",
    },
    {
      id: "biliup",
      label: "biliup-rs（B 站投稿）",
      ready: biliupReady,
      optional: true,
      summary: biliupReady ? "已就绪" : "如需自动投稿至 B 站，可在环境配置一键安装并扫码登录",
    },
  ];
}

interface Props {
  system: SystemStatus;
  onGoEnvironment: () => void;
  onDismiss: () => void;
}

export const OnboardingDepsDialog: React.FC<Props> = ({ system, onGoEnvironment, onDismiss }) => {
  const items = buildDependencyChecks(system);
  const missingRequired = items.filter((i) => !i.ready && !i.optional).length;
  const dialogRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    const focusTimer = window.setTimeout(() => {
      const btn = dialogRef.current?.querySelector<HTMLButtonElement>("button.filled");
      (btn ?? dialogRef.current)?.focus();
    }, 20);
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        onDismiss();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener("keydown", onKey);
      if (prev && prev.isConnected) prev.focus();
    };
  }, [onDismiss]);

  return createPortal(
    <div className="md-dialog-scrim" onClick={onDismiss}>
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="md-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="md-onboarding-dialog-title"
        style={{ width: "min(520px, 94vw)" }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="md-row" style={{ gap: 12, alignItems: "flex-start" }}>
          <span
            style={{
              width: 44,
              height: 44,
              borderRadius: "var(--md-sys-shape-md)",
              background: "var(--md-sys-color-primary-container)",
              color: "var(--md-sys-color-on-primary-container)",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              flexShrink: 0,
            }}
          >
            <Icon name="build" size={22} filled />
          </span>
          <div>
            <h3 id="md-onboarding-dialog-title" className="md-title-large" style={{ fontSize: 19 }}>
              欢迎使用 Auto-Yaki · 环境自检
            </h3>
            <p className="md-card-subtitle" style={{ margin: "4px 0 0", fontSize: 13 }}>
              {missingRequired > 0
                ? `首次启动检测到 ${missingRequired} 项核心依赖尚未就绪，建议前往「环境配置」完成安装后再开始任务。`
                : "核心工具已就绪，另有可选依赖可按需安装。"}
            </p>
          </div>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {items.map((item) => {
            const badgeClass = item.ready ? "success" : item.optional ? "warning" : "error";
            const badgeText = item.ready ? "已就绪" : item.optional ? "可选缺失" : "缺失";
            return (
              <div
                key={item.id}
                style={{
                  padding: "10px 12px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 12,
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 13.5 }}>{item.label}</div>
                  <div className="md-card-subtitle" style={{ fontSize: 12, marginTop: 2 }}>
                    {item.summary}
                  </div>
                </div>
                <span className={`md-status-pill ${badgeClass}`} style={{ flexShrink: 0 }}>
                  {badgeText}
                </span>
              </div>
            );
          })}
        </div>

        <div className="md-row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
          <button type="button" className="md-btn text" onClick={onDismiss}>
            稍后再说
          </button>
          <button type="button" className="md-btn filled" onClick={onGoEnvironment}>
            前往环境配置一键安装
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
};
