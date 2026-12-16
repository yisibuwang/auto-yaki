import React from "react";
import type { NonokaStatus, VideoStatus } from "../api/types";

const VIDEO_STATUS_META: Record<VideoStatus, { label: string; tone: "primary" | "success" | "warning" | "error" | "neutral" }> = {
  DISCOVERED: { label: "已发现", tone: "neutral" },
  SKIPPED: { label: "已跳过", tone: "neutral" },
  WAITING_COOLDOWN: { label: "下播缓冲中", tone: "warning" },
  QUEUED_DOWNLOAD: { label: "等待下载", tone: "neutral" },
  DOWNLOADING: { label: "下载中", tone: "primary" },
  QUEUED_AI: { label: "等待 AI 听译", tone: "warning" },
  PROCESSING_AI: { label: "AI 听译分轨中", tone: "primary" },
  COLORING_ASS: { label: "分色生成中", tone: "primary" },
  RENDERING: { label: "硬压制中", tone: "primary" },
  POST_PROCESSING: { label: "生成文案封面", tone: "primary" },
  PENDING_REVIEW: { label: "待审片投稿", tone: "warning" },
  UPLOADING: { label: "投稿中", tone: "primary" },
  UPLOADED: { label: "已投稿", tone: "success" },
  CLEANED: { label: "已归档清理", tone: "neutral" },
  FAILED: { label: "失败", tone: "error" },
};

export const VideoStatusPill: React.FC<{ status: VideoStatus }> = ({ status }) => {
  const meta = VIDEO_STATUS_META[status] || { label: status, tone: "neutral" };
  return <span className={`md-status-pill ${meta.tone}`}>{meta.label}</span>;
};

export const NonokaStatusPill: React.FC<{
  status: NonokaStatus;
  backend?: "nonoka" | "finesub";
  onClick?: () => void;
}> = ({ status, backend = "nonoka", onClick }) => {
  const engineLabel = backend === "finesub" ? "FineSub CLI" : "Nonoka Sub X";
  const map: Record<NonokaStatus, { label: string; tone: "success" | "warning" | "error" }> = {
    READY: { label: `${engineLabel} 就绪`, tone: "success" },
    CONFLICT_DESKTOP_RUNNING: { label: "Nonoka 桌面端占用中", tone: "warning" },
    RUNTIME_INCOMPLETE: { label: `${engineLabel} 运行时未初始化`, tone: "warning" },
    NOT_INSTALLED: { label: `未安装 ${engineLabel}`, tone: "error" },
  };
  const item = map[status];
  return (
    <button
      type="button"
      onClick={onClick}
      className={`md-status-pill ${item.tone}${onClick ? " clickable" : ""}`}
      style={{ border: "none", cursor: onClick ? "pointer" : "default" }}
    >
      <span className={`md-status-dot${status === "READY" ? " live" : ""}`} />
      {item.label}
    </button>
  );
};
