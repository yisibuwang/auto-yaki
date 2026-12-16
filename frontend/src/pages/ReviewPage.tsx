import React, { useEffect, useState } from "react";
import { api } from "../api/client";
import type { PublishMode, ReviewBundle, VideoRecord } from "../api/types";
import { Icon } from "../components/Icon";

interface Props {
  videos: VideoRecord[];
  selectedVideoId: number | null;
  onSelectVideo: (id: number) => void;
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
}

export const ReviewPage: React.FC<Props> = ({
  videos,
  selectedVideoId,
  onSelectVideo,
  onRefresh,
  onToast,
}) => {
  const candidates = videos.filter((v) =>
    ["PENDING_REVIEW", "UPLOADED", "POST_PROCESSING"].includes(v.status)
  );
  const activeId = selectedVideoId ?? candidates[0]?.id ?? null;

  const [bundle, setBundle] = useState<ReviewBundle | null>(null);
  const [titleZh, setTitleZh] = useState("");
  const [descZh, setDescZh] = useState("");
  const [keepForever, setKeepForever] = useState(false);
  const [publishMode, setPublishMode] = useState<PublishMode>("private");
  const [delayHours, setDelayHours] = useState(8);
  const [busy, setBusy] = useState(false);
  const [dryRunCmd, setDryRunCmd] = useState<string>("");

  useEffect(() => {
    if (activeId == null) {
      setBundle(null);
      return;
    }
    let cancelled = false;
    api
      .getReviewBundle(activeId)
      .then((data) => {
        if (cancelled) return;
        setBundle(data);
        setTitleZh(data.video.title_zh || `【AI熟肉】${data.video.title_orig}`);
        setDescZh(data.video.desc_zh || "");
        setKeepForever(data.video.keep_forever);
        setDryRunCmd("");
      })
      .catch((err) => onToast(`加载审片详情失败：${err instanceof Error ? err.message : String(err)}`));
    return () => {
      cancelled = true;
    };
  }, [activeId]);

  const handleSaveMeta = async () => {
    if (!bundle) return;
    setBusy(true);
    try {
      await api.patchVideo(bundle.video.id, {
        title_zh: titleZh,
        desc_zh: descZh,
        keep_forever: keepForever,
      });
      onToast("已保存标题、简介与保留设置");
      await onRefresh();
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleUpload = async (dryRun: boolean) => {
    if (!bundle) return;
    setBusy(true);
    try {
      await api.patchVideo(bundle.video.id, {
        title_zh: titleZh,
        desc_zh: descZh,
        keep_forever: keepForever,
      });
      const res = await api.uploadVideo(bundle.video.id, {
        publish_mode: publishMode,
        delay_hours: delayHours,
        dry_run: dryRun,
      });
      if (dryRun) {
        setDryRunCmd(res.command.join(" "));
        onToast("已生成 biliup 投稿命令预览（Dry Run）");
      } else {
        onToast(`投稿成功${res.bvid ? `：${res.bvid}` : ""}`);
        await onRefresh();
      }
    } catch (err) {
      onToast(`投稿失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleRecolor = async () => {
    if (!bundle) return;
    setBusy(true);
    try {
      await api.recolorVideo(bundle.video.id);
      onToast("已送回重配色压制（将读取 Nonoka 最新字幕文档）");
      await onRefresh();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>审片与投稿缓冲工作台</h2>
          <p className="md-card-subtitle">
            核对封面角标、双语字幕与 B 站转载来源，确认无误后通过 biliup 缓冲投稿。
          </p>
        </div>
        {candidates.length > 0 && (
          <select
            className="md-select"
            style={{ width: 340 }}
            value={activeId ?? ""}
            onChange={(e) => onSelectVideo(Number(e.target.value))}
          >
            {candidates.map((v) => (
              <option key={v.id} value={v.id}>
                [{v.status}] {v.title_zh || v.title_orig || v.video_id}
              </option>
            ))}
          </select>
        )}
      </div>

      {!bundle ? (
        <div className="md-card outlined" style={{ textAlign: "center", padding: 48 }}>
          <h3 className="md-card-title">当前没有待审片视频</h3>
          <p className="md-card-subtitle">
            当串行流水线完成 AI 听译、分色硬压与文案生成后，视频会自动进入此工作台等待确认。
          </p>
        </div>
      ) : (
        <div className="md-grid-2">
          {/* Left: Visual Media & Sample Subtitles */}
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div className="md-card outlined">
              <h3 className="md-card-title" style={{ marginBottom: 10 }}>
                封面角标与成品预览
              </h3>
              {bundle.files["cover_marked.jpg"] || bundle.files["source.jpg"] ? (
                <img
                  src={`/api/videos/${bundle.video.id}/media/${
                    bundle.files["cover_marked.jpg"] ? "cover_marked.jpg" : "source.jpg"
                  }`}
                  alt="cover preview"
                  style={{ width: "100%", borderRadius: 12, display: "block", marginBottom: 12 }}
                />
              ) : (
                <p className="md-card-subtitle">未生成封面图</p>
              )}

              {bundle.files["output.mp4"] && (
                <video
                  controls
                  src={`/api/videos/${bundle.video.id}/media/output.mp4`}
                  style={{ width: "100%", borderRadius: 12, background: "#000" }}
                />
              )}
            </div>

            <div className="md-card">
              <div className="md-row-between" style={{ marginBottom: 10 }}>
                <h3 className="md-card-title">抽样双语字幕核验</h3>
                <div className="md-row" style={{ gap: 6 }}>
                  {bundle.files["final.ass"] && (
                    <a
                      href={`/api/videos/${bundle.video.id}/media/final.ass`}
                      download
                      className="md-btn text sm"
                      style={{ textDecoration: "none" }}
                    >
                      下载 ASS
                    </a>
                  )}
                  {bundle.files["final.srt"] && (
                    <a
                      href={`/api/videos/${bundle.video.id}/media/final.srt`}
                      download
                      className="md-btn text sm"
                      style={{ textDecoration: "none" }}
                    >
                      下载 SRT
                    </a>
                  )}
                </div>
              </div>
              {bundle.samples.length === 0 ? (
                <p className="md-card-subtitle">暂无抽样字幕记录。</p>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  {bundle.samples.map((s, idx) => (
                    <div
                      key={idx}
                      style={{
                        padding: "10px 12px",
                        borderRadius: 10,
                        background: "var(--md-sys-color-surface-container-lowest)",
                        border: "1px solid var(--md-sys-color-outline-variant)",
                      }}
                    >
                      <div className="md-card-subtitle tabular-nums">{s.time}</div>
                      <div style={{ fontWeight: 600, marginTop: 2 }}>{s.zh || "(无中文)"}</div>
                      <div className="md-card-subtitle">{s.ja}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Right: Metadata & Upload Controls */}
          <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div className="md-row-between">
              <h3 className="md-card-title">B 站投稿表单（强制转载合规）</h3>
              <span className="md-status-pill primary">copyright = 2 转载</span>
            </div>

            <label className="md-field">
              <span className="md-field-label">投稿标题（{titleZh.length}/80）</span>
              <input
                className="md-input"
                maxLength={80}
                value={titleZh}
                onChange={(e) => setTitleZh(e.target.value)}
              />
            </label>

            <label className="md-field">
              <span className="md-field-label">转载来源（强制原视频链接）</span>
              <input className="md-input" readOnly value={bundle.video.source_url} />
            </label>

            <label className="md-field">
              <span className="md-field-label">视频简介（含原链接与 AI 声明）</span>
              <textarea
                className="md-textarea"
                rows={7}
                value={descZh}
                onChange={(e) => setDescZh(e.target.value)}
              />
            </label>

            <div className="md-field">
              <span className="md-field-label">审核缓冲发布模式</span>
              <div className="md-segmented">
                <button
                  type="button"
                  className={`md-segmented-item ${publishMode === "private" ? "active" : ""}`}
                  onClick={() => setPublishMode("private")}
                >
                  {publishMode === "private" && <Icon name="check" size={16} />}
                  仅自己可见
                </button>
                <button
                  type="button"
                  className={`md-segmented-item ${publishMode === "scheduled" ? "active" : ""}`}
                  onClick={() => setPublishMode("scheduled")}
                >
                  {publishMode === "scheduled" && <Icon name="check" size={16} />}
                  定时延迟发布
                </button>
              </div>
            </div>

            {publishMode === "scheduled" && (
              <label className="md-field">
                <span className="md-field-label">延迟公开小时数（建议 6–12 小时缓冲）</span>
                <input
                  type="number"
                  min={4}
                  max={48}
                  className="md-input tabular-nums"
                  value={delayHours}
                  onChange={(e) => setDelayHours(Number(e.target.value))}
                />
              </label>
            )}

            <div className="md-row-between">
              <div>
                <div style={{ fontWeight: 600 }}>锁定永久保留原片与成品</div>
                <div className="md-card-subtitle">开启后磁盘自动回收不会清理此视频</div>
              </div>
              <button
                type="button"
                className={`md-switch ${keepForever ? "checked" : ""}`}
                onClick={() => setKeepForever(!keepForever)}
              />
            </div>

            {dryRunCmd && (
              <div className="md-log-box" style={{ maxHeight: 120 }}>
                <span style={{ opacity: 0.65 }}>Dry-Run biliup 命令：</span>
                <code>{dryRunCmd}</code>
              </div>
            )}

            <div className="md-row" style={{ flexWrap: "wrap", justifyContent: "flex-end", marginTop: "auto" }}>
              <button className="md-btn text" disabled={busy} onClick={handleRecolor}>
                在 Nonoka 精修后重压
              </button>
              <button className="md-btn outlined" disabled={busy} onClick={handleSaveMeta}>
                保存修改
              </button>
              <button className="md-btn tonal" disabled={busy} onClick={() => handleUpload(true)}>
                预览命令
              </button>
              <button className="md-btn filled" disabled={busy} onClick={() => handleUpload(false)}>
                <Icon name="upload" size={18} />
                确认投稿
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
