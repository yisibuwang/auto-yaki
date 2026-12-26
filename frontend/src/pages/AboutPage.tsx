import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api/client";
import type { AppUpdateState, SystemStatus, UpdateCheckResult, Vtuber } from "../api/types";
import { DevImportCard } from "../components/DevImportCard";
import { Icon } from "../components/Icon";
import { MdLinearProgress } from "../components/MdLinearProgress";
import { MdSwitch } from "../components/MdSwitch";

interface Props {
  system: SystemStatus | null;
  vtubers: Vtuber[];
  updateInfo: UpdateCheckResult | null;
  updateState: AppUpdateState | null;
  checkingUpdate: boolean;
  onCheckUpdate: () => Promise<void>;
  onStartUpdateDownload: (autoApply?: boolean) => Promise<void>;
  onApplyUpdate: (force?: boolean) => Promise<void>;
  onCancelUpdate: () => Promise<void>;
  onRefreshSystem: () => Promise<void>;
  onGoQueue: () => void;
  onToast: (msg: string) => void;
}

interface CreditItem {
  name: string;
  role: string;
  desc: string;
  url: string;
}

const OPEN_SOURCE_CREDITS: CreditItem[] = [
  {
    name: "Ricori / nonoka-sub-x",
    role: "核心外部 AI 字幕工作站",
    desc: "提供 AI 语音听译、人声分离、WeSpeaker 声纹分轨、多提供商 LLM 路由、VTB 术语知识库与 JASSUB 可视化精修工作站（外部解耦依赖）。",
    url: "https://github.com/Ricori/nonoka-sub-x",
  },
  {
    name: "caca2331 / finesub",
    role: "可选外部命令行 AI 引擎",
    desc: "开源 Whisper 听译与多模态纠错核心，支持以纯 CLI 方式作为 Auto-Yaki 的轻量化外部依赖运行。",
    url: "https://github.com/caca2331/finesub",
  },
  {
    name: "yt-dlp",
    role: "视频与元数据下载引擎",
    desc: "负责 YouTube 频道解析、原片下载、高清封面抓取与 info.json 元数据提取。",
    url: "https://github.com/yt-dlp/yt-dlp",
  },
  {
    name: "FFmpeg",
    role: "硬字幕压制与媒体探针",
    desc: "驱动 ASS 彩色硬字幕烧录（支持 NVIDIA NVENC 硬件加速与 x264 降级）、封面帧提取与媒体信息探测。",
    url: "https://ffmpeg.org/",
  },
  {
    name: "biliup / biliup-rs",
    role: "B 站命令行投稿工具",
    desc: "提供稳定的 B 站分片上传与合规转载投稿能力（强制转载来源、仅自己可见与定时缓冲投稿）。",
    url: "https://github.com/biliup/biliup-rs",
  },
  {
    name: "FastAPI & Uvicorn",
    role: "本地核心守护服务",
    desc: "提供高性能本地 REST API、SQLite 状态机驱动与 WebSocket 实时事件推送。",
    url: "https://fastapi.tiangolo.com/",
  },
  {
    name: "React & Vite (Material Design 3)",
    role: "现代化桌面前端与动效体系",
    desc: "构建遵循 Material Design 3 规范的响应式工作台、应援色动态主题与流畅过渡动画。",
    url: "https://react.dev/",
  },
  {
    name: "pywebview · PyInstaller · pystray",
    role: "Windows 原生桌面封装",
    desc: "基于系统 Edge WebView2 封装轻量原生窗口、系统托盘常驻、单实例互斥与无黑框后台运行。",
    url: "https://pywebview.flowrl.com/",
  },
  {
    name: "Pillow & APScheduler",
    role: "图像处理与定时追更调度",
    desc: "支持 16:9 封面规范化与可选圆角角标绘制，以及后台周期性频道追更与磁盘自动回收调度。",
    url: "https://python-pillow.org/",
  },
];

const UNLOCK_TAPS = 10;

export const AboutPage: React.FC<Props> = ({
  system,
  vtubers,
  updateInfo,
  updateState,
  checkingUpdate,
  onCheckUpdate,
  onStartUpdateDownload,
  onApplyUpdate,
  onCancelUpdate,
  onRefreshSystem,
  onGoQueue,
  onToast,
}) => {
  const developerMode = Boolean(system?.developer_mode);
  const appVersion = system?.app_version || "V1.3";
  const autoUpdateEnabled = system?.auto_update?.enabled ?? true;
  const autoApplyWhenIdle = system?.auto_update?.auto_apply_when_idle ?? true;
  const uState = updateState?.state || "idle";

  const [tapCount, setTapCount] = useState(0);
  const [unlockDialogOpen, setUnlockDialogOpen] = useState(false);
  const [exportingDiag, setExportingDiag] = useState(false);
  const [savingUpdatePref, setSavingUpdatePref] = useState(false);
  const lastTapRef = useRef<number>(0);
  const unlockDialogRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!unlockDialogOpen) return;
    const prev = document.activeElement as HTMLElement | null;
    const focusTimer = window.setTimeout(() => {
      const btn = unlockDialogRef.current?.querySelector<HTMLButtonElement>("button.filled");
      (btn ?? unlockDialogRef.current)?.focus();
    }, 20);
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        setUnlockDialogOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener("keydown", onKey);
      if (prev && prev.isConnected) prev.focus();
    };
  }, [unlockDialogOpen]);

  const handleToggleAutoUpdate = async (patch: { enabled?: boolean; auto_apply_when_idle?: boolean }) => {
    setSavingUpdatePref(true);
    try {
      const next = {
        enabled: patch.enabled ?? autoUpdateEnabled,
        auto_apply_when_idle: patch.auto_apply_when_idle ?? autoApplyWhenIdle,
      };
      await api.saveSettings({ auto_update: next });
      await onRefreshSystem();
      onToast(
        next.enabled
          ? "已开启发现新版本自动下载并替换更新"
          : "已关闭自动下载更新（仍可手动检查并点击更新）"
      );
    } catch (err) {
      onToast(`保存更新设置失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingUpdatePref(false);
    }
  };

  const handleExportDiagnostics = async () => {
    setExportingDiag(true);
    try {
      const filename = await api.downloadDiagnosticsBundle();
      onToast(`已导出脱敏诊断日志包：${filename}`);
    } catch (err) {
      onToast(`导出诊断包失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setExportingDiag(false);
    }
  };

  const handleIconTap = async () => {
    const now = Date.now();
    // Reset combo if user paused more than 3 seconds between taps
    const next = now - lastTapRef.current > 3000 ? 1 : tapCount + 1;
    lastTapRef.current = now;

    if (developerMode) {
      if (next >= 5) {
        setTapCount(0);
        onToast("开发者模式已处于开启状态，可在下方导入本地视频测试工作流");
      } else {
        setTapCount(next);
      }
      return;
    }

    if (next >= UNLOCK_TAPS) {
      setTapCount(0);
      try {
        await api.saveSettings({ developer_mode: true });
        await onRefreshSystem();
        setUnlockDialogOpen(true);
      } catch (err) {
        onToast(`开启开发者模式失败：${err instanceof Error ? err.message : String(err)}`);
      }
      return;
    }

    setTapCount(next);
    if (next >= 6) {
      onToast(`再连续点击 ${UNLOCK_TAPS - next} 次即可进入开发者模式`);
    }
  };

  const handleDisableDeveloperMode = async () => {
    try {
      await api.saveSettings({ developer_mode: false });
      await onRefreshSystem();
      onToast("已退出开发者模式");
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <div className="md-page-inner">
      {/* Brand & Version Hero */}
      <div
        className="md-card elevated"
        style={{
          padding: 28,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 24,
          flexWrap: "wrap",
          background:
            "linear-gradient(135deg, var(--md-sys-color-surface-container-high), var(--md-sys-color-primary-container))",
        }}
      >
        <div className="md-row" style={{ gap: 22, flexWrap: "wrap" }}>
          <button
            type="button"
            className="md-about-icon-btn"
            onClick={handleIconTap}
            title="Auto-Yaki"
          >
            <img
              src="/mascot.png"
              alt="Auto-Yaki Logo"
              className="md-mascot-hero-img"
              style={{ width: 92, height: 92 }}
            />
          </button>

          <div>
            <div className="md-row" style={{ gap: 10, flexWrap: "wrap" }}>
              <h2 style={{ margin: 0, fontSize: 26 }}>Auto-Yaki</h2>
              <span className="md-status-pill primary" style={{ fontSize: 13 }}>
                {appVersion}
              </span>
              {developerMode && (
                <span className="md-status-pill success">
                  <Icon name="code" size={14} />
                  开发者模式已开启
                </span>
              )}
            </div>
            <p
              className="md-card-subtitle"
              style={{ marginTop: 6, maxWidth: 560, fontSize: 13.5, color: "var(--md-sys-color-on-surface)" }}
            >
              面向 VTuber 熟肉的本地自动化工作台：追更下载、AI 听译分色、硬字幕压制与 B 站合规投稿一站式完成。
            </p>
          </div>
        </div>

        <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
          <button
            type="button"
            className="md-btn filled sm"
            disabled={checkingUpdate}
            onClick={onCheckUpdate}
          >
            <Icon name="refresh" size={16} className={checkingUpdate ? "md-spin" : undefined} />
            {checkingUpdate ? "检查中..." : "检查更新"}
          </button>
          <button
            type="button"
            className="md-btn tonal sm"
            disabled={exportingDiag}
            onClick={handleExportDiagnostics}
            title="导出系统状态、任务日志与运行事件（自动脱敏 Cookies 与 API Key）"
          >
            <Icon name="storage" size={15} />
            {exportingDiag ? "打包中..." : "导出诊断包"}
          </button>
          <a
            href="https://github.com/yisibuwang/auto-yaki"
            target="_blank"
            rel="noreferrer"
            className="md-btn tonal sm"
            style={{ textDecoration: "none" }}
          >
            GitHub 仓库 <Icon name="open" size={14} />
          </a>
          {developerMode && (
            <button type="button" className="md-btn outlined sm" onClick={handleDisableDeveloperMode}>
              退出开发者模式
            </button>
          )}
        </div>
      </div>

      {/* Auto-Update Policy & Live Update Result Card */}
      <div
        className="md-card outlined md-card-reveal"
        style={{
          borderColor:
            updateInfo?.has_update || uState !== "idle"
              ? uState === "error"
                ? "var(--md-sys-color-error)"
                : "var(--md-sys-color-primary)"
              : updateInfo?.status === "error"
                ? "var(--md-sys-color-warning)"
                : "var(--md-sys-color-outline-variant)",
          display: "flex",
          flexDirection: "column",
          gap: 12,
        }}
      >
        <div className="md-row-between" style={{ flexWrap: "wrap", gap: 14 }}>
          <div style={{ flex: 1, minWidth: 240 }}>
            <div style={{ fontWeight: 600, fontSize: 15 }}>发现新版本自动下载并替换更新</div>
            <div className="md-card-subtitle">
              启动或手动检查到 GitHub 新版本时自动拉取压缩包并校验，当前无烤肉/投稿任务时倒计时安全替换重启（完整保留 data 目录与配置）。
            </div>
          </div>
          <MdSwitch
            checked={autoUpdateEnabled}
            disabled={savingUpdatePref}
            label="发现新版本自动下载并替换更新"
            title="开启/关闭自动下载替换更新"
            onChange={() => handleToggleAutoUpdate({ enabled: !autoUpdateEnabled })}
          />
        </div>

        {(updateInfo || uState !== "idle") && (
          <div
            style={{
              padding: "12px 14px",
              borderRadius: 12,
              background: "var(--md-sys-color-surface-container-low)",
              display: "flex",
              flexDirection: "column",
              gap: 10,
            }}
          >
            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
              <div className="md-row" style={{ gap: 10, flexWrap: "wrap" }}>
                <span
                  className={`md-status-pill ${
                    uState === "error"
                      ? "error"
                      : updateInfo?.has_update || uState !== "idle"
                        ? "primary"
                        : updateInfo?.status === "error"
                          ? "warning"
                          : "success"
                  }`}
                >
                  {uState === "downloading"
                    ? `下载中 ${(updateState?.progress_pct || 0).toFixed(0)}%`
                    : uState === "extracting"
                      ? "解压校验中"
                      : uState === "countdown"
                        ? `${updateState?.countdown_sec || 0} 秒后重启`
                        : uState === "waiting_for_idle"
                          ? "等待任务完成"
                          : uState === "ready_to_apply"
                            ? "更新包就绪"
                            : uState === "applying"
                              ? "正在替换重启"
                              : uState === "error"
                                ? "更新失败"
                                : updateInfo?.has_update
                                  ? `新版本 ${updateInfo.latest_version}`
                                  : updateInfo?.status === "error"
                                    ? "检查失败"
                                    : "已是最新"}
                </span>
                <span style={{ fontSize: 13.5 }}>
                  {(uState !== "idle" && updateState?.message) || updateInfo?.message || ""}
                </span>
              </div>

              <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
                {(uState === "ready_to_apply" || uState === "countdown" || uState === "waiting_for_idle") &&
                  (updateState?.self_update_supported ?? updateInfo?.self_update_supported) && (
                    <button
                      type="button"
                      className="md-btn filled sm"
                      onClick={() => onApplyUpdate(false)}
                    >
                      立即重启并替换
                    </button>
                  )}
                {(uState === "idle" || uState === "error") && updateInfo?.has_update && updateInfo.asset_url && (
                  <button
                    type="button"
                    className="md-btn filled sm"
                    onClick={() => onStartUpdateDownload(true)}
                  >
                    {uState === "error"
                      ? "重试自动更新"
                      : updateInfo.can_auto_update
                        ? "下载并自动替换"
                        : "下载校验更新包"}
                  </button>
                )}
                {["downloading", "extracting", "countdown", "waiting_for_idle"].includes(uState) && (
                  <button type="button" className="md-btn outlined sm" onClick={onCancelUpdate}>
                    {uState === "countdown" ? "取消自动重启" : "取消"}
                  </button>
                )}
                {updateInfo?.has_update && (
                  <a
                    href={updateInfo.release_url}
                    target="_blank"
                    rel="noreferrer"
                    className="md-btn tonal sm"
                    style={{ textDecoration: "none" }}
                  >
                    前往 GitHub <Icon name="open" size={14} />
                  </a>
                )}
              </div>
            </div>

            {["downloading", "extracting"].includes(uState) && (
              <MdLinearProgress
                value={Math.max(4, Math.min(100, updateState?.progress_pct || 0))}
                label="更新包下载进度"
              />
            )}

            {updateInfo?.has_update && updateInfo.release_notes && (
              <pre
                className="md-log-box"
                style={{ margin: 0, whiteSpace: "pre-wrap", maxHeight: 160, fontFamily: "inherit" }}
              >
                {updateInfo.release_notes}
              </pre>
            )}
          </div>
        )}
      </div>

      {/* Developer Mode Panel (visible once unlocked via 10 consecutive taps on the icon) */}
      {developerMode && (
        <DevImportCard
          vtubers={vtubers}
          onImported={onRefreshSystem}
          onGoQueue={onGoQueue}
          onToast={onToast}
        />
      )}

      {/* Open-Source Acknowledgments */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">致谢开源项目与生态依赖</h3>
          <p className="md-card-subtitle">
            Auto-Yaki 的诞生离不开以下优秀开源项目与社区开发者的贡献，在此向所有作者与维护者致以诚挚感谢。
          </p>
        </div>

        <div className="md-grid-2">
          {OPEN_SOURCE_CREDITS.map((item, idx) => (
            <div
              key={item.name}
              className="md-card interactive md-card-stagger"
              style={{
                padding: 16,
                display: "flex",
                flexDirection: "column",
                gap: 6,
                ["--stagger" as string]: idx,
              }}
            >
              <div className="md-row-between" style={{ gap: 8 }}>
                <div style={{ minWidth: 0 }}>
                  <strong style={{ fontSize: 15 }}>{item.name}</strong>
                  <div className="md-card-subtitle" style={{ color: "var(--md-sys-color-primary)", fontWeight: 500 }}>
                    {item.role}
                  </div>
                </div>
                <a
                  href={item.url}
                  target="_blank"
                  rel="noreferrer"
                  className="md-btn tonal sm"
                  style={{ textDecoration: "none", flexShrink: 0 }}
                >
                  访问项目 <Icon name="open" size={14} />
                </a>
              </div>
              <p className="md-card-subtitle" style={{ margin: 0, lineHeight: 1.55 }}>
                {item.desc}
              </p>
            </div>
          ))}
        </div>
      </div>

      {/* MD3 Developer Mode Unlocked Modal Dialog */}
      {unlockDialogOpen &&
        createPortal(
          <div className="md-dialog-scrim" onClick={() => setUnlockDialogOpen(false)}>
            <div
              ref={unlockDialogRef}
              tabIndex={-1}
              className="md-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby="md-dev-unlock-title"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="md-row" style={{ gap: 12 }}>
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
                  <Icon name="code" size={24} />
                </span>
                <div>
                  <h3 id="md-dev-unlock-title" className="md-title-large" style={{ fontSize: 19 }}>
                    你已进入开发者模式
                  </h3>
                  <div className="md-card-subtitle">Auto-Yaki {appVersion} · Developer Mode</div>
                </div>
              </div>

              <p style={{ margin: 0, lineHeight: 1.65, fontSize: 14 }}>
                你已进入开发者模式，解锁新功能：可以使用<strong>本地视频导入</strong>进入工作流以测试使用过程。
              </p>
              <p className="md-card-subtitle" style={{ margin: 0 }}>
                现在可以直接在「关于」页下方或「任务队列」页顶部导入本地 MP4/MKV/WebM 视频，完整体验 AI 听译、应援色分轨、Nonoka 同步、FFmpeg 硬压与审片投稿全流程。
              </p>

              <div className="md-row" style={{ justifyContent: "flex-end", marginTop: 6 }}>
                <button
                  type="button"
                  className="md-btn filled"
                  onClick={() => setUnlockDialogOpen(false)}
                >
                  开始使用
                </button>
              </div>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
