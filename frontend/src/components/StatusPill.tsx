import React from "react";
import type { NonokaStatus, VideoStatus } from "../api/types";

const VIDEO_STATUS_META: Record<
  VideoStatus,
  { label: string; tone: "primary" | "success" | "warning" | "error" | "neutral" }
> = {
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

export const VideoStatusPill: React.FC<{ status: VideoStatus; liveStatus?: string }> = ({
  status,
  liveStatus,
}) => {
  const base = VIDEO_STATUS_META[status] || { label: status, tone: "neutral" };
  let label = base.label;
  if (status === "WAITING_COOLDOWN") {
    if (liveStatus === "is_upcoming") label = "等待开播";
    else if (liveStatus === "is_live") label = "直播中待下播";
    else if (liveStatus === "post_live") label = "下播转码中";
  }
  return <span className={`md-status-pill ${base.tone}`}>{label}</span>;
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
  const item = map[status] || { label: String(status), tone: "neutral" as const };
  const inner = (
    <>
      <span className={`md-status-dot${status === "READY" ? " live" : ""}`} />
      {item.label}
    </>
  );
  if (onClick) {
    return (
      <button
        type="button"
        onClick={onClick}
        className={`md-status-pill ${item.tone} clickable`}
        style={{ border: "none" }}
      >
        {inner}
      </button>
    );
  }
  return <span className={`md-status-pill ${item.tone}`}>{inner}</span>;
};
