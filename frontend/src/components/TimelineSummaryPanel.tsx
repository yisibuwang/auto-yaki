import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  TimelineChapter,
  TimelineItem,
  TimelineMode,
  TimelinePublishOptions,
  TimelineResponse,
} from "../api/types";
import { Icon } from "./Icon";

interface Props {
  videoId: number;
  bvid: string;
  hasVideoPlayer: boolean;
  hasSubtitles: boolean;
  globalTimelineEnabled: boolean;
  onSeekToSec: (sec: number) => void;
  getCurrentPlayerSec: () => number | null;
  onInsertOutlineToDesc: (outline: string) => void;
  onToast: (msg: string) => void;
}

function fmtSec(seconds: number): string {
  const total = Math.max(0, Math.round(seconds || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function parseSecInput(raw: string): number | null {
  const clean = (raw || "").trim().replace(/：/g, ":");
  if (!clean) return null;
  if (/^\d+$/.test(clean)) return Math.max(0, Number(clean));
  const parts = clean.split(":").map((p) => Number(p));
  if (parts.some((n) => !Number.isFinite(n) || n < 0)) return null;
  if (parts.length === 2) return Math.round(parts[0] * 60 + parts[1]);
  if (parts.length === 3) return Math.round(parts[0] * 3600 + parts[1] * 60 + parts[2]);
  return null;
}

function statusPillInfo(status: string, kind: "comment" | "chapters"): { label: string; tone: string } | null {
  if (!status) return null;
  if (kind === "comment") {
    if (status === "pinned") return { label: "评论已置顶", tone: "success" };
    if (status === "posted") return { label: "已发评（待置顶）", tone: "primary" };
    if (status === "pending") return { label: "待公开自动发评", tone: "warning" };
    if (status === "hidden") return { label: "疑似被吞 / 审核中", tone: "warning" };
    if (status === "failed") return { label: "发评失败", tone: "error" };
    if (status === "skipped") return { label: "已停止自动发评", tone: "neutral" };
  } else {
    if (status === "submitted") return { label: "分段看点已提交", tone: "success" };
    if (status === "pending") return { label: "待过审提交看点", tone: "warning" };
    if (status === "failed") return { label: "看点提交失败", tone: "error" };
    if (status === "skipped") return { label: "已跳过看点", tone: "neutral" };
  }
  return null;
}

export const TimelineSummaryPanel: React.FC<Props> = ({
  videoId,
  bvid,
  hasVideoPlayer,
  hasSubtitles,
  globalTimelineEnabled,
  onSeekToSec,
  getCurrentPlayerSec,
  onInsertOutlineToDesc,
  onToast,
}) => {
  const [data, setData] = useState<TimelineResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [activeTab, setActiveTab] = useState<"items" | "chapters">("items");

  const [genMode, setGenMode] = useState<TimelineMode>("auto");
  const [customPrompt, setCustomPrompt] = useState("");
  const [genEnableChapters, setGenEnableChapters] = useState(false);

  const [itemsDraft, setItemsDraft] = useState<TimelineItem[]>([]);
  const [chaptersDraft, setChaptersDraft] = useState<TimelineChapter[]>([]);
  const [pubOpts, setPubOpts] = useState<TimelinePublishOptions>({
    auto_post_comment: false,
    auto_pin_comment: true,
    enable_chapters: false,
    auto_submit_chapters: false,
    comment_header: "📌 本期空降目录（AI 自动整理，点击时间跳转）",
    comment_overflow_policy: "split_reply",
  });

  const [dirty, setDirty] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [saving, setSaving] = useState(false);
  const [publishingComment, setPublishingComment] = useState(false);
  const [publishingChapters, setPublishingChapters] = useState(false);

  const hydrate = useCallback((res: TimelineResponse, allowExpand: boolean) => {
    setData(res);
    if (res.summary) {
      setItemsDraft(res.summary.items || []);
      setChaptersDraft(res.summary.chapters || []);
      setPubOpts(res.summary.publish_options);
      setGenMode(res.summary.mode || "auto");
      setCustomPrompt(res.summary.custom_prompt || "");
      setGenEnableChapters(Boolean(res.summary.publish_options?.enable_chapters));
      if (allowExpand) setExpanded(true);
    } else {
      setItemsDraft([]);
      setChaptersDraft([]);
      setGenMode(res.config_effective?.default_mode || "auto");
      setGenEnableChapters(Boolean(res.config_effective?.enable_chapters));
      setPubOpts({
        auto_post_comment: Boolean(res.config_effective?.auto_post_comment),
        auto_pin_comment: res.config_effective?.auto_pin_comment !== false,
        enable_chapters: Boolean(res.config_effective?.enable_chapters),
        auto_submit_chapters: Boolean(res.config_effective?.auto_submit_chapters),
        comment_header: "📌 本期空降目录（AI 自动整理，点击时间跳转）",
        comment_overflow_policy: "split_reply",
      });
      if (allowExpand) setExpanded(Boolean(res.config_effective?.enabled));
    }
    setDirty(false);
  }, []);

  const loadTimeline = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.getVideoTimeline(videoId);
      hydrate(res, true);
    } catch {
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [videoId, hydrate]);

  useEffect(() => {
    setActiveTab("items");
    loadTimeline();
  }, [loadTimeline]);

  const handleGenerate = async () => {
    if (generating) return;
    setGenerating(true);
    try {
      const res = await api.generateVideoTimeline(videoId, {
        mode: genMode,
        custom_prompt: customPrompt.trim(),
        enable_chapters: genEnableChapters,
      });
      hydrate(res, true);
      setExpanded(true);
      onToast(
        `AI 时间轴已生成：${res.summary?.items.length || 0} 条空降点` +
          (res.summary?.chapters.length ? `，${res.summary.chapters.length} 段看点` : "")
      );
    } catch (err) {
      onToast(`生成时间轴失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setGenerating(false);
    }
  };

  const handleSave = async (renormalizeChapters = false) => {
    if (!data?.exists || saving) return;
    setSaving(true);
    try {
      const res = await api.updateVideoTimeline(videoId, {
        items: itemsDraft,
        chapters: chaptersDraft,
        publish_options: pubOpts,
        renormalize_chapters: renormalizeChapters,
      });
      hydrate(res, true);
      onToast(renormalizeChapters ? "已按 B 站规则规整分段看点并保存" : "已保存时间轴修改");
    } catch (err) {
      onToast(`保存时间轴失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleCopyText = async (text: string, label: string) => {
    if (!text.trim()) {
      onToast(`暂无可复制的${label}`);
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      onToast(`已复制${label}到剪贴板`);
    } catch {
      onToast("浏览器限制自动复制，请从预览框手动全选复制");
    }
  };

  const handlePublishComment = async () => {
    if (!bvid) {
      onToast("请先完成 B 站投稿获得 BVID 后再发布空降评论");
      return;
    }
    if (dirty) {
      await handleSave(false);
    }
    setPublishingComment(true);
    try {
      const res = await api.publishVideoTimelineComment(videoId);
      hydrate(res.timeline, true);
      onToast(String(res.result?.message || "空降目录评论已发布"));
    } catch (err) {
      onToast(err instanceof Error ? err.message : String(err));
      await loadTimeline();
    } finally {
      setPublishingComment(false);
    }
  };

  const handlePublishChapters = async () => {
    if (!bvid) {
      onToast("请先完成 B 站投稿获得 BVID 后再提交分段看点");
      return;
    }
    if (dirty) {
      await handleSave(true);
    }
    setPublishingChapters(true);
    try {
      const res = await api.publishVideoTimelineChapters(videoId);
      hydrate(res.timeline, true);
      onToast(String(res.result?.message || "分段看点已提交"));
    } catch (err) {
      onToast(err instanceof Error ? err.message : String(err));
      await loadTimeline();
    } finally {
      setPublishingChapters(false);
    }
  };

  const addManualItem = () => {
    const curSec = getCurrentPlayerSec() ?? 0;
    setDirty(true);
    setItemsDraft((prev) => [
      ...prev,
      {
        id: `it_new_${Date.now()}`,
        seg_id: null,
        start_sec: Math.max(0, Math.round(curSec)),
        end_sec: null,
        label: "新话题",
        detail: "",
        importance: 3,
        selected: true,
      },
    ]);
  };

  const addManualChapter = () => {
    const curSec = getCurrentPlayerSec() ?? 0;
    setDirty(true);
    setChaptersDraft((prev) => [
      ...prev,
      {
        id: `ch_new_${Date.now()}`,
        from_sec: Math.max(0, Math.round(curSec)),
        to_sec: Math.max(5, Math.round(curSec) + 60),
        title: "新分段",
        selected: true,
      },
    ]);
  };

  const commentPill = statusPillInfo(data?.publish_state?.comment_status || "", "comment");
  const chapterPill = statusPillInfo(data?.publish_state?.chapters_status || "", "chapters");
  const showChaptersTab = Boolean(pubOpts.enable_chapters || chaptersDraft.length > 0);
  const canGenerate = hasSubtitles || Boolean(data?.has_subtitles);
  void globalTimelineEnabled;

  // Minimal 1-row collapsed entry when feature is disabled and no timeline has been generated yet
  if (!expanded) {
    return (
      <div
        className="md-card md-row-between"
        style={{ padding: "10px 14px", gap: 10, flexWrap: "wrap" }}
      >
        <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Icon name="queue" size={16} />
          <strong style={{ fontSize: 13.5 }}>AI 时间轴空降目录</strong>
          {data?.exists && (
            <span className="md-status-pill primary">
              {data.summary?.items.length || 0} 条空降点
            </span>
          )}
          {commentPill && <span className={`md-status-pill ${commentPill.tone}`}>{commentPill.label}</span>}
          {chapterPill && <span className={`md-status-pill ${chapterPill.tone}`}>{chapterPill.label}</span>}
        </div>
        <button
          type="button"
          className="md-btn tonal sm"
          disabled={loading}
          onClick={() => setExpanded(true)}
        >
          {data?.exists ? "展开编辑" : "展开 / 手动生成"}
        </button>
      </div>
    );
  }

  return (
    <div className="md-card" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {/* Header */}
      <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
        <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
          <h3 className="md-card-title" style={{ margin: 0 }}>
            AI 时间轴空降目录
          </h3>
          {data?.summary?.detected_type && (
            <span className="md-status-pill primary">{data.summary.detected_type}</span>
          )}
          {commentPill && <span className={`md-status-pill ${commentPill.tone}`}>{commentPill.label}</span>}
          {chapterPill && <span className={`md-status-pill ${chapterPill.tone}`}>{chapterPill.label}</span>}
        </div>
        <button type="button" className="md-btn text sm" onClick={() => setExpanded(false)}>
          收起
        </button>
      </div>

      {/* Stale warning if subtitles / cuts changed in Nonoka */}
      {data?.stale && (
        <div
          className="md-banner warning"
          style={{ padding: "8px 10px", borderRadius: 10, fontSize: 12 }}
        >
          <Icon name="warning" size={16} />
          <span>{data.stale_reason}</span>
        </div>
      )}

      {/* Generation Controls */}
      <div
        style={{
          padding: 10,
          borderRadius: 10,
          background: "var(--md-sys-color-surface-container-lowest)",
          border: "1px solid var(--md-sys-color-outline-variant)",
          display: "flex",
          flexDirection: "column",
          gap: 8,
        }}
      >
        <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
          <select
            className="md-select"
            style={{ height: 32, padding: "2px 8px", fontSize: 12.5, flex: 1, minWidth: 150 }}
            value={genMode}
            onChange={(e) => setGenMode(e.target.value as TimelineMode)}
          >
            <option value="auto">模式：自动识别</option>
            <option value="qa_list">模式：30问/条目逐项</option>
            <option value="highlights">模式：联动/杂谈高光</option>
          </select>
          <label className="md-row" style={{ gap: 6, cursor: "pointer", fontSize: 12 }}>
            <input
              type="checkbox"
              className="md-checkbox"
              checked={genEnableChapters}
              onChange={(e) => setGenEnableChapters(e.target.checked)}
            />
            <span>同步生成分段看点</span>
          </label>
          <button
            type="button"
            className="md-btn filled sm"
            disabled={generating || !canGenerate}
            onClick={handleGenerate}
            title={!canGenerate ? "需先完成 AI 听译生成字幕文件" : "基于当前剪辑后字幕生成时间轴"}
          >
            <Icon name="refresh" size={14} className={generating ? "md-spin" : undefined} />
            {generating ? "AI 分析字幕中..." : data?.exists ? "重新生成" : "生成 AI 时间轴"}
          </button>
        </div>

        <input
          className="md-input"
          style={{ padding: "6px 10px", fontSize: 12.5 }}
          maxLength={400}
          value={customPrompt}
          onChange={(e) => setCustomPrompt(e.target.value)}
          placeholder="可选引导提示（例如：这是30问杂谈请列出全部30题 / 重点抓爆笑互动）"
        />

        {data?.summary && (data.summary.model_used || data.summary.used_youtube_chapters) && (
          <div className="md-card-subtitle" style={{ fontSize: 11.5 }}>
            {data.summary.model_used ? `模型：${data.summary.model_used}` : ""}
            {data.summary.model_used && data.summary.used_youtube_chapters ? " · " : ""}
            {data.summary.used_youtube_chapters ? "已参考原 YouTube 章节" : ""}
          </div>
        )}
      </div>

      {/* Warnings from LLM */}
      {data?.summary?.warnings && data.summary.warnings.length > 0 && (
        <div
          style={{
            padding: "8px 10px",
            borderRadius: 10,
            fontSize: 12,
            background: "var(--md-sys-color-secondary-container)",
            color: "var(--md-sys-color-on-secondary-container)",
          }}
        >
          <strong>提示：</strong>
          {data.summary.warnings.join("；")}
        </div>
      )}

      {/* Publish error notes (isolated from main video error) */}
      {(data?.publish_state?.comment_error || data?.publish_state?.chapters_error) && (
        <div
          style={{
            padding: "8px 10px",
            borderRadius: 10,
            fontSize: 12,
            background: "var(--md-sys-color-error-container)",
            color: "var(--md-sys-color-on-error-container)",
            display: "flex",
            flexDirection: "column",
            gap: 4,
          }}
        >
          {data.publish_state.comment_error && (
            <div>
              <strong>空降评论提示：</strong>
              {data.publish_state.comment_error}
            </div>
          )}
          {data.publish_state.chapters_error && (
            <div>
              <strong>分段看点提示：</strong>
              {data.publish_state.chapters_error}
            </div>
          )}
        </div>
      )}

      {/* Editable Content when generated */}
      {data?.exists && data.summary && (
        <>
          {showChaptersTab && (
            <div className="md-btn-group sm" role="group" aria-label="时间轴视图切换" style={{ alignSelf: "flex-start" }}>
              <button
                type="button"
                aria-pressed={activeTab === "items"}
                className={`md-btn-group-item ${activeTab === "items" ? "active" : ""}`}
                onClick={() => setActiveTab("items")}
              >
                空降目录（{itemsDraft.filter((i) => i.selected).length}）
              </button>
              <button
                type="button"
                aria-pressed={activeTab === "chapters"}
                className={`md-btn-group-item ${activeTab === "chapters" ? "active" : ""}`}
                onClick={() => setActiveTab("chapters")}
              >
                进度条分段看点（{chaptersDraft.filter((c) => c.selected).length}）
              </button>
            </div>
          )}

          {activeTab === "items" ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <div
                style={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                  maxHeight: 320,
                  overflowY: "auto",
                  paddingRight: 4,
                }}
              >
                {itemsDraft.map((item, idx) => (
                  <div
                    key={item.id || idx}
                    style={{
                      padding: "8px 10px",
                      borderRadius: 10,
                      background: "var(--md-sys-color-surface-container-lowest)",
                      border: "1px solid var(--md-sys-color-outline-variant)",
                      opacity: item.selected ? 1 : 0.55,
                      display: "flex",
                      flexDirection: "column",
                      gap: 6,
                    }}
                  >
                    <div className="md-row" style={{ gap: 6, flexWrap: "nowrap" }}>
                      <input
                        type="checkbox"
                        className="md-checkbox"
                        checked={item.selected}
                        onChange={(e) => {
                          setDirty(true);
                          const next = [...itemsDraft];
                          next[idx] = { ...item, selected: e.target.checked };
                          setItemsDraft(next);
                        }}
                      />
                      <button
                        type="button"
                        className="md-chip selected tabular-nums"
                        style={{ height: 26, fontSize: 12, padding: "0 8px", flexShrink: 0 }}
                        disabled={!hasVideoPlayer}
                        onClick={() => onSeekToSec(item.start_sec)}
                        title={hasVideoPlayer ? `点击跳转到 ${fmtSec(item.start_sec)} 处播放核对` : "无本地成品播放器"}
                      >
                        ▶ {fmtSec(item.start_sec)}
                      </button>
                      <input
                        className="md-input tabular-nums"
                        style={{ width: 72, padding: "4px 6px", fontSize: 12 }}
                        defaultValue={fmtSec(item.start_sec)}
                        key={`${item.id}-${item.start_sec}`}
                        onBlur={(e) => {
                          const parsed = parseSecInput(e.target.value);
                          if (parsed != null && parsed !== item.start_sec) {
                            setDirty(true);
                            const next = [...itemsDraft];
                            next[idx] = { ...item, start_sec: parsed };
                            setItemsDraft(next);
                          }
                        }}
                        title="手动修改时间（MM:SS 或 HH:MM:SS）"
                      />
                      {hasVideoPlayer && (
                        <button
                          type="button"
                          className="md-btn text sm"
                          style={{ padding: "0 6px", fontSize: 11.5 }}
                          onClick={() => {
                            const cur = getCurrentPlayerSec();
                            if (cur != null) {
                              setDirty(true);
                              const next = [...itemsDraft];
                              next[idx] = { ...item, start_sec: Math.max(0, Math.round(cur)) };
                              setItemsDraft(next);
                            }
                          }}
                          title="采用上方播放器当前时间"
                        >
                          取当前
                        </button>
                      )}
                      <button
                        type="button"
                        className="md-icon-btn"
                        style={{ marginLeft: "auto" }}
                        onClick={() => {
                          setDirty(true);
                          setItemsDraft(itemsDraft.filter((_, i) => i !== idx));
                        }}
                        title="删除此条目"
                      >
                        <Icon name="delete" size={15} />
                      </button>
                    </div>

                    <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
                      <input
                        className="md-input"
                        style={{ flex: 2, minWidth: 140, padding: "5px 8px", fontSize: 12.5 }}
                        value={item.label}
                        onChange={(e) => {
                          setDirty(true);
                          const next = [...itemsDraft];
                          next[idx] = { ...item, label: e.target.value };
                          setItemsDraft(next);
                        }}
                        placeholder="话题 / 问题标题"
                      />
                      <input
                        className="md-input"
                        style={{ flex: 1, minWidth: 110, padding: "5px 8px", fontSize: 12 }}
                        value={item.detail}
                        onChange={(e) => {
                          setDirty(true);
                          const next = [...itemsDraft];
                          next[idx] = { ...item, detail: e.target.value };
                          setItemsDraft(next);
                        }}
                        placeholder="亮点补充（可选）"
                      />
                    </div>
                  </div>
                ))}
              </div>

              <div className="md-row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                <button type="button" className="md-btn text sm" onClick={addManualItem}>
                  <Icon name="add" size={14} /> 添加一条时间点
                </button>
                <span className="md-card-subtitle tabular-nums" style={{ fontSize: 11.5 }}>
                  评论预览：{data.comment_parts.length} 条 · 总计 {data.comment_total_chars} 字
                  {data.comment_parts.length > 1 ? "（超 1000 字已自动拆分楼中楼）" : " / 1000"}
                </span>
              </div>

              {data.comment_parts.length > 0 && (
                <div
                  style={{
                    padding: "8px 10px",
                    borderRadius: 10,
                    background: "var(--md-sys-color-surface-container-lowest)",
                    border: "1px solid var(--md-sys-color-outline-variant)",
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    maxHeight: 150,
                    overflowY: "auto",
                    fontFamily: "var(--md-sys-font-mono)",
                  }}
                >
                  {data.comment_parts.join("\n\n── 楼中楼续评 ──\n\n")}
                </div>
              )}

              <div className="md-row" style={{ flexWrap: "wrap", gap: 6, justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="md-btn tonal sm"
                  onClick={() => handleCopyText(data.comment_parts.join("\n\n"), "B 站空降评论")}
                >
                  一键复制评论
                </button>
                {data.desc_outline && (
                  <button
                    type="button"
                    className="md-btn text sm"
                    onClick={() => onInsertOutlineToDesc(data.desc_outline)}
                    title="将精简版时间轴追加到右侧视频简介末尾"
                  >
                    插入简介
                  </button>
                )}
                {dirty && (
                  <button
                    type="button"
                    className="md-btn outlined sm"
                    disabled={saving}
                    onClick={() => handleSave(false)}
                  >
                    {saving ? "保存中..." : "保存修改"}
                  </button>
                )}
                {bvid && (
                  <button
                    type="button"
                    className="md-btn filled sm"
                    disabled={publishingComment || saving}
                    onClick={handlePublishComment}
                  >
                    {publishingComment
                      ? "发布并核验中..."
                      : data.publish_state.comment_status === "posted"
                        ? "补置顶评论"
                        : data.publish_state.comment_status === "pinned"
                          ? "已置顶（核验）"
                          : data.publish_state.comment_status === "hidden" ||
                              data.publish_state.comment_status === "failed"
                            ? "重新发评并置顶"
                            : "立即发评并置顶"}
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <div
                style={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                  maxHeight: 280,
                  overflowY: "auto",
                  paddingRight: 4,
                }}
              >
                {chaptersDraft.map((ch, idx) => (
                  <div
                    key={ch.id || idx}
                    className="md-row"
                    style={{
                      padding: "7px 10px",
                      borderRadius: 10,
                      background: "var(--md-sys-color-surface-container-lowest)",
                      border: "1px solid var(--md-sys-color-outline-variant)",
                      gap: 6,
                      flexWrap: "wrap",
                      opacity: ch.selected ? 1 : 0.55,
                    }}
                  >
                    <input
                      type="checkbox"
                      className="md-checkbox"
                      checked={ch.selected}
                      onChange={(e) => {
                        setDirty(true);
                        const next = [...chaptersDraft];
                        next[idx] = { ...ch, selected: e.target.checked };
                        setChaptersDraft(next);
                      }}
                    />
                    <button
                      type="button"
                      className="md-chip selected tabular-nums"
                      style={{ height: 26, fontSize: 12, padding: "0 8px" }}
                      disabled={!hasVideoPlayer}
                      onClick={() => onSeekToSec(ch.from_sec)}
                    >
                      ▶ {fmtSec(ch.from_sec)}
                    </button>
                    <input
                      className="md-input tabular-nums"
                      style={{ width: 68, padding: "4px 6px", fontSize: 12 }}
                      defaultValue={fmtSec(ch.from_sec)}
                      key={`${ch.id}-${ch.from_sec}`}
                      onBlur={(e) => {
                        const parsed = parseSecInput(e.target.value);
                        if (parsed != null && parsed !== ch.from_sec) {
                          setDirty(true);
                          const next = [...chaptersDraft];
                          next[idx] = { ...ch, from_sec: parsed };
                          setChaptersDraft(next);
                        }
                      }}
                    />
                    <input
                      className="md-input"
                      style={{ flex: 1, minWidth: 120, padding: "4px 8px", fontSize: 12.5 }}
                      maxLength={20}
                      value={ch.title}
                      onChange={(e) => {
                        setDirty(true);
                        const next = [...chaptersDraft];
                        next[idx] = { ...ch, title: e.target.value };
                        setChaptersDraft(next);
                      }}
                    />
                    <span className="md-card-subtitle tabular-nums" style={{ fontSize: 11 }}>
                      {ch.title.length}/{data.config_effective.chapters_max_title_len}
                    </span>
                    <button
                      type="button"
                      className="md-icon-btn"
                      onClick={() => {
                        setDirty(true);
                        setChaptersDraft(chaptersDraft.filter((_, i) => i !== idx));
                      }}
                      title="删除分段"
                    >
                      <Icon name="delete" size={15} />
                    </button>
                  </div>
                ))}
              </div>

              <div className="md-row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                <div className="md-row" style={{ gap: 6 }}>
                  <button type="button" className="md-btn text sm" onClick={addManualChapter}>
                    <Icon name="add" size={14} /> 添加分段
                  </button>
                  <button
                    type="button"
                    className="md-btn text sm"
                    disabled={saving}
                    onClick={() => handleSave(true)}
                    title="自动 00:00 对齐、去重合并短间隔并校正每段起止时间"
                  >
                    一键规整（00:00 对齐）
                  </button>
                </div>
                <div className="md-row" style={{ gap: 6 }}>
                  <button
                    type="button"
                    className="md-btn tonal sm"
                    onClick={() => handleCopyText(data.chapters_copy_text, "创作中心分段章节格式")}
                  >
                    复制创作中心格式
                  </button>
                  {dirty && (
                    <button
                      type="button"
                      className="md-btn outlined sm"
                      disabled={saving}
                      onClick={() => handleSave(false)}
                    >
                      保存修改
                    </button>
                  )}
                  {bvid && (
                    <button
                      type="button"
                      className="md-btn filled sm"
                      disabled={publishingChapters || saving}
                      onClick={handlePublishChapters}
                    >
                      {publishingChapters ? "提交中..." : "提交分段看点"}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* Per-video auto-publish options (isolated inside timeline_summary.json) */}
          <div
            style={{
              paddingTop: 8,
              borderTop: "1px dashed var(--md-sys-color-outline-variant)",
              display: "flex",
              flexWrap: "wrap",
              gap: 12,
              alignItems: "center",
              fontSize: 12,
            }}
          >
            <label className="md-row" style={{ gap: 6, cursor: "pointer" }}>
              <input
                type="checkbox"
                className="md-checkbox"
                checked={pubOpts.auto_post_comment}
                onChange={(e) => {
                  setDirty(true);
                  setPubOpts((p) => ({ ...p, auto_post_comment: e.target.checked }));
                }}
              />
              <span>投稿公开后自动发评</span>
            </label>
            <label className="md-row" style={{ gap: 6, cursor: "pointer" }}>
              <input
                type="checkbox"
                className="md-checkbox"
                checked={pubOpts.auto_pin_comment}
                disabled={!pubOpts.auto_post_comment}
                onChange={(e) => {
                  setDirty(true);
                  setPubOpts((p) => ({ ...p, auto_pin_comment: e.target.checked }));
                }}
              />
              <span>自动置顶</span>
            </label>
            <label className="md-row" style={{ gap: 6, cursor: "pointer" }}>
              <input
                type="checkbox"
                className="md-checkbox"
                checked={pubOpts.enable_chapters}
                onChange={(e) => {
                  const checked = e.target.checked;
                  setDirty(true);
                  setPubOpts((p) => ({
                    ...p,
                    enable_chapters: checked,
                    auto_submit_chapters: checked ? p.auto_submit_chapters : false,
                  }));
                }}
              />
              <span>启用分段看点</span>
            </label>
            {pubOpts.enable_chapters && (
              <label className="md-row" style={{ gap: 6, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  className="md-checkbox"
                  checked={pubOpts.auto_submit_chapters}
                  onChange={(e) => {
                    setDirty(true);
                    setPubOpts((p) => ({ ...p, auto_submit_chapters: e.target.checked }));
                  }}
                />
                <span>公开后自动提交看点</span>
              </label>
            )}
            {dirty && (
              <button
                type="button"
                className="md-btn tonal sm"
                style={{ marginLeft: "auto" }}
                disabled={saving}
                onClick={() => handleSave(false)}
              >
                {saving ? "保存中..." : "保存本视频选项"}
              </button>
            )}
          </div>
        </>
      )}
    </div>
  );
};
