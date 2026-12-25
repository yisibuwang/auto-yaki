import React, { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { VideoRecord, VideoStatus, Vtuber } from "../api/types";
import { formatDuration } from "../theme/color";
import { Icon } from "./Icon";
import { VideoStatusPill } from "./StatusPill";
import { VtuberAvatar } from "./VtuberAvatar";

interface Props {
  videos: VideoRecord[];
  vtubers: Vtuber[];
  activeId: number | null;
  onSelectVideo: (id: number) => void;
}

type PickerStatusFilter = "all" | "PENDING_REVIEW" | "UPLOADING" | "UPLOADED" | "other";
type PickerSortBy =
  | "review_priority"
  | "updated_at"
  | "created_at"
  | "published_at"
  | "duration_sec"
  | "title";
type PickerSortDir = "desc" | "asc";

const REVIEW_PRIORITY_RANK: Record<string, number> = {
  PENDING_REVIEW: 1,
  UPLOADING: 2,
  POST_PROCESSING: 3,
  UPLOADED: 4,
};

function parseTimeMs(raw?: string): number {
  if (!raw) return 0;
  const t = raw.trim();
  if (!t) return 0;
  const norm = /^\d{4}-\d{2}-\d{2}$/.test(t) ? `${t}T00:00:00Z` : t;
  const ms = Date.parse(norm);
  return Number.isNaN(ms) ? 0 : ms;
}

function formatCompactTime(raw?: string, dateOnly = false): string {
  const ms = parseTimeMs(raw);
  if (!ms) return "-";
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  const mm = pad(d.getMonth() + 1);
  const dd = pad(d.getDate());
  if (dateOnly) return `${d.getFullYear()}-${mm}-${dd}`;
  const sameYear = d.getFullYear() === new Date().getFullYear();
  const datePart = sameYear ? `${mm}-${dd}` : `${d.getFullYear()}-${mm}-${dd}`;
  return `${datePart} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const VideoThumb: React.FC<{ video: VideoRecord; width: number; height: number }> = ({
  video,
  width,
  height,
}) => {
  const [stage, setStage] = useState<"marked" | "source" | "none">("marked");
  useEffect(() => {
    setStage("marked");
  }, [video.id, video.updated_at]);

  if (stage === "none") {
    return (
      <div
        style={{
          width,
          height,
          borderRadius: 8,
          background: "var(--md-sys-color-surface-container-highest)",
          color: "var(--md-sys-color-on-surface-variant)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
        }}
      >
        <Icon name="review" size={18} />
      </div>
    );
  }

  const file = stage === "marked" ? "cover_marked.jpg" : "source.jpg";
  return (
    <img
      src={`/api/videos/${video.id}/media/${file}?t=${encodeURIComponent(video.updated_at || "")}`}
      alt=""
      loading="lazy"
      onError={() => setStage((prev) => (prev === "marked" ? "source" : "none"))}
      style={{
        width,
        height,
        borderRadius: 8,
        objectFit: "cover",
        background: "var(--md-sys-color-surface-container-highest)",
        flexShrink: 0,
        display: "block",
      }}
    />
  );
};

export const ReviewVideoPicker: React.FC<Props> = ({
  videos,
  vtubers,
  activeId,
  onSelectVideo,
}) => {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [statusFilter, setStatusFilter] = useState<PickerStatusFilter>("all");
  const [vtuberFilter, setVtuberFilter] = useState<string>("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [sortBy, setSortBy] = useState<PickerSortBy>(() => {
    const saved = window.localStorage.getItem("ay_review_picker_sort_by");
    if (
      saved === "review_priority" ||
      saved === "updated_at" ||
      saved === "created_at" ||
      saved === "published_at" ||
      saved === "duration_sec" ||
      saved === "title"
    ) {
      return saved;
    }
    return "review_priority";
  });
  const [sortDir, setSortDir] = useState<PickerSortDir>(() => {
    return window.localStorage.getItem("ay_review_picker_sort_dir") === "asc" ? "asc" : "desc";
  });
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const vtbMap = useMemo(() => new Map(vtubers.map((v) => [v.id, v])), [vtubers]);

  useEffect(() => {
    window.localStorage.setItem("ay_review_picker_sort_by", sortBy);
  }, [sortBy]);

  useEffect(() => {
    window.localStorage.setItem("ay_review_picker_sort_dir", sortDir);
  }, [sortDir]);

  useEffect(() => {
    if (!drawerOpen) return;
    const t = window.setTimeout(() => searchInputRef.current?.focus(), 60);
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDrawerOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(t);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [drawerOpen]);

  const counts = useMemo(() => {
    let pending = 0;
    let uploading = 0;
    let uploaded = 0;
    let other = 0;
    for (const v of videos) {
      if (v.status === "PENDING_REVIEW") pending += 1;
      else if (v.status === "UPLOADING") uploading += 1;
      else if (v.status === "UPLOADED") uploaded += 1;
      else other += 1;
    }
    return { all: videos.length, PENDING_REVIEW: pending, UPLOADING: uploading, UPLOADED: uploaded, other };
  }, [videos]);

  const filteredVideos = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = videos.filter((v) => {
      if (statusFilter === "PENDING_REVIEW" && v.status !== "PENDING_REVIEW") return false;
      if (statusFilter === "UPLOADING" && v.status !== "UPLOADING") return false;
      if (statusFilter === "UPLOADED" && v.status !== "UPLOADED") return false;
      if (
        statusFilter === "other" &&
        ["PENDING_REVIEW", "UPLOADING", "UPLOADED"].includes(v.status)
      ) {
        return false;
      }
      if (vtuberFilter === "none") {
        if (v.vtuber_id != null) return false;
      } else if (vtuberFilter !== "all") {
        if (v.vtuber_id !== Number(vtuberFilter)) return false;
      }
      if (q) {
        const vtbName = (v.vtuber_id != null ? vtbMap.get(v.vtuber_id)?.name : "") || "";
        const hay = `${v.title_zh} ${v.title_orig} ${v.video_id} ${v.bvid} ${vtbName}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const dir = sortDir === "asc" ? 1 : -1;
    return [...list].sort((a, b) => {
      let cmp = 0;
      if (sortBy === "review_priority") {
        const ra = REVIEW_PRIORITY_RANK[a.status] ?? 99;
        const rb = REVIEW_PRIORITY_RANK[b.status] ?? 99;
        cmp = sortDir === "desc" ? ra - rb : rb - ra;
        if (cmp === 0) cmp = parseTimeMs(b.updated_at) - parseTimeMs(a.updated_at);
        return cmp !== 0 ? cmp : b.id - a.id;
      }
      if (sortBy === "updated_at") {
        cmp = (parseTimeMs(a.updated_at) - parseTimeMs(b.updated_at)) * dir;
      } else if (sortBy === "created_at") {
        cmp = (parseTimeMs(a.created_at) - parseTimeMs(b.created_at)) * dir;
      } else if (sortBy === "published_at") {
        const ta = parseTimeMs(a.published_at) || parseTimeMs(a.created_at);
        const tb = parseTimeMs(b.published_at) || parseTimeMs(b.created_at);
        cmp = (ta - tb) * dir;
      } else if (sortBy === "duration_sec") {
        cmp = ((a.duration_sec || 0) - (b.duration_sec || 0)) * dir;
      } else if (sortBy === "title") {
        const ta = (a.title_zh || a.title_orig || a.video_id).toLowerCase();
        const tb = (b.title_zh || b.title_orig || b.video_id).toLowerCase();
        cmp = ta.localeCompare(tb, "zh-CN") * dir;
      }
      return cmp !== 0 ? cmp : (a.id - b.id) * dir;
    });
  }, [videos, statusFilter, vtuberFilter, searchQuery, sortBy, sortDir, vtbMap]);

  if (videos.length === 0) return null;

  const activeVideo = videos.find((v) => v.id === activeId) ?? videos[0];
  const activeVtb =
    activeVideo?.vtuber_id != null ? vtbMap.get(activeVideo.vtuber_id) : undefined;
  const navPool = filteredVideos.length > 0 ? filteredVideos : videos;
  const activeIdx = navPool.findIndex((v) => v.id === activeVideo.id);
  const canStep = navPool.length > 1;
  const hasFilters =
    statusFilter !== "all" || vtuberFilter !== "all" || searchQuery.trim() !== "";

  const handleStep = (delta: -1 | 1) => {
    if (!canStep) return;
    if (activeIdx === -1) {
      onSelectVideo(navPool[0].id);
      return;
    }
    const nextIdx = (activeIdx + delta + navPool.length) % navPool.length;
    onSelectVideo(navPool[nextIdx].id);
  };

  const FILTER_CHIPS: Array<{ id: PickerStatusFilter; label: string; count: number }> = [
    { id: "all", label: "全部", count: counts.all },
    { id: "PENDING_REVIEW", label: "待审片", count: counts.PENDING_REVIEW },
    { id: "UPLOADING", label: "投稿中", count: counts.UPLOADING },
    { id: "UPLOADED", label: "已投稿", count: counts.UPLOADED },
    ...(counts.other > 0 ? [{ id: "other" as const, label: "其他", count: counts.other }] : []),
  ];

  return (
    <>
      {/* Compact Active-Video Bar with Prev/Next Stepper & Drawer Trigger */}
      <div
        className="md-card outlined md-row-between"
        style={{ padding: "10px 14px", gap: 12, flexWrap: "wrap" }}
      >
        <div
          className="md-row"
          style={{ flex: 1, minWidth: 260, gap: 12, cursor: "pointer" }}
          onClick={() => setDrawerOpen(true)}
          title="点击打开视频列表检索并切换"
        >
          <VideoThumb video={activeVideo} width={76} height={43} />
          <div style={{ minWidth: 0, flex: 1 }}>
            <div
              style={{
                fontWeight: 700,
                fontSize: 14,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {activeVideo.title_zh || activeVideo.title_orig || activeVideo.video_id}
            </div>
            <div className="md-row" style={{ gap: 8, marginTop: 3, flexWrap: "wrap" }}>
              <VideoStatusPill status={activeVideo.status as VideoStatus} liveStatus={activeVideo.live_status} />
              {activeVtb && (
                <span className="md-row" style={{ gap: 5, fontSize: 12 }}>
                  {activeVtb.avatar_cached ? (
                    <VtuberAvatar vtuber={activeVtb} size={18} />
                  ) : (
                    <span
                      style={{
                        width: 8,
                        height: 8,
                        borderRadius: "50%",
                        background: activeVtb.primary_color,
                        display: "inline-block",
                      }}
                    />
                  )}
                  <span>{activeVtb.name}</span>
                </span>
              )}
              <span className="md-card-subtitle tabular-nums">
                {formatDuration(activeVideo.duration_sec)}
              </span>
              {activeVideo.bvid && (
                <span className="md-card-subtitle tabular-nums" style={{ color: "var(--md-sys-color-primary)" }}>
                  {activeVideo.bvid}
                </span>
              )}
              <span className="md-card-subtitle tabular-nums">
                更新 {formatCompactTime(activeVideo.updated_at)}
              </span>
            </div>
          </div>
        </div>

        <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
          {counts.PENDING_REVIEW > 0 && (
            <span className="md-status-pill warning tabular-nums">
              待审 {counts.PENDING_REVIEW}
            </span>
          )}
          <span className="md-card-subtitle tabular-nums" style={{ padding: "0 4px" }}>
            {activeIdx >= 0 ? `${activeIdx + 1} / ${navPool.length}` : `共 ${videos.length} 条`}
          </span>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={!canStep}
            onClick={() => handleStep(-1)}
            title="切换至上一条视频"
          >
            ← 上一条
          </button>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={!canStep}
            onClick={() => handleStep(1)}
            title="切换至下一条视频"
          >
            下一条 →
          </button>
          <button
            type="button"
            className="md-btn tonal sm"
            onClick={() => setDrawerOpen(true)}
          >
            <Icon name="queue" size={15} />
            选择视频 ({videos.length})
          </button>
        </div>
      </div>

      {/* MD3 Slide-Over Video Picker Side Sheet */}
      {drawerOpen &&
        createPortal(
          <div className="md-scrim" onClick={() => setDrawerOpen(false)}>
            <div
              className="md-side-sheet"
              role="dialog"
              aria-modal="true"
              aria-label="选择审片视频"
              style={{ width: "min(580px, 95vw)" }}
              onClick={(e) => e.stopPropagation()}
            >
              <div className="md-side-sheet-header">
                <div>
                  <h3 style={{ margin: 0, fontSize: 18 }}>选择审片视频</h3>
                  <div className="md-card-subtitle tabular-nums">
                    共 {videos.length} 条可审片记录 · 当前匹配 {filteredVideos.length} 条
                  </div>
                </div>
                <button
                  type="button"
                  className="md-icon-btn"
                  onClick={() => setDrawerOpen(false)}
                  title="关闭 (Esc)"
                >
                  <Icon name="close" />
                </button>
              </div>

              {/* Filter & Sort Controls */}
              <div
                style={{
                  padding: "12px 20px",
                  borderBottom: "1px solid var(--md-sys-color-outline-variant)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                }}
              >
                <div style={{ position: "relative" }}>
                  <input
                    ref={searchInputRef}
                    className="md-input"
                    style={{ paddingRight: searchQuery ? 32 : 14 }}
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="搜索中文标题 / 原标题 / 视频 ID / BVID / VTB..."
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      className="md-icon-btn"
                      style={{
                        position: "absolute",
                        right: 4,
                        top: "50%",
                        transform: "translateY(-50%)",
                        width: 26,
                        height: 26,
                      }}
                      onClick={() => setSearchQuery("")}
                      title="清空搜索"
                    >
                      <Icon name="close" size={14} />
                    </button>
                  )}
                </div>

                <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                  {FILTER_CHIPS.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      aria-pressed={statusFilter === c.id}
                      className={`md-chip ${statusFilter === c.id ? "selected" : ""}`}
                      style={{ height: 28, fontSize: 12, padding: "0 10px" }}
                      onClick={() => setStatusFilter(c.id)}
                    >
                      {statusFilter === c.id && <Icon name="check" size={13} />}
                      {c.label}
                      <span className="tabular-nums" style={{ opacity: 0.72 }}>
                        {c.count}
                      </span>
                    </button>
                  ))}
                </div>

                <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
                  <select
                    className="md-select"
                    style={{ flex: 1, minWidth: 145, padding: "7px 10px", fontSize: 13 }}
                    value={vtuberFilter}
                    onChange={(e) => setVtuberFilter(e.target.value)}
                  >
                    <option value="all">全部 VTB 档案</option>
                    <option value="none">未绑定 VTB</option>
                    {vtubers.map((v) => (
                      <option key={v.id} value={String(v.id)}>
                        {v.name}
                      </option>
                    ))}
                  </select>

                  <select
                    className="md-select"
                    style={{ flex: 1, minWidth: 150, padding: "7px 10px", fontSize: 13 }}
                    value={sortBy}
                    onChange={(e) => {
                      const next = e.target.value as PickerSortBy;
                      setSortBy(next);
                      setSortDir(next === "title" ? "asc" : "desc");
                    }}
                  >
                    <option value="review_priority">待审片优先</option>
                    <option value="updated_at">按最近更新</option>
                    <option value="created_at">按入队时间</option>
                    <option value="published_at">按原视频发布时间</option>
                    <option value="duration_sec">按视频时长</option>
                    <option value="title">按标题名称</option>
                  </select>

                  <button
                    type="button"
                    className="md-btn outlined sm"
                    onClick={() => setSortDir((d) => (d === "desc" ? "asc" : "desc"))}
                  >
                    {sortDir === "desc" ? "降序 ↓" : "升序 ↑"}
                  </button>

                  {hasFilters && (
                    <button
                      type="button"
                      className="md-btn text sm"
                      onClick={() => {
                        setStatusFilter("all");
                        setVtuberFilter("all");
                        setSearchQuery("");
                      }}
                    >
                      重置
                    </button>
                  )}
                </div>
              </div>

              {/* Scrollable Visual Video Cards */}
              <div className="md-side-sheet-body" style={{ padding: "14px 20px", gap: 10 }}>
                {filteredVideos.length === 0 ? (
                  <div
                    className="md-card"
                    style={{ padding: 32, textAlign: "center" }}
                  >
                    <div style={{ fontWeight: 600, marginBottom: 4 }}>未找到匹配的视频</div>
                    <div className="md-card-subtitle">尝试更换关键词或清空筛选条件</div>
                  </div>
                ) : (
                  filteredVideos.map((v) => {
                    const isSelected = v.id === activeVideo.id;
                    const vtb = v.vtuber_id != null ? vtbMap.get(v.vtuber_id) : undefined;
                    const displayTitle = v.title_zh || v.title_orig || v.video_id;
                    const showOrig = Boolean(v.title_orig && v.title_zh && v.title_orig !== v.title_zh);
                    return (
                      <button
                        key={v.id}
                        type="button"
                        onClick={() => {
                          onSelectVideo(v.id);
                          setDrawerOpen(false);
                        }}
                        style={{
                          width: "100%",
                          textAlign: "left",
                          padding: 10,
                          borderRadius: "var(--md-sys-shape-md)",
                          border: isSelected
                            ? "2px solid var(--md-sys-color-primary)"
                            : "1px solid var(--md-sys-color-outline-variant)",
                          background: isSelected
                            ? "color-mix(in srgb, var(--md-sys-color-primary-container) 42%, var(--md-sys-color-surface-container-lowest))"
                            : "var(--md-sys-color-surface-container-lowest)",
                          color: "inherit",
                          fontFamily: "inherit",
                          cursor: "pointer",
                          display: "flex",
                          gap: 12,
                          alignItems: "flex-start",
                        }}
                      >
                        <VideoThumb video={v} width={96} height={54} />
                        <div style={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: 4 }}>
                          <div className="md-row-between" style={{ alignItems: "flex-start", gap: 6 }}>
                            <div
                              style={{
                                fontWeight: 650,
                                fontSize: 13.5,
                                lineHeight: 1.35,
                                display: "-webkit-box",
                                WebkitLineClamp: 2,
                                WebkitBoxOrient: "vertical",
                                overflow: "hidden",
                              }}
                            >
                              {displayTitle}
                            </div>
                            {isSelected && (
                              <span
                                className="md-status-pill primary"
                                style={{ height: 22, padding: "0 8px", fontSize: 11, flexShrink: 0 }}
                              >
                                当前
                              </span>
                            )}
                          </div>
                          {showOrig && (
                            <div
                              className="md-card-subtitle"
                              style={{
                                fontSize: 11.5,
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {v.title_orig}
                            </div>
                          )}
                          <div className="md-row" style={{ gap: 6, flexWrap: "wrap", marginTop: 2 }}>
                            <VideoStatusPill status={v.status} liveStatus={v.live_status} />
                            {vtb && (
                              <span className="md-row" style={{ gap: 4, fontSize: 11.5 }}>
                                {vtb.avatar_cached ? (
                                  <VtuberAvatar vtuber={vtb} size={16} />
                                ) : (
                                  <span
                                    style={{
                                      width: 8,
                                      height: 8,
                                      borderRadius: "50%",
                                      background: vtb.primary_color,
                                      display: "inline-block",
                                    }}
                                  />
                                )}
                                <span>{vtb.name}</span>
                              </span>
                            )}
                            <span className="md-card-subtitle tabular-nums" style={{ fontSize: 11.5 }}>
                              {formatDuration(v.duration_sec)}
                            </span>
                            {v.bvid && (
                              <span
                                className="md-card-subtitle tabular-nums"
                                style={{ fontSize: 11.5, color: "var(--md-sys-color-primary)" }}
                              >
                                {v.bvid}
                              </span>
                            )}
                            <span
                              className="md-card-subtitle tabular-nums"
                              style={{ fontSize: 11, marginLeft: "auto" }}
                            >
                              {sortBy === "published_at"
                                ? formatCompactTime(v.published_at, true)
                                : sortBy === "created_at"
                                  ? formatCompactTime(v.created_at)
                                  : formatCompactTime(v.updated_at)}
                            </span>
                          </div>
                        </div>
                      </button>
                    );
                  })
                )}
              </div>
            </div>
          </div>,
          document.body
        )}
    </>
  );
};
