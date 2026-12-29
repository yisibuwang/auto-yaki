import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type {
  BiliQrStartResult,
  BilibiliPartition,
  BilibiliSeason,
  CookieStatusItem,
  PublishMode,
  PublishTemplate,
  SystemStatus,
  TimelineMode,
  TimelineOverride,
  VideoRecord,
} from "../api/types";
import { BilibiliSeasonField } from "../components/BilibiliSeasonField";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";
import { MdSwitch } from "../components/MdSwitch";
import { VideoStatusPill } from "../components/StatusPill";
import { TimelineSettingsCard } from "../components/TimelineSettingsCard";

interface Props {
  system: SystemStatus | null;
  videos: VideoRecord[];
  onRefreshSystem: () => Promise<void>;
  onOpenReview: (videoId: number) => void;
  onGoEnvironment: () => void;
  onToast: (msg: string) => void;
}

const DEFAULT_TITLE_TEMPLATE = "{prefix}{vtuber_name}｜{title_zh}";

const DEFAULT_TEMPLATE_DESC =
  "{summary}\n\n──────── 原视频信息 ────────\n原标题：{orig_title}\n原作者：{author}\n发布时间：{published_at}\n原链接：{source_url}\n\n※ 声明：本视频为转载搬运，字幕由 AI 辅助听译生成，非人工精翻。";

const TITLE_PLACEHOLDERS = [
  { token: "{prefix}", label: "标题前缀" },
  { token: "{vtuber_name}", label: "VTB名称" },
  { token: "{title_zh}", label: "中文标题" },
  { token: "{orig_title}", label: "原标题" },
  { token: "{date}", label: "发布日期" },
];

const TEMPLATE_PLACEHOLDERS = [
  { token: "{summary}", label: "AI简介摘要" },
  { token: "{timeline}", label: "AI时间轴大纲" },
  { token: "{orig_title}", label: "原标题" },
  { token: "{author}", label: "原作者" },
  { token: "{published_at}", label: "发布时间" },
  { token: "{source_url}", label: "原视频链接" },
  { token: "{vtuber_name}", label: "VTB名称" },
];

export const BilibiliPage: React.FC<Props> = ({
  system,
  videos,
  onRefreshSystem,
  onOpenReview,
  onGoEnvironment,
  onToast,
}) => {
  const dialog = useDialog();
  // Bilibili account login (QR code + manual cookies.json)
  const [loginMethod, setLoginMethod] = useState<"qr" | "manual">("qr");
  const [biliCookieStatus, setBiliCookieStatus] = useState<CookieStatusItem | null>(null);
  const [biliCookieDraft, setBiliCookieDraft] = useState("");
  const [savingCookie, setSavingCookie] = useState(false);
  const [qrSession, setQrSession] = useState<BiliQrStartResult | null>(null);
  const [qrLoading, setQrLoading] = useState(false);
  const [qrStatus, setQrStatus] = useState<string>("");
  const [qrStateKind, setQrStateKind] = useState<"idle" | "waiting" | "scanned" | "expired" | "confirmed" | "error">("idle");
  const pollTimerRef = useRef<number | null>(null);
  const qrSessionSeqRef = useRef<number>(0);
  const cookieFileInputRef = useRef<HTMLInputElement | null>(null);

  // Publish templates, partitions & Bilibili collections (seasons)
  const [templates, setTemplates] = useState<PublishTemplate[]>([]);
  const [partitions, setPartitions] = useState<BilibiliPartition[]>([]);
  const [seasons, setSeasons] = useState<BilibiliSeason[]>([]);
  const [seasonsConfigured, setSeasonsConfigured] = useState(false);
  const [seasonsLoading, setSeasonsLoading] = useState(false);
  const [seasonsError, setSeasonsError] = useState("");
  const [editingTplId, setEditingTplId] = useState<number | null>(null);
  const [tplName, setTplName] = useState("");
  const [tplPrefix, setTplPrefix] = useState("【AI熟肉】");
  const [tplTitleTemplate, setTplTitleTemplate] = useState(DEFAULT_TITLE_TEMPLATE);
  const [tplTid, setTplTid] = useState(21);
  const [tplTags, setTplTags] = useState("VTuber, AI熟肉");
  const [tplSeasonId, setTplSeasonId] = useState<number | null>(null);
  const [tplSectionId, setTplSectionId] = useState<number | null>(null);
  const [tplMode, setTplMode] = useState<PublishMode>("private");
  const [tplDelayInput, setTplDelayInput] = useState("8");
  const [tplDefault, setTplDefault] = useState(false);
  const [tplDesc, setTplDesc] = useState(DEFAULT_TEMPLATE_DESC);
  const [tplTlEnabled, setTplTlEnabled] = useState<"inherit" | "on" | "off">("inherit");
  const [tplTlMode, setTplTlMode] = useState<"inherit" | TimelineMode>("inherit");
  const [tplTlComment, setTplTlComment] = useState<"inherit" | "on" | "off">("inherit");
  const [tplTlChapters, setTplTlChapters] = useState<"inherit" | "on" | "off">("inherit");
  const [savingTemplate, setSavingTemplate] = useState(false);
  const [autoUploadAll, setAutoUploadAll] = useState(Boolean(system?.auto_upload_all));
  const [savingAutoUpload, setSavingAutoUpload] = useState(false);

  useEffect(() => {
    setAutoUploadAll(Boolean(system?.auto_upload_all));
  }, [system?.auto_upload_all]);

  const handleToggleAutoUploadAll = async () => {
    const next = !autoUploadAll;
    setSavingAutoUpload(true);
    try {
      const latest = await api.getSettings();
      const prevUpload = (latest.upload as Record<string, unknown>) || {};
      await api.saveSettings({
        upload: {
          ...prevUpload,
          auto_upload_all: next,
        },
      });
      setAutoUploadAll(next);
      await onRefreshSystem();
      onToast(next ? "已开启全局自动投稿（严格遵循缓冲模式与转载规范）" : "已关闭全局自动投稿（仅对单独开启的 VTB 生效）");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingAutoUpload(false);
    }
  };

  const loadSeasons = useCallback(async () => {
    setSeasonsLoading(true);
    try {
      const res = await api.getBilibiliSeasons();
      setSeasonsConfigured(res.configured);
      setSeasons(res.seasons || []);
      setSeasonsError(res.error || "");
    } catch (err) {
      setSeasonsError(err instanceof Error ? err.message : String(err));
    } finally {
      setSeasonsLoading(false);
    }
  }, []);

  const loadData = useCallback(async () => {
    try {
      const [tpls, parts, ck] = await Promise.all([
        api.listPublishTemplates(),
        api.getBilibiliPartitions(),
        api.getCookiesStatus(),
      ]);
      setTemplates(tpls);
      setPartitions(parts);
      setBiliCookieStatus(ck.bilibili);
    } catch (err) {
      onToast(`加载 B 站配置失败：${err instanceof Error ? err.message : String(err)}`);
    }
    loadSeasons();
  }, [loadSeasons, onToast]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const stopQrPolling = useCallback(() => {
    qrSessionSeqRef.current += 1;
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => stopQrPolling();
  }, [stopQrPolling]);

  const handleStartQrLogin = async () => {
    stopQrPolling();
    const mySeq = qrSessionSeqRef.current;
    setQrLoading(true);
    setQrStatus("正在向 B 站申请登录二维码...");
    setQrStateKind("idle");
    try {
      const started = await api.startBiliQrLogin();
      if (qrSessionSeqRef.current !== mySeq) return;
      setQrSession(started);
      setQrStateKind("waiting");
      setQrStatus("请打开手机哔哩哔哩 App 扫描下方二维码");

      const pollOnce = async () => {
        if (qrSessionSeqRef.current !== mySeq) return;
        try {
          const polled = await api.pollBiliQrLogin(started.auth_code);
          if (qrSessionSeqRef.current !== mySeq) return;
          setQrStateKind(polled.status);
          setQrStatus(polled.message);
          if (polled.status === "confirmed") {
            stopQrPolling();
            setQrSession(null);
            if (polled.cookie_status) {
              setBiliCookieStatus(polled.cookie_status);
            }
            loadSeasons();
            await onRefreshSystem();
            onToast(polled.message);
            return;
          }
          if (polled.status === "expired" || polled.status === "error") {
            stopQrPolling();
            return;
          }
        } catch (err) {
          if (qrSessionSeqRef.current !== mySeq) return;
          stopQrPolling();
          setQrStateKind("error");
          setQrStatus(`轮询失败：${err instanceof Error ? err.message : String(err)}`);
          return;
        }
        pollTimerRef.current = window.setTimeout(pollOnce, 2000);
      };

      pollTimerRef.current = window.setTimeout(pollOnce, 2000);
    } catch (err) {
      if (qrSessionSeqRef.current !== mySeq) return;
      setQrStateKind("error");
      setQrStatus(`生成二维码失败：${err instanceof Error ? err.message : String(err)}`);
      onToast(`申请 B 站二维码失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      if (qrSessionSeqRef.current === mySeq) {
        setQrLoading(false);
      }
    }
  };

  const handleCancelQr = () => {
    stopQrPolling();
    setQrSession(null);
    setQrStateKind("idle");
    setQrStatus("");
  };

  const handleSaveBiliCookies = async () => {
    setSavingCookie(true);
    try {
      const res = await api.saveBilibiliCookies(biliCookieDraft);
      setBiliCookieDraft("");
      setBiliCookieStatus(res);
      loadSeasons();
      await onRefreshSystem();
      onToast("B 站 biliup cookies.json 已保存");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingCookie(false);
    }
  };

  const handleClearBiliCookies = async () => {
    const ok = await dialog.confirm({
      title: "退出 B 站账号并清除凭据",
      message: "确定清除本地保存的 B 站登录凭据（biliup_cookies.json）吗？",
      details: ["清除后需重新扫码或导入 Cookies 才可继续投稿或读取 B 站合集"],
      confirmLabel: "清除凭据",
      tone: "warning",
      icon: "warning",
    });
    if (!ok) return;
    try {
      const res = await api.clearBilibiliCookies();
      setBiliCookieStatus(res);
      setSeasons([]);
      setSeasonsConfigured(false);
      setSeasonsError("");
      await onRefreshSystem();
      onToast("已清除 B 站登录凭据");
    } catch (err) {
      onToast(`清除失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const readFileInto = (file: File, setter: (text: string) => void) => {
    const reader = new FileReader();
    reader.onload = () => setter(String(reader.result || ""));
    reader.onerror = () => onToast(`读取文件失败：${reader.error?.message || "无法读取所选文件"}`);
    reader.readAsText(file, "utf-8");
  };

  const resetTemplateForm = () => {
    setEditingTplId(null);
    setTplName("");
    setTplPrefix("【AI熟肉】");
    setTplTitleTemplate(DEFAULT_TITLE_TEMPLATE);
    setTplTid(21);
    setTplTags("VTuber, AI熟肉");
    setTplSeasonId(null);
    setTplSectionId(null);
    setTplMode("private");
    setTplDelayInput("8");
    setTplDefault(false);
    setTplDesc(DEFAULT_TEMPLATE_DESC);
    setTplTlEnabled("inherit");
    setTplTlMode("inherit");
    setTplTlComment("inherit");
    setTplTlChapters("inherit");
  };

  const startEditTemplate = (t: PublishTemplate) => {
    setEditingTplId(t.id);
    setTplName(t.name);
    setTplPrefix(t.title_prefix);
    setTplTitleTemplate(t.title_template || DEFAULT_TITLE_TEMPLATE);
    setTplTid(t.bili_tid);
    setTplTags(t.bili_tags.join(", "));
    setTplSeasonId(t.bili_season_id ?? null);
    setTplSectionId(t.bili_section_id ?? null);
    setTplMode(t.publish_mode);
    setTplDelayInput(String(t.delay_hours));
    setTplDefault(t.is_default);
    setTplDesc(t.desc_template);
    const ov = t.timeline_override || null;
    setTplTlEnabled(ov?.enabled === true ? "on" : ov?.enabled === false ? "off" : "inherit");
    setTplTlMode(ov?.default_mode ? ov.default_mode : "inherit");
    setTplTlComment(
      ov?.auto_post_comment === true ? "on" : ov?.auto_post_comment === false ? "off" : "inherit"
    );
    setTplTlChapters(
      ov?.enable_chapters === true ? "on" : ov?.enable_chapters === false ? "off" : "inherit"
    );
  };

  const buildTemplateTimelineOverride = (): TimelineOverride | null => {
    const out: TimelineOverride = {};
    if (tplTlEnabled !== "inherit") out.enabled = tplTlEnabled === "on";
    if (tplTlMode !== "inherit") out.default_mode = tplTlMode;
    if (tplTlComment !== "inherit") out.auto_post_comment = tplTlComment === "on";
    if (tplTlChapters !== "inherit") out.enable_chapters = tplTlChapters === "on";
    return Object.keys(out).length > 0 ? out : null;
  };

  const handleSaveTemplate = async () => {
    if (savingTemplate) return;
    if (!tplName.trim()) {
      onToast("请填写发布模板名称");
      return;
    }
    const tags = tplTags
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean);
    const rawDelay = tplDelayInput.trim();
    const parsedDelay = rawDelay === "" ? NaN : Number(rawDelay);
    const safeDelay = Number.isFinite(parsedDelay) ? Math.max(4, Math.min(48, Math.round(parsedDelay))) : 8;
    setSavingTemplate(true);
    try {
      const tlOverride = buildTemplateTimelineOverride();
      if (editingTplId == null) {
        await api.createPublishTemplate({
          name: tplName.trim(),
          title_prefix: tplPrefix.trim(),
          title_template: tplTitleTemplate.trim() || DEFAULT_TITLE_TEMPLATE,
          desc_template: tplDesc,
          bili_tid: Number(tplTid) || 21,
          bili_tags: tags,
          bili_season_id: tplSeasonId,
          bili_section_id: tplSeasonId ? tplSectionId : null,
          publish_mode: tplMode,
          delay_hours: safeDelay,
          is_default: tplDefault,
          timeline_override: tlOverride,
        });
        onToast(`已创建发布模板：${tplName}`);
      } else {
        await api.updatePublishTemplate(editingTplId, {
          name: tplName.trim(),
          title_prefix: tplPrefix.trim(),
          title_template: tplTitleTemplate.trim() || DEFAULT_TITLE_TEMPLATE,
          desc_template: tplDesc,
          bili_tid: Number(tplTid) || 21,
          bili_tags: tags,
          bili_season_id: tplSeasonId,
          bili_section_id: tplSeasonId ? tplSectionId : null,
          publish_mode: tplMode,
          delay_hours: safeDelay,
          is_default: tplDefault,
          timeline_override: tlOverride,
        });
        onToast(`已更新发布模板：${tplName}`);
      }
      resetTemplateForm();
      await loadData();
    } catch (err) {
      onToast(`保存模板失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingTemplate(false);
    }
  };

  const handleDeleteTemplate = async (id: number) => {
    const ok = await dialog.confirm({
      title: "删除发布模板",
      message: "确定删除该 B 站发布模板吗？",
      confirmLabel: "删除模板",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    try {
      await api.deletePublishTemplate(id);
      if (editingTplId === id) {
        resetTemplateForm();
      }
      await loadData();
      onToast("已删除发布模板");
    } catch (err) {
      onToast(`删除模板失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const pendingVideos = videos.filter(
    (v) => v.status === "PENDING_REVIEW" && v.has_video_file !== false
  );
  const uploadedVideos = videos.filter((v) => v.status === "UPLOADED" || v.status === "CLEANED");
  const biliupReady = Boolean(system?.tools.biliup_available);

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>B 站投稿与发布模板中心</h2>
          <p className="md-card-subtitle">
            统一管理 B 站投稿账号凭据（biliup）、多套发布模板（标题前缀 / 简介占位符 / 分区 / 标签 / 缓冲模式）与投稿记录。
          </p>
        </div>
        <div className="md-row" style={{ gap: 8 }}>
          <span className={`md-status-pill ${biliupReady ? "success" : "warning"}`}>
            biliup 工具：{biliupReady ? "已就绪" : "未安装"}
          </span>
          <span className={`md-status-pill ${biliCookieStatus?.configured ? "success" : "warning"}`}>
            B 站账号：{biliCookieStatus?.configured ? "已登录" : "未登录"}
          </span>
          {!biliupReady && (
            <button type="button" className="md-btn tonal sm" onClick={onGoEnvironment}>
              前往环境配置下载 biliup
            </button>
          )}
        </div>
      </div>

      {/* 1. Bilibili Publish Templates Manager */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">1. B 站发布模板管理</h3>
          <p className="md-card-subtitle">
            预先配置不同场景（如切片、歌回、杂谈）的标题前缀、简介模板、分区与标签；VTB 档案可绑定模板，审片投稿时支持一键切换套用。
          </p>
        </div>

        <div className="md-grid-2">
          {/* Existing Templates List */}
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {templates.map((t) => {
              const part = partitions.find((p) => p.tid === t.bili_tid);
              const isEditing = editingTplId === t.id;
              return (
                <div
                  key={t.id}
                  className="md-card"
                  style={{
                    padding: 14,
                    display: "flex",
                    flexDirection: "column",
                    gap: 6,
                    border: isEditing ? "1px solid var(--md-sys-color-primary)" : "1px solid transparent",
                  }}
                >
                  <div className="md-row-between">
                    <div className="md-row" style={{ gap: 8 }}>
                      <strong>{t.name}</strong>
                      {t.is_default && <span className="md-status-pill primary">默认</span>}
                    </div>
                    <div className="md-row" style={{ gap: 4 }}>
                      <button type="button" className="md-btn tonal sm" onClick={() => startEditTemplate(t)}>
                        编辑
                      </button>
                      <button
                        type="button"
                        className="md-icon-btn"
                        onClick={() => handleDeleteTemplate(t.id)}
                        title="删除模板"
                      >
                        <Icon name="delete" size={16} />
                      </button>
                    </div>
                  </div>
                  <div className="md-card-subtitle">
                    标题模板：{t.title_template || DEFAULT_TITLE_TEMPLATE}
                  </div>
                  <div className="md-card-subtitle">
                    前缀：{t.title_prefix || "(无)"} · 分区：{part ? part.name : t.bili_tid} · 模式：
                    {t.publish_mode === "scheduled"
                      ? `定时延迟 ${t.delay_hours}h`
                      : t.publish_mode === "public"
                        ? "立刻公开"
                        : "仅自己可见"}
                  </div>
                  <div className="md-card-subtitle">
                    标签：{t.bili_tags.join("、") || "(无)"}
                    {t.bili_season_id
                      ? ` · 合集：${seasons.find((s) => s.id === t.bili_season_id)?.title || `#${t.bili_season_id}`}`
                      : ""}
                  </div>
                </div>
              );
            })}
          </div>

          {/* Template Editor Form */}
          <div className="md-card" style={{ padding: 16, display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="md-row-between">
              <strong>{editingTplId == null ? "新建发布模板" : "编辑发布模板"}</strong>
              {editingTplId != null && (
                <button type="button" className="md-btn text sm" onClick={resetTemplateForm}>
                  切回新建
                </button>
              )}
            </div>

            <div className="md-row">
              <label className="md-field" style={{ flex: 1 }}>
                <span className="md-field-label">模板名称 *</span>
                <input
                  className="md-input"
                  value={tplName}
                  onChange={(e) => setTplName(e.target.value)}
                  placeholder="例如：歌回切片模板"
                />
              </label>
              <label className="md-field" style={{ width: 150 }}>
                <span className="md-field-label">标题前缀（可留空）</span>
                <input
                  className="md-input"
                  value={tplPrefix}
                  onChange={(e) => setTplPrefix(e.target.value)}
                  placeholder="【AI熟肉】"
                />
              </label>
            </div>

            <div className="md-field">
              <span className="md-field-label">标题模板（点击下方占位符插入，总长自动限 80 字内）</span>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {TITLE_PLACEHOLDERS.map((ph) => (
                  <button
                    key={ph.token}
                    type="button"
                    className="md-chip"
                    style={{ height: 24, fontSize: 11, padding: "0 9px" }}
                    onClick={() => setTplTitleTemplate((prev) => `${prev}${ph.token}`)}
                  >
                    + {ph.label}
                  </button>
                ))}
              </div>
              <input
                className="md-input"
                value={tplTitleTemplate}
                onChange={(e) => setTplTitleTemplate(e.target.value)}
                placeholder="{prefix}{vtuber_name}｜{title_zh}"
              />
              <span className="md-card-subtitle">
                预览：
                {(tplTitleTemplate || DEFAULT_TITLE_TEMPLATE)
                  .replaceAll("{prefix}", tplPrefix.trim())
                  .replaceAll("{vtuber_name}", "示例VTB")
                  .replaceAll("{title_zh}", "深夜歌回精选")
                  .replaceAll("{orig_title}", "【歌枠】Midnight Song")
                  .replaceAll("{date}", "2026-12-17")
                  .slice(0, 80)}
              </span>
            </div>

            <div className="md-row">
              <label className="md-field" style={{ width: 170 }}>
                <span className="md-field-label">B 站投稿分区</span>
                <select
                  className="md-select"
                  value={tplTid}
                  onChange={(e) => setTplTid(Number(e.target.value))}
                >
                  {partitions.map((p) => (
                    <option key={p.tid} value={p.tid}>
                      {p.name} ({p.tid})
                    </option>
                  ))}
                </select>
              </label>
              <label className="md-field" style={{ flex: 1 }}>
                <span className="md-field-label">默认标签（逗号分隔）</span>
                <input className="md-input" value={tplTags} onChange={(e) => setTplTags(e.target.value)} />
              </label>
            </div>

            <BilibiliSeasonField
              label="默认投稿合集（可选，需先登录 B 站）"
              emptyLabel="不指定默认合集"
              seasons={seasons}
              configured={seasonsConfigured}
              loading={seasonsLoading}
              error={seasonsError}
              seasonId={tplSeasonId}
              sectionId={tplSectionId}
              onChange={(sid, secId) => {
                setTplSeasonId(sid);
                setTplSectionId(secId);
              }}
              onRefresh={loadSeasons}
            />

            <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
              <div className="md-btn-group sm" role="group" aria-label="默认发布模式">
                <button
                  type="button"
                  aria-pressed={tplMode === "private"}
                  className={`md-btn-group-item ${tplMode === "private" ? "active" : ""}`}
                  onClick={() => setTplMode("private")}
                >
                  {tplMode === "private" && <Icon name="check" size={14} />}
                  仅自己可见
                </button>
                <button
                  type="button"
                  aria-pressed={tplMode === "scheduled"}
                  className={`md-btn-group-item ${tplMode === "scheduled" ? "active" : ""}`}
                  onClick={() => setTplMode("scheduled")}
                >
                  {tplMode === "scheduled" && <Icon name="check" size={14} />}
                  定时延迟
                </button>
                <button
                  type="button"
                  aria-pressed={tplMode === "public"}
                  className={`md-btn-group-item ${tplMode === "public" ? "active" : ""}`}
                  onClick={() => setTplMode("public")}
                >
                  {tplMode === "public" && <Icon name="check" size={14} />}
                  立刻公开
                </button>
              </div>
              {tplMode === "scheduled" && (
                <label className="md-row" style={{ gap: 6 }}>
                  <span className="md-field-label">延迟(h)</span>
                  <input
                    type="number"
                    min={4}
                    max={48}
                    step={1}
                    className="md-input tabular-nums"
                    style={{ width: 76, padding: "6px 10px" }}
                    value={tplDelayInput}
                    onChange={(e) => setTplDelayInput(e.target.value)}
                    onBlur={() => {
                      const raw = tplDelayInput.trim();
                      const n = raw === "" ? NaN : Number(raw);
                      const clamped = Number.isFinite(n) ? Math.max(4, Math.min(48, Math.round(n))) : 8;
                      setTplDelayInput(String(clamped));
                    }}
                  />
                </label>
              )}
              <label className="md-row" style={{ gap: 8, marginLeft: "auto", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  className="md-checkbox"
                  checked={tplDefault}
                  onChange={(e) => setTplDefault(e.target.checked)}
                />
                <span className="md-field-label">设为默认模板</span>
              </label>
            </div>

            <div className="md-field">
              <span className="md-field-label">简介模板（点击标签快速插入动态占位符，投稿时强制保留原链接）</span>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {TEMPLATE_PLACEHOLDERS.map((ph) => (
                  <button
                    key={ph.token}
                    type="button"
                    className="md-chip"
                    style={{ height: 26, fontSize: 11, padding: "0 10px" }}
                    onClick={() => setTplDesc((d) => `${d}${ph.token}`)}
                  >
                    + {ph.label}
                  </button>
                ))}
              </div>
              <textarea
                className="md-textarea"
                rows={5}
                value={tplDesc}
                onChange={(e) => setTplDesc(e.target.value)}
              />
            </div>

            <details
              style={{
                padding: "8px 10px",
                borderRadius: 10,
                background: "var(--md-sys-color-surface-container-lowest)",
                border: "1px solid var(--md-sys-color-outline-variant)",
              }}
            >
              <summary style={{ cursor: "pointer", fontSize: 12.5, fontWeight: 500 }}>
                高级：按模板单独设置 AI 时间轴（默认跟随全局）
              </summary>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 8, marginTop: 10 }}>
                <label className="md-field" style={{ flex: 1, minWidth: 120 }}>
                  <span className="md-field-label">启用状态</span>
                  <select
                    className="md-select"
                    value={tplTlEnabled}
                    onChange={(e) => setTplTlEnabled(e.target.value as "inherit" | "on" | "off")}
                  >
                    <option value="inherit">继承全局</option>
                    <option value="on">强制启用</option>
                    <option value="off">强制关闭</option>
                  </select>
                </label>
                <label className="md-field" style={{ flex: 1, minWidth: 130 }}>
                  <span className="md-field-label">提取模式</span>
                  <select
                    className="md-select"
                    value={tplTlMode}
                    onChange={(e) => setTplTlMode(e.target.value as "inherit" | TimelineMode)}
                  >
                    <option value="inherit">继承全局</option>
                    <option value="auto">自动识别</option>
                    <option value="qa_list">问答/30问逐项</option>
                    <option value="highlights">联动/杂谈高光</option>
                  </select>
                </label>
                <label className="md-field" style={{ flex: 1, minWidth: 120 }}>
                  <span className="md-field-label">自动发评</span>
                  <select
                    className="md-select"
                    value={tplTlComment}
                    onChange={(e) => setTplTlComment(e.target.value as "inherit" | "on" | "off")}
                  >
                    <option value="inherit">继承全局</option>
                    <option value="on">开启</option>
                    <option value="off">关闭</option>
                  </select>
                </label>
                <label className="md-field" style={{ flex: 1, minWidth: 120 }}>
                  <span className="md-field-label">分段看点</span>
                  <select
                    className="md-select"
                    value={tplTlChapters}
                    onChange={(e) => setTplTlChapters(e.target.value as "inherit" | "on" | "off")}
                  >
                    <option value="inherit">继承全局</option>
                    <option value="on">开启</option>
                    <option value="off">关闭</option>
                  </select>
                </label>
              </div>
            </details>

            <div style={{ display: "flex", justifyContent: "flex-end" }}>
              <button type="button" className="md-btn filled sm" disabled={savingTemplate} onClick={handleSaveTemplate}>
                {savingTemplate ? "保存中..." : editingTplId == null ? "创建模板" : "更新模板"}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* 2. Bilibili Account Login (Cookies) & Upload Queue/History */}
      <div className="md-grid-2">
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between" style={{ flexWrap: "wrap", alignItems: "flex-start" }}>
            <div style={{ flex: 1, minWidth: 200 }}>
              <h3 className="md-card-title">2. B 站投稿账号登录</h3>
              <p className="md-card-subtitle">
                支持手机哔哩哔哩 App 直接扫码登录，或手动粘贴/导入 <code>cookies.json</code>；凭据仅保存在本机 <code>data/cookies/</code>。
              </p>
            </div>
            <span className={`md-status-pill ${biliCookieStatus?.configured ? "success" : "warning"}`}>
              {biliCookieStatus?.configured
                ? biliCookieStatus.mid
                  ? `已登录 · UID ${biliCookieStatus.mid}`
                  : "已登录就绪"
                : "未登录"}
            </span>
          </div>

          <div className="md-btn-group sm" role="group" aria-label="B 站登录方式" style={{ alignSelf: "flex-start" }}>
            <button
              type="button"
              aria-pressed={loginMethod === "qr"}
              className={`md-btn-group-item ${loginMethod === "qr" ? "active" : ""}`}
              onClick={() => setLoginMethod("qr")}
            >
              {loginMethod === "qr" && <Icon name="check" size={14} />}
              手机扫码登录
            </button>
            <button
              type="button"
              aria-pressed={loginMethod === "manual"}
              className={`md-btn-group-item ${loginMethod === "manual" ? "active" : ""}`}
              onClick={() => {
                handleCancelQr();
                setLoginMethod("manual");
              }}
            >
              {loginMethod === "manual" && <Icon name="check" size={14} />}
              手动导入 cookies.json
            </button>
          </div>

          {loginMethod === "qr" ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              {qrSession ? (
                <div className="md-row" style={{ gap: 18, flexWrap: "wrap", alignItems: "center" }}>
                  <div
                    style={{
                      background: "#ffffff",
                      padding: 10,
                      borderRadius: 16,
                      boxShadow: "var(--md-sys-elevation-1)",
                      display: "inline-flex",
                      flexShrink: 0,
                    }}
                  >
                    <img
                      src={qrSession.qr_image_data_url}
                      alt="B站登录二维码"
                      style={{ width: 176, height: 176, display: "block" }}
                    />
                  </div>
                  <div style={{ display: "flex", flexDirection: "column", gap: 10, flex: 1, minWidth: 180 }}>
                    <span
                      className={`md-status-pill ${
                        qrStateKind === "scanned"
                          ? "primary"
                          : qrStateKind === "expired" || qrStateKind === "error"
                            ? "error"
                            : "neutral"
                      }`}
                      style={{ alignSelf: "flex-start" }}
                    >
                      {qrStateKind === "scanned"
                        ? "已扫码 · 等待手机确认"
                        : qrStateKind === "expired"
                          ? "二维码已过期"
                          : qrStateKind === "error"
                            ? "登录异常"
                            : "等待扫码中"}
                    </span>
                    <div style={{ fontSize: 13.5, lineHeight: 1.5 }}>{qrStatus}</div>
                    <div className="md-row" style={{ gap: 8 }}>
                      <button
                        type="button"
                        className="md-btn tonal sm"
                        disabled={qrLoading}
                        onClick={handleStartQrLogin}
                      >
                        <Icon name="refresh" size={15} className={qrLoading ? "md-spin" : undefined} />
                        刷新二维码
                      </button>
                      <button type="button" className="md-btn text sm" onClick={handleCancelQr}>
                        取消
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                <div className="md-card" style={{ padding: 16, display: "flex", flexDirection: "column", gap: 10 }}>
                  <div className="md-card-subtitle" style={{ lineHeight: 1.6 }}>
                    {qrStateKind === "confirmed"
                      ? qrStatus
                      : biliCookieStatus?.configured
                        ? "当前账号已处于登录状态，可直接用于审片台自动投稿；如需切换账号可重新扫码覆盖。"
                        : "点击下方按钮生成 B 站官方 TV 登录二维码，手机扫码确认后会自动生成与 biliup-rs 完全兼容的登录凭据（支持自动刷新 Token）。"}
                  </div>
                  {qrStateKind === "error" && qrStatus && (
                    <div style={{ color: "var(--md-sys-color-error)", fontSize: 12.5 }}>{qrStatus}</div>
                  )}
                  <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="md-btn filled sm"
                      disabled={qrLoading}
                      onClick={handleStartQrLogin}
                    >
                      <Icon name="refresh" size={15} className={qrLoading ? "md-spin" : undefined} />
                      {qrLoading ? "申请二维码中..." : biliCookieStatus?.configured ? "重新扫码切换账号" : "获取登录二维码"}
                    </button>
                    {biliCookieStatus?.configured && (
                      <button type="button" className="md-btn text sm" onClick={handleClearBiliCookies}>
                        退出登录（清除凭据）
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          ) : (
            <>
              <textarea
                className="md-textarea"
                rows={4}
                style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
                value={biliCookieDraft}
                onChange={(e) => setBiliCookieDraft(e.target.value)}
                placeholder='{"cookie_info": {"cookies": [...]}, "token_info": {...}}'
              />
              <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="md-btn filled sm"
                  disabled={savingCookie || !biliCookieDraft.trim()}
                  onClick={handleSaveBiliCookies}
                >
                  保存 B 站 Cookies
                </button>
                <button
                  type="button"
                  className="md-btn tonal sm"
                  onClick={() => cookieFileInputRef.current?.click()}
                >
                  导入 cookies.json
                </button>
                <input
                  ref={cookieFileInputRef}
                  type="file"
                  accept=".json"
                  style={{ display: "none" }}
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (f) readFileInto(f, setBiliCookieDraft);
                    e.target.value = "";
                  }}
                />
                {biliCookieStatus?.configured && (
                  <button type="button" className="md-btn text sm" onClick={handleClearBiliCookies}>
                    清除凭据
                  </button>
                )}
              </div>
            </>
          )}
        </div>

        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between" style={{ flexWrap: "wrap", alignItems: "flex-start" }}>
            <div style={{ flex: 1, minWidth: 200 }}>
              <h3 className="md-card-title">3. 待投稿与历史投稿记录</h3>
              <p className="md-card-subtitle">
                强制以转载模式（<code>copyright=2</code>）附带原链接投稿，支持仅自己可见、定时延迟缓冲或立刻公开发布。
              </p>
            </div>
            <span className="md-status-pill neutral tabular-nums">
              待投 {pendingVideos.length} · 已投 {uploadedVideos.length}
            </span>
          </div>

          {pendingVideos.length === 0 && uploadedVideos.length === 0 ? (
            <div className="md-card" style={{ padding: 24, textAlign: "center" }}>
              <div className="md-card-subtitle">
                暂无待投稿或已投稿记录。视频完成压制与文案生成后会出现在此处，可一键进入审片并投稿至 B 站。
              </div>
            </div>
          ) : (
            <div
              style={{
                display: "flex",
                flexDirection: "column",
                gap: 8,
                maxHeight: 320,
                overflowY: "auto",
                paddingRight: 6,
              }}
            >
              {pendingVideos.map((v) => (
                <div key={v.id} className="md-card md-row-between" style={{ padding: "10px 14px", gap: 12 }}>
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
                    <div className="md-row" style={{ gap: 8, marginTop: 4, flexWrap: "wrap" }}>
                      <VideoStatusPill status={v.status} />
                      <span className="md-card-subtitle tabular-nums">{v.video_id}</span>
                    </div>
                  </div>
                  <button type="button" className="md-btn filled sm" onClick={() => onOpenReview(v.id)}>
                    <Icon name="upload" size={15} />
                    审片并投稿
                  </button>
                </div>
              ))}

              {uploadedVideos.slice(0, 12).map((v) => (
                <div key={v.id} className="md-card md-row-between" style={{ padding: "10px 14px", gap: 12 }}>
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
                    <div className="md-row" style={{ gap: 8, marginTop: 4, flexWrap: "wrap" }}>
                      <VideoStatusPill status={v.status} />
                      {v.bvid && (
                        <a
                          href={`https://www.bilibili.com/video/${v.bvid}`}
                          target="_blank"
                          rel="noreferrer"
                          className="md-card-subtitle tabular-nums"
                          style={{ color: "var(--md-sys-color-primary)", textDecoration: "none" }}
                        >
                          {v.bvid}
                        </a>
                      )}
                    </div>
                  </div>
                  {v.status !== "CLEANED" && v.has_video_file !== false && (
                    <button type="button" className="md-btn text sm" onClick={() => onOpenReview(v.id)}>
                      详情
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* 4. Global Auto-Upload Toggle */}
      <div
        className="md-card outlined md-row-between"
        style={{ padding: "14px 18px", flexWrap: "wrap", gap: 14 }}
      >
        <div style={{ flex: 1, minWidth: 240 }}>
          <div style={{ fontWeight: 600, fontSize: 15 }}>全局自动投稿开关</div>
          <div className="md-card-subtitle">
            开启后，已核验合规且压制完成的视频在生成文案后会自动按模板模式（仅自己可见 / 定时延迟 / 立刻公开）投稿至 B 站；也可保持关闭，仅在「VTB 档案」中按单个频道开启。
          </div>
        </div>
        <MdSwitch
          checked={autoUploadAll}
          disabled={savingAutoUpload}
          label="全局自动投稿开关"
          onChange={handleToggleAutoUploadAll}
        />
      </div>

      {/* 5. AI Timeline & Progress-Bar Chapters Settings */}
      <TimelineSettingsCard
        system={system}
        onRefreshSystem={onRefreshSystem}
        onToast={onToast}
      />
    </div>
  );
};
