import React from "react";
import type { LiveEvent, SystemStatus, VideoRecord, Vtuber } from "../api/types";
import { Icon } from "../components/Icon";
import { MdLinearProgress } from "../components/MdLinearProgress";
import { VideoStatusPill } from "../components/StatusPill";

interface Props {
  system: SystemStatus | null;
  videos: VideoRecord[];
  vtubers: Vtuber[];
  events: LiveEvent[];
  onOpenReview: (videoId: number) => void;
  onAddVideoUrl: () => void;
  onNavigate: (
    tab: "vtubers" | "queue" | "review" | "subtitle" | "bilibili" | "storage" | "environment" | "settings"
  ) => void;
  onTogglePause: () => void;
}

export const DashboardPage: React.FC<Props> = ({
  system,
  videos,
  vtubers,
  events,
  onOpenReview,
  onAddVideoUrl,
  onNavigate,
  onTogglePause,
}) => {
  const stages = [
    { key: "download", label: "1. 下载原片" },
    { key: "ai", label: system?.engine_backend === "finesub" ? "2. FineSub AI 听译" : "2. Nonoka AI 听译" },
    { key: "colorize", label: "3. 应援色分轨" },
    { key: "render", label: "4. FFmpeg 硬压" },
    { key: "post_process", label: "5. 文案与封面" },
    { key: "upload", label: "6. B 站投稿" },
  ];
  const STAGE_NAMES: Record<string, string> = {
    download: "下载原片",
    ai: "AI 听译与分轨",
    colorize: "应援色分轨与样式",
    render: "FFmpeg 硬字幕压制",
    post_process: "标题简介与封面处理",
    upload: "B 站投稿上传",
  };
  const pendingReview = videos.filter(
    (v) => v.status === "PENDING_REVIEW" && v.has_video_file !== false
  );
  const processing = videos.filter((v) =>
    [
      "WAITING_COOLDOWN",
      "QUEUED_DOWNLOAD",
      "DOWNLOADING",
      "QUEUED_AI",
      "PROCESSING_AI",
      "COLORING_ASS",
      "RENDERING",
      "POST_PROCESSING",
      "UPLOADING",
    ].includes(v.status)
  );
  const uploaded = videos.filter((v) => v.status === "UPLOADED" || v.status === "CLEANED");
  const failed = videos.filter((v) => v.status === "FAILED");

  const activeVideo =
    system?.worker.active_video_id != null
      ? videos.find((v) => v.id === system.worker.active_video_id)
      : processing[0];

  const hasActiveTask = Boolean(activeVideo || processing.length > 0 || system?.worker.active_upload);
  const hasPendingReview = pendingReview.length > 0;
  const hasLiveEvents = events.length > 0;
  const rawActiveStage =
    system?.worker.active_stage ||
    (activeVideo?.status === "UPLOADING" || system?.worker.active_upload ? "upload" : "");
  const activeStageKey = rawActiveStage.split(":")[0];
  const activeSubStage = rawActiveStage.includes(":") ? rawActiveStage.split(":").slice(1).join(":") : "";
  const activeProgressPct =
    activeStageKey === "upload" && system?.worker.active_upload
      ? system.worker.active_upload.progress_pct
      : system?.worker.active_progress || 0;
  const activeDetailLine =
    activeStageKey === "upload" && system?.worker.active_upload?.line
      ? system.worker.active_upload.line
      : system?.worker.active_line || "";
  const stageDisplayLabel = activeStageKey
    ? `${STAGE_NAMES[activeStageKey] || activeStageKey}${activeSubStage ? ` (${activeSubStage})` : ""}${
        system?.worker.paused
          ? activeStageKey === "download"
            ? "（正在停止...）"
            : "（当前阶段完成后暂停）"
          : ""
      }`
    : system?.worker.paused
      ? "已暂停（点击「恢复队列」后自动断点续跑）"
      : "准备中";

  return (
    <div className="md-page-inner">
      {/* KPI Tonal Cards (staggered MD3 entrance) */}
      <div className="md-grid-4">
        <div
          className="md-card elevated interactive md-card-stagger"
          style={{ ["--stagger" as string]: 0 }}
        >
          <p className="md-card-subtitle">已订阅 VTB</p>
          <h2 className="tabular-nums" style={{ margin: "8px 0 4px", fontSize: 30 }}>
            {vtubers.filter((v) => v.enabled).length}
            <span style={{ fontSize: 14, fontWeight: 400, opacity: 0.7 }}> / {vtubers.length}</span>
          </h2>
          <button className="md-btn text sm" onClick={() => onNavigate("vtubers")}>
            管理档案 →
          </button>
        </div>

        <div
          className="md-card elevated interactive md-card-stagger"
          style={{ ["--stagger" as string]: 1 }}
        >
          <div className="md-row-between">
            <p className="md-card-subtitle">任务队列</p>
            <button
              className="md-btn text sm"
              style={{ height: 26, padding: "0 8px" }}
              onClick={onTogglePause}
            >
              <Icon name={system?.worker.paused ? "play" : "pause"} size={14} />
              {system?.worker.paused ? "恢复" : "暂停"}
            </button>
          </div>
          <h2 className="tabular-nums" style={{ margin: "6px 0 4px", fontSize: 30 }}>
            {processing.length}
          </h2>
          <span className="md-card-subtitle">
            {system?.worker.paused ? "队列已暂停" : hasActiveTask ? "正在处理" : "空闲待命中"}
          </span>
        </div>

        <div
          className="md-card elevated interactive md-card-stagger"
          style={{
            ["--stagger" as string]: 2,
            background: hasPendingReview ? "var(--md-sys-color-tertiary-container)" : undefined,
            color: hasPendingReview ? "var(--md-sys-color-on-tertiary-container)" : undefined,
          }}
        >
          <p className="md-card-subtitle" style={{ color: "inherit", opacity: 0.8 }}>
            待审片投稿
          </p>
          <h2 className="tabular-nums" style={{ margin: "8px 0 4px", fontSize: 30 }}>
            {pendingReview.length}
          </h2>
          <button className="md-btn text sm" style={{ color: "inherit" }} onClick={() => onNavigate("review")}>
            进入审片台 →
          </button>
        </div>

        <div
          className="md-card elevated interactive md-card-stagger"
          style={{ ["--stagger" as string]: 3 }}
        >
          <p className="md-card-subtitle">累计已投稿 / 失败</p>
          <h2 className="tabular-nums" style={{ margin: "8px 0 4px", fontSize: 30 }}>
            {uploaded.length}
            <span
              style={{
                fontSize: 16,
                marginLeft: 8,
                color:
                  failed.length > 0
                    ? "var(--md-sys-color-error)"
                    : "var(--md-sys-color-on-surface-variant)",
              }}
            >
              / {failed.length} 失败
            </span>
          </h2>
          <button className="md-btn text sm" onClick={() => onNavigate("queue")}>
            查看队列 →
          </button>
        </div>
      </div>

      {/* Idle Hero Card: shown cleanly when no active tasks & no pending reviews */}
      {!hasActiveTask && !hasPendingReview && (
        <div className="md-idle-hero">
          <div className="md-row" style={{ gap: 20 }}>
            <img src="/mascot.png" alt="Auto-Yaki mascot" className="md-mascot-hero-img" />
            <div>
              <h3 style={{ margin: "0 0 6px", fontSize: 19 }}>
                {vtubers.length === 0
                  ? "欢迎使用 Auto-Yaki！准备开始自动烤肉"
                  : "当前队列空闲 · 后台静默守候中"}
              </h3>
              <p className="md-card-subtitle" style={{ maxWidth: 560 }}>
                {vtubers.length === 0
                  ? "添加第一位关注的 VTB 频道与应援色后，系统将定时追更；一旦有新视频进入下载、听译或审片阶段，对应的任务卡片会自动浮现。"
                  : `已开启 ${vtubers.filter((v) => v.enabled).length} 个频道监控。发现新更新或点击右上角「立即追更」后，任务进度卡与待审片入口会自动出现。`}
              </p>
            </div>
          </div>
          <div className="md-row" style={{ flexShrink: 0, flexWrap: "wrap", gap: 10 }}>
            {vtubers.length === 0 ? (
              <>
                <button className="md-btn filled" onClick={() => onNavigate("vtubers")}>
                  <Icon name="add" size={18} />
                  添加第一位 VTB
                </button>
                <button className="md-btn tonal" onClick={onAddVideoUrl}>
                  <Icon name="play" size={18} />
                  或添加视频链接开始烤肉
                </button>
              </>
            ) : (
              <>
                <button className="md-btn tonal" onClick={() => onNavigate("vtubers")}>
                  管理 VTB 档案
                </button>
                <button className="md-btn filled" onClick={onAddVideoUrl}>
                  <Icon name="add" size={18} />
                  添加视频链接开始烤肉
                </button>
              </>
            )}
          </div>
        </div>
      )}

      {/* Conditional Card 1: Active Serial Task (only rendered when tasks exist!) */}
      {hasActiveTask && (
        <div className="md-card outlined md-card-reveal">
          <div className="md-row-between" style={{ marginBottom: 14 }}>
            <div>
              <h3 className="md-card-title">
                {system?.worker.paused && !activeStageKey ? "任务队列已暂停" : "当前进行中的任务"}
              </h3>
              <p className="md-card-subtitle">
                {activeVideo
                  ? `${activeVideo.title_zh || activeVideo.title_orig || activeVideo.video_id}`
                  : `队列中还有 ${processing.length} 条任务待处理`}
              </p>
            </div>
            <button className="md-btn tonal sm" onClick={onTogglePause}>
              <Icon name={system?.worker.paused ? "play" : "pause"} size={16} />
              {system?.worker.paused ? "恢复队列" : "暂停队列"}
            </button>
          </div>

          <div className="md-row" style={{ flexWrap: "wrap", gap: 8, marginBottom: 14 }}>
            {stages.map((st) => {
              const active = activeStageKey === st.key;
              return (
                <span
                  key={st.key}
                  className={`md-status-pill ${active ? "primary" : "neutral"}`}
                  style={{ opacity: active ? 1 : 0.72 }}
                >
                  {active && <span className="md-status-dot live" />}
                  {st.label}
                </span>
              );
            })}
          </div>

          <MdLinearProgress
            value={
              system?.worker.paused && !activeStageKey && activeProgressPct <= 0
                ? 0
                : Math.min(100, Math.max(4, activeProgressPct))
            }
            label="当前任务进度"
          />
          <div className="md-row-between" style={{ marginTop: 8, gap: 12 }}>
            <span
              className="md-card-subtitle"
              style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
              title={activeDetailLine || stageDisplayLabel}
            >
              阶段：{stageDisplayLabel}
              {activeDetailLine ? ` · ${activeDetailLine}` : ""}
            </span>
            <span className="md-card-subtitle tabular-nums" style={{ flexShrink: 0 }}>
              {activeProgressPct.toFixed(1)}%
            </span>
          </div>
        </div>
      )}

      {/* Conditional Cards 2 & 3: Pending Review & Live Events (appear only when non-empty) */}
      {(hasPendingReview || hasLiveEvents) && (
        <div className={hasPendingReview && hasLiveEvents ? "md-grid-2" : undefined}>
          {hasPendingReview && (
            <div className="md-card md-card-reveal">
              <div className="md-row-between" style={{ marginBottom: 12 }}>
                <h3 className="md-card-title">待审片快捷入口</h3>
                <button className="md-btn text sm" onClick={() => onNavigate("review")}>
                  全部审片 ({pendingReview.length})
                </button>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {pendingReview.slice(0, 5).map((v) => (
                  <div
                    key={v.id}
                    className="md-card outlined interactive md-row-between"
                    style={{ padding: "12px 14px", gap: 12 }}
                  >
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div
                        style={{
                          fontWeight: 600,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                        title={v.title_zh || v.title_orig || v.video_id}
                      >
                        {v.title_zh || v.title_orig || v.video_id}
                      </div>
                      <div className="md-card-subtitle" style={{ marginTop: 4 }}>
                        <VideoStatusPill status={v.status} />
                      </div>
                    </div>
                    <button type="button" className="md-btn filled sm" onClick={() => onOpenReview(v.id)}>
                      审片投稿
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {hasLiveEvents && (
            <div className="md-card md-card-reveal">
              <div className="md-row-between" style={{ marginBottom: 12 }}>
                <h3 className="md-card-title">实时运行事件流</h3>
                <span className="md-status-pill primary">
                  <span className="md-status-dot live" />
                  WebSocket
                </span>
              </div>
              <div className="md-log-box">
                {events
                  .slice(-40)
                  .reverse()
                  .map((ev, idx) => (
                    <div key={`${ev.timestamp}-${idx}`} style={{ wordBreak: "break-all" }}>
                      <span style={{ opacity: 0.55 }} className="tabular-nums">
                        [{ev.timestamp.slice(11, 19)}]{" "}
                      </span>
                      <strong style={{ color: "var(--md-sys-color-primary)" }}>{ev.type}</strong>{" "}
                      <span style={{ opacity: 0.85 }}>{JSON.stringify(ev.payload)}</span>
                    </div>
                  ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
