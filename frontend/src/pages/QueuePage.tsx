import React, { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { VideoRecord, VideoStatus, Vtuber } from "../api/types";
import { useDialog } from "../components/ConfirmDialog";
import { DevImportCard } from "../components/DevImportCard";
import { Icon } from "../components/Icon";
import { VideoStatusPill } from "../components/StatusPill";
import { VtuberAvatar } from "../components/VtuberAvatar";
import { formatDuration } from "../theme/color";

interface Props {
  videos: VideoRecord[];
  vtubers: Vtuber[];
  developerMode?: boolean;
  autoOpenUrlForm?: boolean;
  onConsumeAutoOpen?: () => void;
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
  autoOpenUrlForm = false,
  onConsumeAutoOpen,
  onRefresh,
  onOpenReview,
  onToast,
}) => {
  const dialog = useDialog();
  const [filter, setFilter] = useState("all");
  const [showUrlForm, setShowUrlForm] = useState(false);
  const [urlInput, setUrlInput] = useState("");
  const [urlVtuberId, setUrlVtuberId] = useState("");
  const [urlTitle, setUrlTitle] = useState("");
  const [submittingUrl, setSubmittingUrl] = useState(false);
  const [showDevImport, setShowDevImport] = useState(false);
  const [expandedErrId, setExpandedErrId] = useState<number | null>(null);
  const [exportingDiag, setExportingDiag] = useState(false);
  const urlInputRef = useRef<HTMLInputElement | null>(null);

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
  const vtbMap = new Map(vtubers.map((v) => [v.id, v]));
  const ACTIVE_STATUSES = new Set<VideoStatus>([
    "WAITING_COOLDOWN",
    "QUEUED_DOWNLOAD",
    "DOWNLOADING",
    "QUEUED_AI",
    "PROCESSING_AI",
    "COLORING_ASS",
    "RENDERING",
    "POST_PROCESSING",
    "UPLOADING",
  ]);

  useEffect(() => {
    if (autoOpenUrlForm) {
      setShowUrlForm(true);
      onConsumeAutoOpen?.();
      window.setTimeout(() => urlInputRef.current?.focus(), 80);
    }
  }, [autoOpenUrlForm, onConsumeAutoOpen]);

  const handleEnqueueUrl = async () => {
    const trimmed = urlInput.trim();
    if (!trimmed) {
      onToast("请粘贴要处理的视频链接（如 YouTube 视频链接）");
      return;
    }
    setSubmittingUrl(true);
    try {
      const res = await api.enqueueVideoUrl({
        url: trimmed,
        vtuber_id: urlVtuberId ? Number(urlVtuberId) : null,
        title: urlTitle.trim(),
      });
      setUrlInput("");
      setUrlTitle("");
      setShowUrlForm(false);
      await onRefresh();
      const matchHint = res.matched_vtuber ? `（已绑定 VTB：${res.matched_vtuber}）` : "";
      onToast(
        res.requeued
          ? `已重新入队并开始全自动流程：${res.video.title_orig || res.video.video_id}${matchHint}`
          : `已加入全自动流程：${res.video.title_orig || res.video.video_id}${matchHint}`
      );
    } catch (err) {
      onToast(`添加失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSubmittingUrl(false);
    }
  };

  const currentFilter = FILTERS.find((f) => f.id === filter);
  const filtered = currentFilter?.statuses
    ? videos.filter((v) => currentFilter.statuses!.includes(v.status))
    : videos;

  const handleRetry = async (v: VideoRecord, fresh = false) => {
    try {
      await api.retryVideo(v.id, undefined, fresh);
      onToast(
        fresh
          ? `已清除旧任务缓存并全新重跑：${v.video_id}`
          : `已断点续跑（保留已下载原片与 Nonoka 缓存）：${v.video_id}`
      );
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

  const handleRepairAi = async (v: VideoRecord) => {
    const ok = await dialog.confirm({
      title: "质检并补跑缺失字幕",
      message: `确定对「${v.title_zh || v.title_orig || v.video_id}」执行 AI 分片质检与补跑吗？`,
      details: [
        "已完整转写的分片会直接命中缓存跳过（不重复消耗额度）",
        "若发现某分片字幕大段缺失，将自动跳过卡死毒点并切短补跑，随后重新分色压制",
      ],
      confirmLabel: "开始补跑",
      icon: "refresh",
    });
    if (!ok) return;
    try {
      await api.retryVideo(v.id, "QUEUED_AI", false);
      onToast(`已加入分片质检补跑队列（复用健康分片缓存）：${v.video_id}`);
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleCancel = async (v: VideoRecord) => {
    const ok = await dialog.confirm({
      title: "取消当前任务",
      message: `确定取消任务「${v.title_zh || v.title_orig || v.video_id}」吗？`,
      details: ["已完成的 AI 阶段缓存仍会保留，后续可随时断点续跑"],
      confirmLabel: "取消任务",
      cancelLabel: "继续执行",
      tone: "warning",
      icon: "warning",
    });
    if (!ok) return;
    try {
      const res = await api.cancelVideo(v.id);
      onToast(
        res.was_active
          ? `已向引擎发送取消指令，任务正在安全停止：${v.video_id}`
          : `已取消排队任务：${v.video_id}`
      );
      await onRefresh();
    } catch (err) {
      onToast(`取消失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDelete = async (v: VideoRecord) => {
    const cleanFiles = (v.status === "FAILED" || v.status === "SKIPPED") && !v.keep_forever;
    const ok = await dialog.confirm({
      title: cleanFiles ? "删除任务并清理缓存" : "移除任务记录",
      message: cleanFiles
        ? `确定删除任务「${v.title_zh || v.title_orig || v.video_id}」并清理其本地缓存文件吗？`
        : `确定从队列移除记录「${v.title_zh || v.title_orig || v.video_id}」吗？`,
      details: cleanFiles ? ["本地缓存目录将被删除，此操作不可撤销"] : ["不会删除已成品目录"],
      confirmLabel: cleanFiles ? "删除并清理" : "移除记录",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    try {
      const res = await api.deleteVideo(v.id, cleanFiles);
      onToast(res.files_deleted ? `已删除任务并清理缓存：${v.video_id}` : `已移除任务记录：${v.video_id}`);
      await onRefresh();
    } catch (err) {
      onToast(`删除失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>任务队列</h2>
          <p className="md-card-subtitle">按顺序逐个处理任务，支持断点续跑、改色重压与跳转审片台。</p>
        </div>
        <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
          <button
            type="button"
            className={`md-btn ${showUrlForm ? "tonal" : "filled"} sm`}
            onClick={() => {
              const next = !showUrlForm;
              setShowUrlForm(next);
              if (next) window.setTimeout(() => urlInputRef.current?.focus(), 80);
            }}
          >
            <Icon name={showUrlForm ? "close" : "add"} size={16} />
            {showUrlForm ? "收起链接添加" : "添加视频链接"}
          </button>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={exportingDiag}
            onClick={handleExportDiagnostics}
            title="导出脱敏诊断日志包（不含 Cookies 与 API Key）"
          >
            <Icon name="storage" size={15} />
            {exportingDiag ? "打包中..." : "导出诊断包"}
          </button>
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

      {showUrlForm && (
        <div
          className="md-card outlined md-card-reveal"
          style={{
            borderWidth: 2,
            borderColor: "var(--md-sys-color-primary)",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <div className="md-row-between" style={{ flexWrap: "wrap" }}>
            <div>
              <h3 className="md-card-title" style={{ margin: 0 }}>
                输入视频链接加入全自动流程
              </h3>
              <p className="md-card-subtitle">
                自动探测标题、时长与频道归属（自动去重并拦截直播中/私密视频），随即按序执行下载 → AI 听译 → 分色硬压 → 审片。
              </p>
            </div>
          </div>

          <div className="md-grid-3">
            <label className="md-field" style={{ gridColumn: "span 2" }}>
              <span className="md-field-label">视频链接 *（支持 YouTube 普通视频 / Shorts / 直播回放等链接）</span>
              <input
                ref={urlInputRef}
                className="md-input"
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !submittingUrl) {
                    e.preventDefault();
                    handleEnqueueUrl();
                  }
                }}
                placeholder="例如：https://www.youtube.com/watch?v=... 或 https://youtu.be/..."
              />
            </label>

            <label className="md-field">
              <span className="md-field-label">绑定 VTB 档案（可选，默认自动匹配）</span>
              <select
                className="md-select"
                value={urlVtuberId}
                onChange={(e) => setUrlVtuberId(e.target.value)}
              >
                <option value="">自动按频道匹配 / 默认配置</option>
                {vtubers.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.name} ({v.primary_color})
                  </option>
                ))}
              </select>
            </label>
          </div>

          <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
            <input
              className="md-input"
              style={{ flex: 1, minWidth: 240 }}
              value={urlTitle}
              onChange={(e) => setUrlTitle(e.target.value)}
              placeholder="可选：自定义原标题（留空自动通过 yt-dlp 获取原视频标题）"
            />
            <button
              type="button"
              className="md-btn filled"
              disabled={submittingUrl || !urlInput.trim()}
              onClick={handleEnqueueUrl}
            >
              <Icon
                name={submittingUrl ? "refresh" : "play"}
                size={18}
                className={submittingUrl ? "md-spin" : undefined}
              />
              {submittingUrl ? "解析并入队中..." : "加入全自动烤肉队列"}
            </button>
          </div>
        </div>
      )}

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
                        <span className="md-row" style={{ gap: 8 }}>
                          {vtb.avatar_cached ? (
                            <VtuberAvatar vtuber={vtb} size={24} />
                          ) : (
                            <span
                              style={{
                                width: 10,
                                height: 10,
                                borderRadius: "50%",
                                background: vtb.primary_color,
                                display: "inline-block",
                              }}
                            />
                          )}
                          {vtb.name}
                        </span>
                      ) : (
                        <span className="md-card-subtitle">-</span>
                      )}
                    </td>
                    <td className="tabular-nums">{formatDuration(v.duration_sec)}</td>
                    <td>
                      <div style={{ display: "flex", flexDirection: "column", gap: 4, alignItems: "flex-start" }}>
                        <VideoStatusPill status={v.status} />
                        {v.status === "FAILED" && v.next_retry_at && (
                          <span
                            className="md-status-pill primary tabular-nums"
                            style={{ fontSize: 11, padding: "2px 8px" }}
                            title={`自动指数退避重试排程时间：${v.next_retry_at}`}
                          >
                            自动重试 #{v.retry_count || 1} · {new Date(v.next_retry_at).toLocaleTimeString()}
                          </span>
                        )}
                      </div>
                    </td>
                    <td style={{ maxWidth: 240 }}>
                      {v.bvid ? (
                        <span className="md-status-pill success tabular-nums">{v.bvid}</span>
                      ) : v.error_msg ? (
                        <button
                          type="button"
                          onClick={() => setExpandedErrId(expandedErrId === v.id ? null : v.id)}
                          style={{
                            color: "var(--md-sys-color-error)",
                            fontSize: 12,
                            display: "block",
                            textAlign: "left",
                            background: "transparent",
                            border: "none",
                            padding: 0,
                            cursor: "pointer",
                            maxWidth: "100%",
                            overflow: expandedErrId === v.id ? "visible" : "hidden",
                            textOverflow: expandedErrId === v.id ? "clip" : "ellipsis",
                            whiteSpace: expandedErrId === v.id ? "pre-wrap" : "nowrap",
                            wordBreak: "break-word",
                          }}
                          title="点击展开/收起完整说明"
                        >
                          {v.error_msg}
                        </button>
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
                        {(ACTIVE_STATUSES.has(v.status) || (v.status === "FAILED" && Boolean(v.next_retry_at))) && (
                          <button
                            className="md-btn outlined sm"
                            onClick={() => handleCancel(v)}
                            title={
                              v.status === "FAILED"
                                ? "停止本次自动重试排程"
                                : "安全中止排队或运行中的任务"
                            }
                          >
                            {v.status === "FAILED" ? "停止重试" : "取消"}
                          </button>
                        )}
                        {["PENDING_REVIEW", "UPLOADED"].includes(v.status) && v.work_dir && (
                          <button
                            className="md-btn outlined sm"
                            onClick={() => handleRepairAi(v)}
                            title="复用完整分片缓存，仅自动检测并补跑缺失分片后重新分色压制"
                          >
                            补跑缺段
                          </button>
                        )}
                        {["PENDING_REVIEW", "UPLOADED", "FAILED", "SKIPPED"].includes(v.status) && v.work_dir && (
                          <button
                            className="md-btn tonal sm"
                            onClick={() => handleRecolor(v)}
                            title="读取 Nonoka 精修字幕并重新配色压制"
                          >
                            重配色压制
                          </button>
                        )}
                        {(v.status === "FAILED" || v.status === "SKIPPED") && (
                          <>
                            <button
                              className="md-btn outlined sm"
                              onClick={() => handleRetry(v, false)}
                              title="原地断点续跑：保留已下载原片与 Nonoka 云端转写/翻译缓存，避免重复扣费"
                            >
                              {v.nonoka_task_id ? "续跑重试" : "重试"}
                            </button>
                            {v.nonoka_task_id && (
                              <button
                                className="md-btn text sm"
                                onClick={() => handleRetry(v, true)}
                                title="忽略上次任务缓存，新建 Nonoka 任务从头重跑"
                              >
                                全新重跑
                              </button>
                            )}
                          </>
                        )}
                        {!ACTIVE_STATUSES.has(v.status) && v.status !== "UPLOADING" && (
                          <button
                            className="md-icon-btn"
                            onClick={() => handleDelete(v)}
                            title="删除任务记录"
                          >
                            <Icon name="delete" size={16} />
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
