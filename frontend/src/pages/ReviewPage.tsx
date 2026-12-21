import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type {
  BilibiliPartition,
  NonokaSyncStatus,
  PublishMode,
  PublishTemplate,
  ReviewBundle,
  SystemStatus,
  VideoRecord,
} from "../api/types";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";

interface Props {
  videos: VideoRecord[];
  system: SystemStatus | null;
  selectedVideoId: number | null;
  onSelectVideo: (id: number) => void;
  onGoBilibili: () => void;
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
}

export const ReviewPage: React.FC<Props> = ({
  videos,
  system,
  selectedVideoId,
  onSelectVideo,
  onGoBilibili,
  onRefresh,
  onToast,
}) => {
  const PROCESSING_STATUSES = new Set([
    "WAITING_COOLDOWN",
    "QUEUED_DOWNLOAD",
    "DOWNLOADING",
    "QUEUED_AI",
    "PROCESSING_AI",
    "COLORING_ASS",
    "RENDERING",
    "POST_PROCESSING",
  ]);
  const candidates = videos.filter((v) =>
    ["PENDING_REVIEW", "UPLOADING", "UPLOADED", "CLEANED", "POST_PROCESSING"].includes(v.status)
  );
  const selectedExists = selectedVideoId != null && videos.some((v) => v.id === selectedVideoId);
  const activeId = selectedExists ? selectedVideoId : (candidates[0]?.id ?? null);
  const liveVideo = activeId != null ? videos.find((v) => v.id === activeId) : undefined;

  const dialog = useDialog();
  const [bundle, setBundle] = useState<ReviewBundle | null>(null);
  const [nonokaSync, setNonokaSync] = useState<NonokaSyncStatus | null>(null);
  const [checkingSync, setCheckingSync] = useState(false);
  const [templates, setTemplates] = useState<PublishTemplate[]>([]);
  const [partitions, setPartitions] = useState<BilibiliPartition[]>([]);
  const [titleZh, setTitleZh] = useState("");
  const [descZh, setDescZh] = useState("");
  const [biliTid, setBiliTid] = useState(21);
  const [biliTagsText, setBiliTagsText] = useState("VTuber, AI熟肉");
  const [keepForever, setKeepForever] = useState(false);
  const [publishMode, setPublishMode] = useState<PublishMode>("private");
  const [delayHoursInput, setDelayHoursInput] = useState("8");
  const [busy, setBusy] = useState(false);
  const [dryRunCmd, setDryRunCmd] = useState<string>("");
  const activeIdRef = useRef<number | null>(activeId);
  const templatesRef = useRef<PublishTemplate[]>(templates);
  const lastLoadedUpdatedAtRef = useRef<string>("");
  const lastStatusRef = useRef<string>("");
  activeIdRef.current = activeId;
  templatesRef.current = templates;

  useEffect(() => {
    Promise.all([api.listPublishTemplates(), api.getBilibiliPartitions()])
      .then(([tpls, parts]) => {
        setTemplates(tpls);
        setPartitions(parts);
      })
      .catch(() => {});
  }, []);

  const refreshNonokaSync = useCallback(async (videoId: number) => {
    setCheckingSync(true);
    try {
      const sync = await api.getNonokaSyncStatus(videoId);
      if (activeIdRef.current === videoId) {
        setNonokaSync(sync);
      }
      return sync;
    } catch {
      return null;
    } finally {
      if (activeIdRef.current === videoId) {
        setCheckingSync(false);
      }
    }
  }, []);

  useEffect(() => {
    if (activeId == null) {
      setBundle(null);
      setNonokaSync(null);
      lastLoadedUpdatedAtRef.current = "";
      lastStatusRef.current = "";
      return;
    }
    let cancelled = false;
    setNonokaSync(null);
    api
      .getReviewBundle(activeId)
      .then((data) => {
        if (cancelled) return;
        setBundle(data);
        setNonokaSync(data.nonoka_sync ?? null);
        lastLoadedUpdatedAtRef.current = data.video.updated_at || "";
        lastStatusRef.current = data.video.status || "";
        setTitleZh(data.video.title_zh || `【AI熟肉】${data.video.title_orig}`);
        setDescZh(data.video.desc_zh || "");
        const tpls = templatesRef.current;
        const boundTpl =
          tpls.find((t) => t.id === data.vtuber?.publish_template_id) ||
          tpls.find((t) => t.is_default);
        setBiliTid(data.vtuber?.bili_tid ?? boundTpl?.bili_tid ?? 21);
        setBiliTagsText(
          (data.vtuber?.bili_tags?.length ? data.vtuber.bili_tags : boundTpl?.bili_tags || ["VTuber", "AI熟肉"]).join(", ")
        );
        if (boundTpl) {
          setPublishMode(boundTpl.publish_mode);
          setDelayHoursInput(String(boundTpl.delay_hours));
        }
        setKeepForever(data.video.keep_forever);
        setDryRunCmd("");
      })
      .catch((err) => {
        if (!cancelled) {
          onToast(`加载审片详情失败：${err instanceof Error ? err.message : String(err)}`);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [activeId]);

  // Reload media/samples/sync automatically when a re-render/repair finishes for the active video
  useEffect(() => {
    if (activeId == null || !liveVideo) return;
    const prevStatus = lastStatusRef.current;
    const nextStatus = liveVideo.status;
    const prevUpdated = lastLoadedUpdatedAtRef.current;
    const nextUpdated = liveVideo.updated_at || "";
    lastStatusRef.current = nextStatus;
    const finishedReprocess =
      prevStatus &&
      PROCESSING_STATUSES.has(prevStatus) &&
      ["PENDING_REVIEW", "UPLOADED"].includes(nextStatus);
    if (!finishedReprocess && nextUpdated === prevUpdated) return;
    if (!finishedReprocess) return;
    let cancelled = false;
    api
      .getReviewBundle(activeId)
      .then((data) => {
        if (cancelled) return;
        setBundle(data);
        setNonokaSync(data.nonoka_sync ?? null);
        lastLoadedUpdatedAtRef.current = data.video.updated_at || "";
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [activeId, liveVideo?.status, liveVideo?.updated_at]);

  // Re-check Nonoka edits whenever user returns focus to Auto-Yaki
  useEffect(() => {
    if (activeId == null) return;
    const onFocus = () => {
      refreshNonokaSync(activeId);
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [activeId, refreshNonokaSync]);

  const applyTemplate = (tplId: number) => {
    const tpl = templates.find((t) => t.id === tplId);
    if (!tpl || !bundle) return;
    const baseTitle = titleZh.replace(/^【[^】]+】/, "").trim() || bundle.video.title_orig;
    const vtbName = bundle.vtuber?.name || "";
    const dateStr = (bundle.video.published_at || "").slice(0, 10);
    const tplTitleStr = tpl.title_template || "{prefix}{vtuber_name}｜{title_zh}";
    let nextTitle = tplTitleStr
      .replaceAll("{prefix}", tpl.title_prefix || "")
      .replaceAll("{vtuber_name}", vtbName)
      .replaceAll("{author}", vtbName)
      .replaceAll("{title_zh}", baseTitle)
      .replaceAll("{orig_title}", bundle.video.title_orig || "")
      .replaceAll("{date}", dateStr)
      .replaceAll("｜｜", "｜")
      .replace(/^[｜|\s]+|[｜|\s]+$/g, "");
    if (!nextTitle) {
      nextTitle = tpl.title_prefix ? `${tpl.title_prefix}${baseTitle}` : baseTitle;
    }
    const existingSummary = descZh.split("────────")[0]?.trim() || "";
    const renderedDesc = tpl.desc_template
      .replaceAll("{summary}", existingSummary)
      .replaceAll("{orig_title}", bundle.video.title_orig || "")
      .replaceAll("{author}", vtbName)
      .replaceAll("{vtuber_name}", vtbName)
      .replaceAll("{published_at}", bundle.video.published_at || "")
      .replaceAll("{source_url}", bundle.video.source_url || "")
      .trim();
    setTitleZh(nextTitle.slice(0, 80));
    setDescZh(renderedDesc);
    setBiliTid(tpl.bili_tid);
    setBiliTagsText(tpl.bili_tags.join(", "));
    setPublishMode(tpl.publish_mode);
    setDelayHoursInput(String(tpl.delay_hours));
    onToast(`已套用发布模板：${tpl.name}`);
  };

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

  const handleOpenFolder = async () => {
    if (!bundle) return;
    try {
      await api.openVideoFolder(bundle.video.id);
    } catch (err) {
      onToast(`打开目录失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleOpenInNonoka = async () => {
    if (!bundle) return;
    setBusy(true);
    try {
      const latestStatus = await api.getSystemStatus().catch(() => system);
      let restartIfRunning = false;
      if (latestStatus?.nonoka_desktop_running) {
        const choice = await dialog.choose({
          title: "检测到 Nonoka Sub X 正在运行",
          message: "Nonoka 启动后只在内存中读取一次首页列表；如果直接唤起窗口，可能暂时看不到新添加的视频。",
          details: ["推荐「重启并刷新打开」：安全重启后首页会自动出现该视频并保留你的其他记录。"],
          tone: "warning",
          icon: "refresh",
          actions: [
            { id: "cancel", label: "取消", variant: "text" },
            { id: "folder", label: "打开原片文件夹", variant: "outlined" },
            { id: "focus", label: "仅唤起窗口", variant: "tonal" },
            { id: "restart", label: "重启并刷新打开", variant: "filled" },
          ],
        });
        if (!choice || choice === "cancel") return;
        if (choice === "folder") {
          await api.openVideoFolder(bundle.video.id);
          return;
        }
        restartIfRunning = choice === "restart";
      }
      const res = await api.openVideoInNonoka(bundle.video.id, restartIfRunning);
      onToast(res.message);
      await onRefresh();
    } catch (err) {
      onToast(`跳转 Nonoka 失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleRecolor = async (mode: "auto" | "sync_nonoka" | "force_recolor" = "auto") => {
    if (!bundle) return;
    setBusy(true);
    try {
      await api.recolorVideo(bundle.video.id, mode);
      onToast(
        mode === "sync_nonoka"
          ? "已送回同步 Nonoka 字幕/剪辑并重新压制（保留你的精修内容）"
          : mode === "force_recolor"
            ? "已送回重新执行声纹分轨上色并压制"
            : "已送回重配色压制（自动检测并保留 Nonoka 精修字幕与剪辑）"
      );
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleUpload = async (dryRun: boolean, forceReupload = false, overrideMode?: PublishMode) => {
    if (!bundle) return;
    const effectiveMode = overrideMode ?? publishMode;
    let safeDelay = 8;
    if (effectiveMode === "scheduled") {
      const rawDelay = delayHoursInput.trim();
      const parsed = rawDelay === "" ? NaN : Number(rawDelay);
      if (!Number.isInteger(parsed) || parsed < 4 || parsed > 48) {
        onToast("定时延迟发布小时数请填写 4～48 之间的整数（如需立刻公开请选择「立刻公开发布」）");
        return;
      }
      safeDelay = parsed;
    } else {
      const parsed = Number(delayHoursInput.trim());
      safeDelay = Number.isFinite(parsed) ? Math.max(4, Math.min(48, Math.round(parsed))) : 8;
    }
    if (!dryRun && usingNonoka) {
      const latestSync = await refreshNonokaSync(bundle.video.id);
      if (latestSync?.has_changes) {
        const choice = await dialog.choose({
          title: "检测到 Nonoka 有未同步改动",
          message: `${latestSync.message || "字幕或视频剪辑已发生变化"}。\n是否先同步这些改动并重新压制成品后再投稿？`,
          tone: "warning",
          icon: "warning",
          actions: [
            { id: "cancel", label: "取消", variant: "text" },
            { id: "upload_anyway", label: "忽略改动直接上传", variant: "outlined" },
            { id: "sync_rerender", label: "同步改动并重压", variant: "filled" },
          ],
        });
        if (!choice || choice === "cancel") return;
        if (choice === "sync_rerender") {
          await handleRecolor("sync_nonoka");
          return;
        }
      }
    }
    if (!dryRun && forceReupload) {
      const ok = await dialog.confirm({
        title: "确认重复投稿",
        message: "该视频已投稿成功，确定要再次重复投稿至 B 站吗？",
        confirmLabel: "再次投稿",
        tone: "warning",
        icon: "warning",
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      await api.patchVideo(bundle.video.id, {
        title_zh: titleZh,
        desc_zh: descZh,
        keep_forever: keepForever,
      });
      const tags = biliTagsText
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await api.uploadVideo(bundle.video.id, {
        publish_mode: effectiveMode,
        delay_hours: safeDelay,
        tid: biliTid,
        tags,
        dry_run: dryRun,
        force_reupload: forceReupload,
      });
      if (dryRun) {
        setDryRunCmd(res.command.join(" "));
        onToast("已生成 biliup 投稿命令预览（Dry Run）");
      } else if (res.async_started) {
        onToast("已开始后台上传至 B 站，可在当前页或仪表盘实时查看上传进度");
        await onRefresh();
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

  const handleCancelUpload = async () => {
    if (!bundle) return;
    const ok = await dialog.confirm({
      title: "中止 B 站上传",
      message: "确定中止当前正在进行的 B 站上传吗？",
      confirmLabel: "中止上传",
      cancelLabel: "继续上传",
      tone: "warning",
      icon: "warning",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.cancelVideo(bundle.video.id);
      onToast("已发送取消上传指令");
      await onRefresh();
    } catch (err) {
      onToast(`取消上传失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleRepairMissingAi = async () => {
    if (!bundle) return;
    const ok = await dialog.confirm({
      title: "质检并补跑缺失字幕",
      message: "确定对该视频执行分片质检并补跑缺失字幕吗？",
      details: [
        "已完整转写的分片将直接跳过（不重复消耗额度）",
        "仅对检测到字幕大段缺失的分片自动跳过卡死毒点并切短补跑，随后自动重配色压制",
      ],
      confirmLabel: "开始补跑",
      icon: "refresh",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.retryVideo(bundle.video.id, "QUEUED_AI", false);
      onToast("已送回 AI 分片质检补跑（自动复用健康分片缓存）");
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const usingNonoka = (system?.engine_backend || "nonoka") === "nonoka";
  const effectiveStatus = liveVideo?.status ?? bundle?.video.status;
  const effectiveBvid = liveVideo?.bvid || bundle?.video.bvid || "";
  const effectiveError = liveVideo?.error_msg ?? bundle?.video.error_msg ?? "";
  const isUploading = effectiveStatus === "UPLOADING";
  const isUploaded = effectiveStatus === "UPLOADED";
  const isProcessing = PROCESSING_STATUSES.has(effectiveStatus || "");
  const selectOptions =
    liveVideo && !candidates.some((v) => v.id === liveVideo.id)
      ? [liveVideo, ...candidates]
      : candidates;
  const activeUpload =
    bundle && system?.worker.active_upload?.video_id === bundle.video.id ? system.worker.active_upload : null;
  const uploadPct = activeUpload?.progress_pct ?? 1.0;
  const uploadLine = activeUpload?.line || "正在后台上传至 B 站...";

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>审片与投稿缓冲工作台</h2>
          <p className="md-card-subtitle">
            核对封面与成品硬字幕，支持一键跳转 Nonoka Sub X 精修、套用 B 站发布模板及缓冲投稿。
          </p>
        </div>
        {selectOptions.length > 0 && (
          <select
            className="md-select"
            style={{ width: 340 }}
            value={activeId ?? ""}
            onChange={(e) => onSelectVideo(Number(e.target.value))}
          >
            {selectOptions.map((v) => (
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
            当任务队列完成 AI 听译、分色硬压与文案生成后，视频会自动进入此工作台等待确认。
          </p>
        </div>
      ) : (
        <div className="md-grid-2">
          {/* Left: Visual Media & Sample Subtitles */}
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div className="md-card outlined">
              <div className="md-row-between" style={{ marginBottom: 10, gap: 8, flexWrap: "wrap" }}>
                <h3 className="md-card-title" style={{ margin: 0 }}>
                  封面与成品预览
                </h3>
                <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="md-btn text sm"
                    disabled={busy}
                    onClick={handleOpenFolder}
                  >
                    <Icon name="folder" size={15} />
                    打开目录
                  </button>
                  {usingNonoka && (
                    <button
                      type="button"
                      className="md-btn tonal sm"
                      disabled={busy}
                      onClick={handleOpenInNonoka}
                    >
                      <Icon name="open" size={15} />
                      在 Nonoka Sub X 中打开编辑
                    </button>
                  )}
                </div>
              </div>

              {usingNonoka && nonokaSync?.has_changes && (
                <div
                  className="md-banner warning"
                  style={{
                    marginBottom: 12,
                    padding: "10px 12px",
                    borderRadius: 12,
                    flexDirection: "column",
                    alignItems: "stretch",
                    gap: 8,
                  }}
                >
                  <div className="md-row" style={{ gap: 8, alignItems: "flex-start" }}>
                    <Icon name="warning" size={18} />
                    <div style={{ fontSize: 12.5, lineHeight: 1.5 }}>
                      <strong>检测到 Nonoka 有未同步改动：</strong>
                      {nonokaSync.message || "字幕或视频长度已变化"}
                    </div>
                  </div>
                  <div className="md-row" style={{ justifyContent: "flex-end", gap: 6, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="md-btn text sm"
                      disabled={busy || checkingSync}
                      onClick={() => refreshNonokaSync(bundle.video.id)}
                    >
                      <Icon name="refresh" size={14} className={checkingSync ? "md-spin" : undefined} />
                      刷新检测
                    </button>
                    <button
                      type="button"
                      className="md-btn filled sm"
                      disabled={busy || isUploading}
                      onClick={() => handleRecolor("sync_nonoka")}
                    >
                      同步 Nonoka 改动并重压
                    </button>
                  </div>
                </div>
              )}
              {bundle.files["cover_marked.jpg"] || bundle.files["source.jpg"] ? (
                <img
                  src={`/api/videos/${bundle.video.id}/media/${
                    bundle.files["cover_marked.jpg"] ? "cover_marked.jpg" : "source.jpg"
                  }?t=${encodeURIComponent(bundle.video.updated_at || "")}`}
                  alt="cover preview"
                  style={{ width: "100%", borderRadius: 12, display: "block", marginBottom: 12 }}
                />
              ) : (
                <p className="md-card-subtitle">未生成封面图</p>
              )}

              {bundle.files["output.mp4"] && (
                <video
                  key={bundle.video.updated_at}
                  controls
                  src={`/api/videos/${bundle.video.id}/media/output.mp4?t=${encodeURIComponent(bundle.video.updated_at || "")}`}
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

          {/* Right: Metadata, Publish Template & Upload Controls */}
          <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div className="md-row-between" style={{ flexWrap: "wrap" }}>
              <h3 className="md-card-title" style={{ margin: 0 }}>
                B 站投稿表单（强制转载合规）
              </h3>
              <div className="md-row" style={{ gap: 6 }}>
                <button type="button" className="md-btn text sm" onClick={onGoBilibili}>
                  管理模板 / B 站账号
                </button>
                <span
                  className="md-status-pill primary"
                  title="B 站 API 参数 copyright=2（强制转载并附带原视频链接）"
                >
                  稿件类型：转载
                </span>
              </div>
            </div>

            {isUploading && (
              <div
                className="md-card"
                style={{
                  padding: 14,
                  borderRadius: 14,
                  background: "var(--md-sys-color-primary-container)",
                  color: "var(--md-sys-color-on-primary-container)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                }}
              >
                <div className="md-row-between">
                  <div className="md-row" style={{ gap: 8 }}>
                    <Icon name="refresh" size={16} className="md-spin" />
                    <strong>正在后台投稿至 B 站...</strong>
                  </div>
                  <div className="md-row" style={{ gap: 8 }}>
                    <span className="tabular-nums" style={{ fontWeight: 700 }}>
                      {uploadPct.toFixed(1)}%
                    </span>
                    <button
                      type="button"
                      className="md-btn outlined sm"
                      disabled={busy}
                      onClick={handleCancelUpload}
                    >
                      取消上传
                    </button>
                  </div>
                </div>
                <div className="md-progress-track">
                  <div
                    className="md-progress-bar"
                    style={{ width: `${Math.min(100, Math.max(4, uploadPct))}%` }}
                  />
                </div>
                <div style={{ fontSize: 12, opacity: 0.9 }}>{uploadLine}</div>
              </div>
            )}

            {isUploaded && (
              <div
                className="md-card md-row-between"
                style={{
                  padding: "12px 14px",
                  borderRadius: 14,
                  background: "color-mix(in srgb, #10b981 16%, transparent)",
                  border: "1px solid color-mix(in srgb, #10b981 45%, transparent)",
                  flexWrap: "wrap",
                  gap: 8,
                }}
              >
                <div className="md-row" style={{ gap: 8 }}>
                  <Icon name="check" size={18} />
                  <div>
                    <div style={{ fontWeight: 700 }}>
                      已投稿成功{effectiveBvid ? ` · ${effectiveBvid}` : ""}
                    </div>
                    <div className="md-card-subtitle">稿件已送达 B 站创作中心（按所选缓冲模式发布）</div>
                  </div>
                </div>
                {effectiveBvid && (
                  <a
                    href={`https://www.bilibili.com/video/${effectiveBvid}`}
                    target="_blank"
                    rel="noreferrer"
                    className="md-btn tonal sm"
                    style={{ textDecoration: "none" }}
                  >
                    打开 B 站稿件 <Icon name="open" size={14} />
                  </a>
                )}
              </div>
            )}

            {!isUploading && !isUploaded && effectiveError && (
              <div
                className="md-card"
                style={{
                  padding: "10px 14px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-error-container)",
                  color: "var(--md-sys-color-on-error-container)",
                  fontSize: 12,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                <strong>上次投稿提示：</strong> {effectiveError}
              </div>
            )}

            {templates.length > 0 && (
              <label className="md-field">
                <span className="md-field-label">一键套用发布模板</span>
                <select
                  className="md-select"
                  value=""
                  onChange={(e) => {
                    if (e.target.value) applyTemplate(Number(e.target.value));
                  }}
                >
                  <option value="">选择预设模板快速填充标题/简介/分区/标签...</option>
                  {templates.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name} {t.is_default ? "(默认)" : ""}
                    </option>
                  ))}
                </select>
              </label>
            )}

            <label className="md-field">
              <span className="md-field-label">投稿标题（{titleZh.length}/80）</span>
              <input
                className="md-input"
                maxLength={80}
                value={titleZh}
                onChange={(e) => setTitleZh(e.target.value)}
              />
            </label>

            <div className="md-row" style={{ flexWrap: "wrap" }}>
              <label className="md-field" style={{ width: 175 }}>
                <span className="md-field-label">投稿分区</span>
                <select
                  className="md-select"
                  value={biliTid}
                  onChange={(e) => setBiliTid(Number(e.target.value))}
                >
                  {partitions.map((p) => (
                    <option key={p.tid} value={p.tid}>
                      {p.name} ({p.tid})
                    </option>
                  ))}
                </select>
              </label>
              <label className="md-field" style={{ flex: 1, minWidth: 180 }}>
                <span className="md-field-label">投稿标签（逗号分隔）</span>
                <input
                  className="md-input"
                  value={biliTagsText}
                  onChange={(e) => setBiliTagsText(e.target.value)}
                />
              </label>
            </div>

            <label className="md-field">
              <span className="md-field-label">转载来源（强制原视频链接）</span>
              <input className="md-input" readOnly value={bundle.video.source_url} />
            </label>

            <label className="md-field">
              <span className="md-field-label">视频简介（含原链接与 AI 声明）</span>
              <textarea
                className="md-textarea"
                rows={6}
                value={descZh}
                onChange={(e) => setDescZh(e.target.value)}
              />
            </label>

            <div className="md-field">
              <span className="md-field-label">发布模式</span>
              <div className="md-segmented" style={{ alignSelf: "flex-start", flexWrap: "wrap" }}>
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
                <button
                  type="button"
                  className={`md-segmented-item ${publishMode === "public" ? "active" : ""}`}
                  onClick={() => setPublishMode("public")}
                >
                  {publishMode === "public" && <Icon name="check" size={16} />}
                  立刻公开发布
                </button>
              </div>
            </div>

            {publishMode === "scheduled" && (
              <label className="md-field">
                <span className="md-field-label">延迟公开小时数（4–48 整数，建议 6–12 小时缓冲）</span>
                <input
                  type="number"
                  min={4}
                  max={48}
                  step={1}
                  className="md-input tabular-nums"
                  value={delayHoursInput}
                  onChange={(e) => setDelayHoursInput(e.target.value)}
                  onBlur={() => {
                    const n = Number(delayHoursInput.trim());
                    const clamped = Number.isFinite(n) ? Math.max(4, Math.min(48, Math.round(n))) : 8;
                    setDelayHoursInput(String(clamped));
                  }}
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
                <code style={{ wordBreak: "break-all" }}>{dryRunCmd}</code>
              </div>
            )}

            <div className="md-row" style={{ flexWrap: "wrap", justifyContent: "flex-end", marginTop: "auto" }}>
              <button
                className="md-btn text"
                disabled={busy || isUploading || isProcessing}
                onClick={handleRepairMissingAi}
                title="检测并补跑漏字/卡死分片（跳过健康分片缓存，不重复扣费）"
              >
                质检补跑缺段
              </button>
              <button
                className="md-btn text"
                disabled={busy || isUploading || isProcessing}
                onClick={() => handleRecolor(nonokaSync?.has_changes ? "sync_nonoka" : "auto")}
                title="自动检测 Nonoka 精修字幕/剪辑并重新压制（未修改时可重新执行声纹上色）"
              >
                {nonokaSync?.has_changes ? "同步改动并重压" : "精修后重配色压制"}
              </button>
              <button className="md-btn outlined" disabled={busy || isUploading || isProcessing} onClick={handleSaveMeta}>
                保存修改
              </button>
              <button className="md-btn tonal" disabled={busy || isProcessing} onClick={() => handleUpload(true)}>
                预览命令
              </button>
              {isUploaded ? (
                <>
                  <button
                    className="md-btn outlined"
                    disabled={busy || isProcessing}
                    onClick={() => handleUpload(false, true)}
                    title="如确实需要再次上传可点此重新投稿"
                  >
                    重新投稿
                  </button>
                  <button className="md-btn filled" disabled>
                    <Icon name="check" size={18} />
                    已投稿{effectiveBvid ? ` (${effectiveBvid})` : ""}
                  </button>
                </>
              ) : (
                <button
                  className="md-btn filled"
                  disabled={busy || isUploading || isProcessing}
                  onClick={() => handleUpload(false)}
                >
                  <Icon name={isUploading ? "refresh" : "upload"} size={18} className={isUploading ? "md-spin" : undefined} />
                  {isUploading
                    ? `上传中 ${uploadPct.toFixed(0)}%`
                    : publishMode === "public"
                      ? "立刻公开发布"
                      : publishMode === "scheduled"
                        ? "确认定时投稿"
                        : "确认投稿"}
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
