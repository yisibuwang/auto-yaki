import React, { useState } from "react";
import { api } from "../api/client";
import type { Vtuber } from "../api/types";
import { Icon } from "./Icon";

interface Props {
  vtubers: Vtuber[];
  onImported: () => Promise<void>;
  onGoQueue?: () => void;
  onToast: (msg: string) => void;
}

export const DevImportCard: React.FC<Props> = ({ vtubers, onImported, onGoQueue, onToast }) => {
  const [videoPath, setVideoPath] = useState("");
  const [title, setTitle] = useState("");
  const [vtuberId, setVtuberId] = useState<string>("");
  const [thumbnailPath, setThumbnailPath] = useState("");
  const [sourceUrl, setSourceUrl] = useState("");
  const [picking, setPicking] = useState(false);
  const [importing, setImporting] = useState(false);

  const handlePick = async (kind: "video" | "image") => {
    setPicking(true);
    try {
      const res = await api.devPickLocalFile(kind);
      if (res.path) {
        if (kind === "video") {
          setVideoPath(res.path);
          if (!title.trim()) {
            const base = res.path.split(/[\\/]/).pop() || "";
            setTitle(base.replace(/\.[^.]+$/, ""));
          }
        } else {
          setThumbnailPath(res.path);
        }
      }
    } catch (err) {
      onToast(`打开文件选择器失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPicking(false);
    }
  };

  const handleImport = async () => {
    if (!videoPath.trim()) {
      onToast("请先选择或填写本地视频文件路径");
      return;
    }
    setImporting(true);
    try {
      const rec = await api.devImportLocalVideo({
        video_path: videoPath.trim(),
        title: title.trim(),
        vtuber_id: vtuberId ? Number(vtuberId) : null,
        thumbnail_path: thumbnailPath.trim(),
        source_url: sourceUrl.trim(),
      });
      setVideoPath("");
      setTitle("");
      setThumbnailPath("");
      setSourceUrl("");
      await onImported();
      onToast(`本地视频已入队（${rec.video_id}），即将进入 AI 听译 → 分色 → 硬压 → 审片流程！`);
      if (onGoQueue) onGoQueue();
    } catch (err) {
      onToast(`导入失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setImporting(false);
    }
  };

  return (
    <div
      className="md-card outlined md-card-reveal"
      style={{
        borderWidth: 2,
        borderColor: "var(--md-sys-color-primary)",
        display: "flex",
        flexDirection: "column",
        gap: 14,
      }}
    >
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div className="md-row" style={{ gap: 10 }}>
          <Icon name="code" size={22} />
          <div>
            <h3 className="md-card-title" style={{ margin: 0 }}>
              开发者模式 · 本地视频导入测试工作流
            </h3>
            <p className="md-card-subtitle">
              跳过 YouTube 监控与下载，直接将本地视频安全复制到工作区并送入完整流水线（AI 听译 → 应援色分轨 → Nonoka 同步 → 硬压 → 审片）。
            </p>
          </div>
        </div>
        <span className="md-status-pill primary">Developer Unlocked</span>
      </div>

      <div className="md-grid-2">
        <div className="md-field">
          <span className="md-field-label">本地视频路径 *（支持 mp4 / mkv / webm / mov / flv）</span>
          <div className="md-row" style={{ gap: 8 }}>
            <input
              className="md-input"
              style={{ flex: 1 }}
              value={videoPath}
              onChange={(e) => setVideoPath(e.target.value)}
              placeholder="点击右侧选择文件，或直接粘贴本地视频路径"
            />
            <button
              type="button"
              className="md-btn tonal sm"
              disabled={picking}
              onClick={() => handlePick("video")}
            >
              {picking ? "选择中..." : "浏览视频..."}
            </button>
          </div>
        </div>

        <label className="md-field">
          <span className="md-field-label">绑定 VTB 档案（可选，应用其应援色 / 术语库 / 发布模板）</span>
          <select
            className="md-select"
            value={vtuberId}
            onChange={(e) => setVtuberId(e.target.value)}
          >
            <option value="">不绑定特定 VTB（使用默认配色与模板）</option>
            {vtubers.map((v) => (
              <option key={v.id} value={v.id}>
                {v.name} ({v.primary_color})
              </option>
            ))}
          </select>
        </label>

        <label className="md-field">
          <span className="md-field-label">视频原标题（留空自动取文件名）</span>
          <input
            className="md-input"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="例如：【歌枠】本地测试片段"
          />
        </label>

        <div className="md-field">
          <span className="md-field-label">自定义封面图（留空自动用 FFmpeg 截取视频帧）</span>
          <div className="md-row" style={{ gap: 8 }}>
            <input
              className="md-input"
              style={{ flex: 1 }}
              value={thumbnailPath}
              onChange={(e) => setThumbnailPath(e.target.value)}
              placeholder="留空自动截取首秒画面"
            />
            <button
              type="button"
              className="md-btn tonal sm"
              disabled={picking}
              onClick={() => handlePick("image")}
            >
              选图...
            </button>
          </div>
        </div>
      </div>

      <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
        <input
          className="md-input"
          style={{ flex: 1, minWidth: 260 }}
          value={sourceUrl}
          onChange={(e) => setSourceUrl(e.target.value)}
          placeholder="可选：模拟原视频链接（留空自动标记 local://，测试 B 站转载投稿时可填真实 URL）"
        />
        <button
          type="button"
          className="md-btn filled"
          disabled={importing || !videoPath.trim()}
          onClick={handleImport}
        >
          <Icon name="play" size={18} />
          {importing ? "复制并入队中..." : "导入并进入完整工作流"}
        </button>
      </div>
    </div>
  );
};
