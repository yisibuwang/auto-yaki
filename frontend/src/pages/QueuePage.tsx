import React, { useState } from "react";
import { api } from "../api/client";
import type { VideoRecord, VideoStatus, Vtuber } from "../api/types";
import { DevImportCard } from "../components/DevImportCard";
import { Icon } from "../components/Icon";
import { VideoStatusPill } from "../components/StatusPill";
import { formatDuration } from "../theme/color";

interface Props {
  videos: VideoRecord[];
  vtubers: Vtuber[];
  developerMode?: boolean;
  onRefresh: () => Promise<void>;
  onOpenReview: (videoId: number) => void;
  onToast: (msg: string) => void;
}

const FILTERS: Array<{ id: string; label: string; statuses?: VideoStatus[] }> = [
  { id: "all", label: "全部" },
  {
    id: "active",
    label: "处理中",
    statuses: [
      "WAITING_COOLDOWN",
      "QUEUED_DOWNLOAD",
      "DOWNLOADING",
      "QUEUED_AI",
      "PROCESSING_AI",
      "COLORING_ASS",
      "RENDERING",
      "POST_PROCESSING",
      "UPLOADING",
    ],
  },
  { id: "review", label: "待审片", statuses: ["PENDING_REVIEW"] },
  { id: "done", label: "已投稿", statuses: ["UPLOADED", "CLEANED"] },
  { id: "failed", label: "失败 / 跳过", statuses: ["FAILED", "SKIPPED"] },
];

export const QueuePage: React.FC<Props> = ({
  videos,
  vtubers,
  developerMode = false,
  onRefresh,
  onOpenReview,
  onToast,
}) => {
  const [filter, setFilter] = useState("all");
  const [showDevImport, setShowDevImport] = useState(false);
  const vtbMap = new Map(vtubers.map((v) => [v.id, v]));

  const currentFilter = FILTERS.find((f) => f.id === filter);
  const filtered = currentFilter?.statuses
    ? videos.filter((v) => currentFilter.statuses!.includes(v.status))
    : videos;

  const handleRetry = async (v: VideoRecord, target: VideoStatus) => {
    try {
      await api.retryVideo(v.id, target);
      onToast(`已重新入队：${v.video_id}`);
      await onRefresh();
    } catch (err) {
      onToast(`重试失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleRecolor = async (v: VideoRecord) => {
    try {
      await api.recolorVideo(v.id);
      onToast(`已加入重配色压制队列：${v.video_id}`);
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>串行任务队列</h2>
          <p className="md-card-subtitle">严格单任务执行，支持断点重试、改色重压与跳转审片台。</p>
        </div>
        <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
          {developerMode && (
            <button
              type="button"
              className={`md-btn ${showDevImport ? "filled" : "tonal"} sm`}
              onClick={() => setShowDevImport((v) => !v)}
            >
              <Icon name="code" size={16} />
              {showDevImport ? "收起本地导入" : "导入本地视频（开发者）"}
            </button>
          )}
          {FILTERS.map((f) => (
            <button
              key={f.id}
              type="button"
              className={`md-chip ${filter === f.id ? "selected" : ""}`}
              onClick={() => setFilter(f.id)}
            >
              {filter === f.id && <Icon name="check" size={14} />}
              {f.label}
            </button>
          ))}
        </div>
      </div>

      {developerMode && showDevImport && (
        <DevImportCard
          vtubers={vtubers}
          onImported={async () => {
            setShowDevImport(false);
            await onRefresh();
          }}
          onToast={onToast}
        />
      )}

      <div className="md-card outlined" style={{ padding: 0, overflow: "hidden" }}>
        {filtered.length === 0 ? (
          <div style={{ padding: 40, textAlign: "center" }} className="md-card-subtitle">
            当前筛选条件下暂无任务记录。
          </div>
        ) : (
          <table className="md-table">
            <thead>
              <tr>
                <th>视频标题 / ID</th>
                <th>VTB</th>
                <th>时长</th>
                <th>状态</th>
                <th>BVID / 备注</th>
                <th style={{ textAlign: "right" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((v) => {
                const vtb = v.vtuber_id != null ? vtbMap.get(v.vtuber_id) : undefined;
                return (
                  <tr key={v.id}>
                    <td style={{ maxWidth: 360 }}>
                      <div style={{ fontWeight: 600 }}>{v.title_zh || v.title_orig || v.video_id}</div>
                      {v.source_url.startsWith("http") ? (
                        <a
                          href={v.source_url}
                          target="_blank"
                          rel="noreferrer"
                          className="md-card-subtitle"
                          style={{ textDecoration: "none" }}
                        >
                          {v.video_id} ↗
                        </a>
                      ) : (
                        <span className="md-card-subtitle">本地测试 · {v.video_id}</span>
                      )}
                    </td>
                    <td>
                      {vtb ? (
                        <span className="md-row" style={{ gap: 6 }}>
                          <span
                            style={{
                              width: 10,
                              height: 10,
                              borderRadius: "50%",
                              background: vtb.primary_color,
                              display: "inline-block",
                            }}
                          />
                          {vtb.name}
                        </span>
                      ) : (
                        <span className="md-card-subtitle">-</span>
                      )}
                    </td>
                    <td className="tabular-nums">{formatDuration(v.duration_sec)}</td>
                    <td>
                      <VideoStatusPill status={v.status} />
                    </td>
                    <td style={{ maxWidth: 240 }}>
                      {v.bvid ? (
                        <span className="md-status-pill success tabular-nums">{v.bvid}</span>
                      ) : v.error_msg ? (
                        <span
                          style={{
                            color: "var(--md-sys-color-error)",
                            fontSize: 12,
                            display: "block",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                          title={v.error_msg}
                        >
                          {v.error_msg}
                        </span>
                      ) : (
                        <span className="md-card-subtitle">-</span>
                      )}
                    </td>
                    <td style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                      <div className="md-row" style={{ justifyContent: "flex-end", gap: 6 }}>
                        {v.status === "PENDING_REVIEW" && (
                          <button className="md-btn filled sm" onClick={() => onOpenReview(v.id)}>
                            审片
                          </button>
                        )}
                        {["PENDING_REVIEW", "UPLOADED", "FAILED"].includes(v.status) && v.work_dir && (
                          <button
                            className="md-btn tonal sm"
                            onClick={() => handleRecolor(v)}
                            title="读取 Nonoka 精修字幕并重新配色压制"
                          >
                            重配色压制
                          </button>
                        )}
                        {v.status === "FAILED" && (
                          <button
                            className="md-btn outlined sm"
                            onClick={() => handleRetry(v, v.work_dir ? "QUEUED_AI" : "QUEUED_DOWNLOAD")}
                          >
                            重试
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};
