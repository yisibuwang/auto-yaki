import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api/client";
import type {
  BilibiliPartition,
  BilibiliSeason,
  NonokaKnowledgeEntry,
  PublishTemplate,
  VoiceprintRecord,
  Vtuber,
} from "../api/types";
import { BilibiliSeasonField } from "../components/BilibiliSeasonField";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";
import { MdSwitch } from "../components/MdSwitch";
import { VtuberAvatar } from "../components/VtuberAvatar";
import { oshiTonalVars } from "../theme/color";

interface Props {
  vtubers: Vtuber[];
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
}

function describePollError(raw?: string): {
  isTransient: boolean;
  pillLabel: string;
  displayText: string;
} {
  const msg = (raw || "").trim();
  const codeMatch = msg.match(/\b(503|502|504|500|429)\b/);
  const low = msg.toLowerCase();
  const isTimeout = low.includes("timeout") || low.includes("timed out") || msg.includes("超时");
  const isServiceUnavailable =
    Boolean(codeMatch) ||
    low.includes("service unavailable") ||
    msg.includes("暂时不可用") ||
    msg.includes("请求过于频繁");

  if (isServiceUnavailable || isTimeout) {
    const code = codeMatch ? codeMatch[1] : "";
    const pillLabel = code ? `源站波动 (${code})` : isTimeout ? "连接超时" : "源站波动";
    // Translate legacy raw English httpx errors already persisted in SQLite into friendly Chinese
    const looksRawEnglish =
      low.includes("server error") ||
      low.includes("for url") ||
      low.includes("service unavailable") ||
      low.includes("client error");
    const displayText = looksRawEnglish
      ? code === "429"
        ? "YouTube 请求过于频繁（HTTP 429），稍后将自动重试，或可切换代理节点 / 调大追更间隔。"
        : `YouTube 频道源暂时不可用（HTTP ${code || "503"}，服务端临时波动或代理节点受限），点击「立即追更」或等待下次轮询将自动重试并切换备用通道。`
      : msg;
    return { isTransient: true, pillLabel, displayText };
  }

  return {
    isTransient: false,
    pillLabel: "追更异常",
    displayText: msg || "追更请求失败",
  };
}

const EMPTY_FORM = {
  name: "",
  aliases: "",
  channel_input: "",
  channel_id: "",
  channel_url: "",
  platform: "youtube",
  primary_color: "#FF7EB6",
  secondary_color: "#6B7280",
  knowledge_subject: "",
  badge_text: "",
  bili_tid: 21,
  bili_tags_text: "VTuber, AI熟肉",
  bili_season_id: null as number | null,
  bili_section_id: null as number | null,
  max_auto_duration_min: 45,
  min_auto_duration_sec: 0,
  skip_shorts: false,
  title_include_keywords: "",
  title_exclude_keywords: "",
  long_video_policy: "subtitle_only" as "subtitle_only" | "skip" | "full",
  allow_repost_confirmed: true,
  keep_forever: false,
  enabled: true,
  publish_template_id: null as number | null,
  avatar_url: "",
  auto_upload: false,
};

export const VtubersPage: React.FC<Props> = ({ vtubers, onRefresh, onToast }) => {
  const dialog = useDialog();
  const [sheetOpen, setSheetOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const editingIdRef = useRef<number | null>(null);
  editingIdRef.current = editingId;
  const sheetSessionRef = useRef<number>(0);
  const vpFileInputRef = useRef<HTMLInputElement | null>(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [resolving, setResolving] = useState(false);
  const [refreshingAvatarId, setRefreshingAvatarId] = useState<number | null>(null);
  const [pollingVtuberId, setPollingVtuberId] = useState<number | null>(null);
  const [voiceprints, setVoiceprints] = useState<VoiceprintRecord[]>([]);
  const [uploadingVp, setUploadingVp] = useState(false);
  const [partitions, setPartitions] = useState<BilibiliPartition[]>([]);
  const [templates, setTemplates] = useState<PublishTemplate[]>([]);
  const [seasons, setSeasons] = useState<BilibiliSeason[]>([]);
  const [seasonsConfigured, setSeasonsConfigured] = useState(false);
  const [seasonsLoading, setSeasonsLoading] = useState(false);
  const [seasonsError, setSeasonsError] = useState("");
  const [knowledgeEntries, setKnowledgeEntries] = useState<NonokaKnowledgeEntry[]>([]);
  const [loadingKnowledge, setLoadingKnowledge] = useState(false);

  const loadSeasons = async () => {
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
  };

  useEffect(() => {
    Promise.all([api.getBilibiliPartitions(), api.listPublishTemplates()])
      .then(([parts, tpls]) => {
        setPartitions(parts);
        setTemplates(tpls);
      })
      .catch((err) => {
        onToast(`加载 B 站分区/发布模板失败：${err instanceof Error ? err.message : String(err)}`);
      });
    loadSeasons();
  }, []);

  const closeSheet = () => {
    sheetSessionRef.current += 1;
    setSheetOpen(false);
  };

  useEffect(() => {
    if (!sheetOpen) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        closeSheet();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sheetOpen]);

  const openCreate = () => {
    sheetSessionRef.current += 1;
    const defTpl = templates.find((t) => t.is_default) || templates[0];
    setEditingId(null);
    setForm({
      ...EMPTY_FORM,
      bili_tid: defTpl ? defTpl.bili_tid : 21,
      bili_tags_text: defTpl ? defTpl.bili_tags.join(", ") : "VTuber, AI熟肉",
      bili_season_id: defTpl?.bili_season_id ?? null,
      bili_section_id: defTpl?.bili_section_id ?? null,
      publish_template_id: defTpl ? defTpl.id : null,
    });
    setVoiceprints([]);
    setSheetOpen(true);
  };

  const openEdit = (v: Vtuber) => {
    sheetSessionRef.current += 1;
    setEditingId(v.id);
    setForm({
      name: v.name,
      aliases: v.aliases || "",
      channel_input: v.channel_url,
      channel_id: v.channel_id,
      channel_url: v.channel_url,
      platform: v.platform,
      primary_color: v.primary_color,
      secondary_color: v.secondary_color,
      knowledge_subject: v.knowledge_subject,
      badge_text: v.badge_text,
      bili_tid: v.bili_tid,
      bili_tags_text: v.bili_tags.join(", "),
      bili_season_id: v.bili_season_id ?? null,
      bili_section_id: v.bili_section_id ?? null,
      max_auto_duration_min: Math.round(v.max_auto_duration_sec / 60),
      min_auto_duration_sec: v.min_auto_duration_sec ?? 0,
      skip_shorts: Boolean(v.skip_shorts),
      title_include_keywords: v.title_include_keywords || "",
      title_exclude_keywords: v.title_exclude_keywords || "",
      long_video_policy: v.long_video_policy,
      allow_repost_confirmed: v.allow_repost_confirmed,
      keep_forever: v.keep_forever,
      enabled: v.enabled,
      publish_template_id: v.publish_template_id ?? null,
      avatar_url: v.avatar_url || "",
      auto_upload: Boolean(v.auto_upload),
    });
    setVoiceprints([]);
    setSheetOpen(true);
    const targetId = v.id;
    api
      .listVoiceprints(targetId)
      .then((list) => {
        if (editingIdRef.current === targetId) setVoiceprints(list);
      })
      .catch(() => {
        if (editingIdRef.current === targetId) setVoiceprints([]);
      });
  };

  const handleResolveChannel = async () => {
    const target = (form.channel_input || form.channel_url || form.channel_id).trim();
    if (!target) {
      onToast("请先粘贴 YouTube 频道链接或 @handle");
      return;
    }
    const sess = sheetSessionRef.current;
    setResolving(true);
    try {
      const res = await api.resolveYoutubeChannel(target);
      if (sheetSessionRef.current !== sess) return;
      setForm((prev) => ({
        ...prev,
        channel_id: res.channel_id,
        channel_url: res.channel_url,
        name: prev.name.trim() ? prev.name : res.name || prev.name,
        avatar_url: res.avatar_url || prev.avatar_url,
      }));
      onToast(
        `解析成功：${res.name || res.channel_id}${res.avatar_url ? "（已获取频道头像）" : ""}`
      );
    } catch (err) {
      if (sheetSessionRef.current === sess) {
        onToast(`解析失败：${err instanceof Error ? err.message : String(err)}`);
      }
    } finally {
      if (sheetSessionRef.current === sess) {
        setResolving(false);
      }
    }
  };

  const handleSelectTemplate = (rawVal: string) => {
    const tplId = rawVal ? Number(rawVal) : null;
    const found = templates.find((t) => t.id === tplId);
    setForm((prev) => ({
      ...prev,
      publish_template_id: tplId,
      bili_tid: found ? found.bili_tid : prev.bili_tid,
      bili_tags_text: found ? found.bili_tags.join(", ") : prev.bili_tags_text,
      bili_season_id: found ? (found.bili_season_id ?? null) : prev.bili_season_id,
      bili_section_id: found ? (found.bili_section_id ?? null) : prev.bili_section_id,
    }));
  };

  const handleUploadVoiceprint = async (file: File) => {
    const targetId = editingId;
    if (targetId == null) return;
    setUploadingVp(true);
    try {
      const b64 = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
          const result = String(reader.result || "");
          const comma = result.indexOf(",");
          resolve(comma >= 0 ? result.slice(comma + 1) : result);
        };
        reader.onerror = () => reject(reader.error || new Error("读取音频文件失败"));
        reader.readAsDataURL(file);
      });
      await api.enrollVoiceprint(targetId, { filename: file.name, content_base64: b64 });
      const latest = await api.listVoiceprints(targetId);
      if (editingIdRef.current === targetId) {
        setVoiceprints(latest);
      }
      onToast("已提取 WeSpeaker 256 维声纹并入库");
    } catch (err) {
      onToast(`声纹入库失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUploadingVp(false);
    }
  };

  const handleDeleteVoiceprint = async (vpId: number) => {
    if (editingId == null) return;
    try {
      await api.deleteVoiceprint(vpId);
      setVoiceprints((prev) => prev.filter((item) => item.id !== vpId));
      onToast("已移除声纹样本");
    } catch (err) {
      onToast(`移除声纹失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleRefreshAvatar = async (vtuberId: number) => {
    const sess = sheetSessionRef.current;
    setRefreshingAvatarId(vtuberId);
    try {
      const res = await api.refreshVtuberAvatar(vtuberId);
      if (res.avatar_url && sheetSessionRef.current === sess && editingIdRef.current === vtuberId) {
        setForm((prev) => ({ ...prev, avatar_url: res.avatar_url }));
      }
      await onRefresh();
      onToast("已从频道主页更新最新头像");
    } catch (err) {
      onToast(`刷新头像失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setRefreshingAvatarId(null);
    }
  };

  const handlePollVtuber = async (v: Vtuber) => {
    setPollingVtuberId(v.id);
    try {
      const res = await api.pollVtuber(v.id);
      await onRefresh();
      onToast(
        res.discovered.length > 0
          ? `${v.name} 追更完成：发现 ${res.discovered.length} 个新视频`
          : `${v.name} 追更完成：当前无新视频`
      );
    } catch (err) {
      await onRefresh();
      onToast(`${v.name} 追更失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPollingVtuberId(null);
    }
  };

  const handleSave = async () => {
    let cid = form.channel_id.trim();
    let curl = form.channel_url.trim();
    let vname = form.name.trim();
    let avatarUrl = form.avatar_url.trim();

    setSaving(true);
    try {
      // Auto-resolve transparently if user pasted a URL/@handle and clicked Save directly
      if (!cid && form.channel_input.trim()) {
        try {
          const res = await api.resolveYoutubeChannel(form.channel_input.trim());
          cid = res.channel_id;
          curl = res.channel_url;
          if (!vname && res.name) vname = res.name;
          if (!avatarUrl && res.avatar_url) avatarUrl = res.avatar_url;
          setForm((prev) => ({
            ...prev,
            channel_id: cid,
            channel_url: curl,
            name: vname || prev.name,
            avatar_url: avatarUrl || prev.avatar_url,
          }));
        } catch (err) {
          onToast(`自动解析频道链接失败：${err instanceof Error ? err.message : String(err)}`);
          return;
        }
      }

      if (!vname || !cid) {
        onToast("请填写 VTB 名称并粘贴 YouTube 频道链接（或点击自动解析）");
        return;
      }

      const normColor = (raw: string): string | null => {
        const trimmed = raw.trim();
        const withHash = trimmed.startsWith("#") ? trimmed : `#${trimmed}`;
        return /^#[0-9A-Fa-f]{6}$/.test(withHash) ? withHash.toUpperCase() : null;
      };
      const safePrimary = normColor(form.primary_color);
      const safeSecondary = normColor(form.secondary_color);
      if (!safePrimary || !safeSecondary) {
        onToast("应援色格式无效，请填写 6 位十六进制色值（例如 #FF7EB6）");
        return;
      }

      const safeMin =
        Number.isFinite(form.max_auto_duration_min) && form.max_auto_duration_min > 0
          ? form.max_auto_duration_min
          : 45;
      const safeMaxSec = Math.max(60, Math.round(safeMin * 60));
      const safeMinSec = Math.max(0, Math.min(86400, Math.round(Number(form.min_auto_duration_sec) || 0)));
      if (safeMinSec > 0 && safeMinSec > safeMaxSec) {
        onToast(`最短收录时长（${safeMinSec} 秒）不能大于自动压制时长上限（${safeMaxSec} 秒）`);
        return;
      }

      const tags = form.bili_tags_text
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      const url = curl || `https://www.youtube.com/channel/${cid}`;
      const payloadCommon = {
        name: vname,
        aliases: form.aliases.trim(),
        channel_url: url,
        primary_color: safePrimary,
        secondary_color: safeSecondary,
        knowledge_subject: form.knowledge_subject.trim(),
        badge_text: form.badge_text.trim().slice(0, 24), // 允许留空，不贴多余角标
        bili_tid: Number(form.bili_tid) || 21,
        bili_tags: tags,
        bili_season_id: form.bili_season_id,
        bili_section_id: form.bili_season_id ? form.bili_section_id : null,
        max_auto_duration_sec: safeMaxSec,
        min_auto_duration_sec: safeMinSec,
        skip_shorts: Boolean(form.skip_shorts),
        title_include_keywords: form.title_include_keywords.trim(),
        title_exclude_keywords: form.title_exclude_keywords.trim(),
        long_video_policy: form.long_video_policy,
        allow_repost_confirmed: form.allow_repost_confirmed,
        keep_forever: form.keep_forever,
        enabled: form.enabled,
        publish_template_id: form.publish_template_id,
        avatar_url: avatarUrl,
        auto_upload: form.auto_upload,
      };
      if (editingId == null) {
        await api.createVtuber({
          ...payloadCommon,
          channel_id: cid,
          platform: "youtube",
        });
        onToast(`已添加 VTB：${vname}`);
      } else {
        await api.updateVtuber(editingId, payloadCommon);
        onToast(`已更新档案：${vname}`);
      }
      closeSheet();
      await onRefresh();
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const toggleEnabled = async (v: Vtuber) => {
    try {
      await api.updateVtuber(v.id, { enabled: !v.enabled });
      await onRefresh();
    } catch (err) {
      onToast(`切换监控状态失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const removeVtb = async (v: Vtuber) => {
    const ok = await dialog.confirm({
      title: "删除 VTB 档案",
      message: `确定删除 ${v.name} 的监控档案吗？`,
      details: ["已下载的视频记录与字幕文件会继续保留"],
      confirmLabel: "删除档案",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    try {
      await api.deleteVtuber(v.id);
      onToast(`已删除 ${v.name}`);
      await onRefresh();
    } catch (err) {
      onToast(`删除档案失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between">
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>VTB 监控与应援色档案</h2>
          <p className="md-card-subtitle">
            直接粘贴 YouTube 频道主页链接或 <code>@handle</code> 自动识别频道，绑定专属应援色与 B 站发布模板。
          </p>
        </div>
        <button className="md-btn filled" onClick={openCreate}>
          <Icon name="add" size={18} />
          添加 VTB
        </button>
      </div>

      {vtubers.length === 0 ? (
        <div className="md-card outlined" style={{ textAlign: "center", padding: 48 }}>
          <h3 className="md-card-title">还没有添加 VTB 频道</h3>
          <p className="md-card-subtitle" style={{ marginBottom: 16 }}>
            点击右上角「添加 VTB」粘贴 YouTube 频道主页链接，软件会自动解析频道 ID 与名称。
          </p>
          <button className="md-btn tonal" onClick={openCreate}>
            <Icon name="add" size={18} />
            创建第一个 VTB 档案
          </button>
        </div>
      ) : (
        <div className="md-grid-3">
          {vtubers.map((v, idx) => {
            const accentVars = oshiTonalVars(v.primary_color);
            const part = partitions.find((p) => p.tid === v.bili_tid);
            return (
              <div
                key={v.id}
                className="md-card elevated interactive md-card-stagger"
                style={{
                  ["--stagger" as string]: Math.min(idx, 10),
                  borderTop: `4px solid ${v.primary_color}`,
                  display: "flex",
                  flexDirection: "column",
                  gap: 12,
                }}
              >
                <div className="md-row-between">
                  <div className="md-row" style={{ flex: 1, minWidth: 0 }}>
                    <VtuberAvatar vtuber={v} size={44} />
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div
                        style={{
                          fontWeight: 600,
                          fontSize: 16,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                        title={v.name}
                      >
                        {v.name}
                      </div>
                      <div
                        className="md-card-subtitle tabular-nums"
                        style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                      >
                        {v.channel_id}
                      </div>
                    </div>
                  </div>
                  <MdSwitch
                    checked={v.enabled}
                    label={`启用 ${v.name} 监控`}
                    onChange={() => toggleEnabled(v)}
                  />
                </div>

                <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                  <span className="md-status-pill md-oshi-pill" style={accentVars}>
                    <Icon name="palette" size={14} />
                    主色 {v.primary_color}
                  </span>
                  <span className="md-status-pill neutral">
                    {v.badge_text ? `角标：${v.badge_text}` : "无封面角标"}
                  </span>
                  <span className="md-status-pill neutral">
                    分区：{part ? part.name : `tid ${v.bili_tid}`}
                  </span>
                  {v.keep_forever && (
                    <span className="md-status-pill primary">
                      <Icon name="lock" size={13} /> 永久保留
                    </span>
                  )}
                  {v.auto_upload && (
                    <span className="md-status-pill success">
                      <Icon name="upload" size={13} /> 自动投稿
                    </span>
                  )}
                  {(v.skip_shorts ||
                    (v.min_auto_duration_sec || 0) > 0 ||
                    Boolean(v.title_include_keywords) ||
                    Boolean(v.title_exclude_keywords)) && (
                    <span
                      className="md-status-pill neutral"
                      title={[
                        v.skip_shorts ? "跳过 Shorts" : "",
                        (v.min_auto_duration_sec || 0) > 0 ? `最短 ${v.min_auto_duration_sec}s` : "",
                        v.title_include_keywords ? `仅含：${v.title_include_keywords}` : "",
                        v.title_exclude_keywords ? `排除：${v.title_exclude_keywords}` : "",
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    >
                      已设过滤规则
                    </span>
                  )}
                  {v.last_poll_status === "ok" && v.last_poll_at && (
                    <span
                      className="md-status-pill success tabular-nums"
                      title={`最近一次追更成功时间：${v.last_poll_at}`}
                    >
                      <Icon name="check" size={13} /> 追更正常 ·{" "}
                      {new Date(v.last_poll_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                    </span>
                  )}
                  {v.last_poll_status === "error" && (() => {
                    const info = describePollError(v.last_poll_error);
                    return (
                      <span
                        className={`md-status-pill ${info.isTransient ? "warning" : "error"}`}
                        title={v.last_poll_error || info.displayText}
                      >
                        <Icon name={info.isTransient ? "warning" : "error"} size={13} /> {info.pillLabel}
                      </span>
                    );
                  })()}
                </div>

                {v.last_poll_status === "error" && v.last_poll_error && (() => {
                  const info = describePollError(v.last_poll_error);
                  return (
                    <div
                      style={{
                        fontSize: 12,
                        lineHeight: 1.45,
                        color: info.isTransient
                          ? "var(--md-sys-color-on-warning-container)"
                          : "var(--md-sys-color-on-error-container)",
                        background: info.isTransient
                          ? "var(--md-sys-color-warning-container)"
                          : "var(--md-sys-color-error-container)",
                        padding: "8px 12px",
                        borderRadius: "var(--md-sys-shape-md)",
                      }}
                      title={v.last_poll_error}
                    >
                      <div
                        style={{
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          display: "-webkit-box",
                          WebkitLineClamp: 2,
                          WebkitBoxOrient: "vertical",
                          wordBreak: "break-word",
                        }}
                      >
                        {info.displayText}
                      </div>
                    </div>
                  );
                })()}

                <div className="md-row-between" style={{ marginTop: "auto", paddingTop: 6 }}>
                  <div className="md-row" style={{ gap: 6 }}>
                    <button className="md-btn tonal sm" onClick={() => openEdit(v)}>
                      编辑配置
                    </button>
                    <button
                      type="button"
                      className="md-btn outlined sm"
                      disabled={pollingVtuberId === v.id}
                      onClick={() => handlePollVtuber(v)}
                      title="仅检查该频道是否有新视频并更新追更健康状态"
                    >
                      <Icon
                        name="refresh"
                        size={14}
                        className={pollingVtuberId === v.id ? "md-spin" : undefined}
                      />
                      {pollingVtuberId === v.id ? "追更中..." : "立即追更"}
                    </button>
                  </div>
                  <button className="md-icon-btn" onClick={() => removeVtb(v)} title="删除档案">
                    <Icon name="delete" size={18} />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* MD3 Side Sheet Editor rendered via Portal so viewport height is never clipped */}
      {sheetOpen &&
        createPortal(
          <div className="md-scrim" onClick={closeSheet}>
            <div
              className="md-side-sheet"
              role="dialog"
              aria-modal="true"
              aria-labelledby="md-vtuber-sheet-title"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="md-side-sheet-header">
                <h3 id="md-vtuber-sheet-title" className="md-title-large" style={{ fontSize: 18 }}>
                  {editingId == null ? "添加 VTB 档案" : "编辑 VTB 档案"}
                </h3>
                <button
                  type="button"
                  className="md-icon-btn"
                  aria-label="关闭抽屉"
                  onClick={closeSheet}
                >
                  <Icon name="close" />
                </button>
              </div>
              <div className="md-side-sheet-body">
                {(() => {
                  const editingVtb = editingId != null ? vtubers.find((x) => x.id === editingId) : null;
                  const previewUrl =
                    editingId == null && form.avatar_url
                      ? `/api/youtube/avatar-preview?url=${encodeURIComponent(form.avatar_url)}`
                      : undefined;
                  return (
                    <div
                      className="md-card md-row-between"
                      style={{
                        padding: "10px 14px",
                        borderRadius: 14,
                        border: "1px solid var(--md-sys-color-outline-variant)",
                        gap: 12,
                      }}
                    >
                      <div className="md-row" style={{ gap: 12, minWidth: 0 }}>
                        <VtuberAvatar
                          vtuber={editingVtb}
                          previewSrc={previewUrl}
                          fallbackName={form.name || "V"}
                          primaryColor={form.primary_color}
                          size={48}
                        />
                        <div style={{ minWidth: 0 }}>
                          <div style={{ fontWeight: 600, fontSize: 14 }}>频道主页头像</div>
                          <div className="md-card-subtitle" style={{ fontSize: 12 }}>
                            {editingVtb?.avatar_cached
                              ? "已从 YouTube 主页缓存到本地"
                              : form.avatar_url
                              ? "已解析主页头像，保存后自动缓存"
                              : "解析频道链接后自动同步主页头像"}
                          </div>
                        </div>
                      </div>
                      {editingId != null && (
                        <button
                          type="button"
                          className="md-btn tonal sm"
                          disabled={refreshingAvatarId === editingId}
                          onClick={() => handleRefreshAvatar(editingId)}
                        >
                          <Icon
                            name="refresh"
                            size={15}
                            className={refreshingAvatarId === editingId ? "md-spin" : undefined}
                          />
                          {refreshingAvatarId === editingId ? "刷新中..." : "刷新头像"}
                        </button>
                      )}
                    </div>
                  );
                })()}

                {editingId == null && (
                  <div className="md-field">
                    <span className="md-field-label">YouTube 频道链接 / @handle *（自动计算 Channel ID）</span>
                    <div className="md-row" style={{ gap: 8 }}>
                      <input
                        className="md-input"
                        aria-label="YouTube 频道链接或 @handle"
                        value={form.channel_input}
                        onChange={(e) =>
                          setForm({ ...form, channel_input: e.target.value, channel_id: "", channel_url: "" })
                        }
                        placeholder="https://www.youtube.com/@SuiseiChannel"
                      />
                      <button
                        type="button"
                        className="md-btn tonal sm"
                        disabled={resolving}
                        onClick={handleResolveChannel}
                      >
                        {resolving ? "解析中..." : "自动解析"}
                      </button>
                    </div>
                  </div>
                )}

                <label className="md-field">
                  <span className="md-field-label">VTB 名称 *</span>
                  <input
                    className="md-input"
                    value={form.name}
                    onChange={(e) => setForm({ ...form, name: e.target.value })}
                    placeholder="自动解析后回填，也可手动修改"
                  />
                </label>

                <label className="md-field">
                  <span className="md-field-label">联动识别别名 / 昵称（逗号分隔，用于联动自动匹配）</span>
                  <input
                    className="md-input"
                    value={form.aliases}
                    onChange={(e) => setForm({ ...form, aliases: e.target.value })}
                    placeholder="例如：星街, すいちゃん, Suisei（可留空，默认也会匹配频道名与 @handle）"
                  />
                </label>

                <label className="md-field">
                  <span className="md-field-label">Channel ID（自动计算，一般无需手填）</span>
                  <input
                    className="md-input tabular-nums"
                    disabled={editingId != null}
                    value={form.channel_id}
                    onChange={(e) => setForm({ ...form, channel_id: e.target.value })}
                    placeholder="点击上方「自动解析」自动生成 UC..."
                  />
                </label>

                <div className="md-row">
                  <div className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">主说话人应援色</span>
                    <div className="md-row">
                      <input
                        type="color"
                        aria-label="选择主说话人应援色"
                        value={/^#[0-9A-Fa-f]{6}$/.test(form.primary_color) ? form.primary_color : "#FF7EB6"}
                        onChange={(e) => setForm({ ...form, primary_color: e.target.value.toUpperCase() })}
                        style={{ width: 44, height: 38, border: "none", background: "transparent", cursor: "pointer" }}
                      />
                      <input
                        className="md-input tabular-nums"
                        aria-label="主说话人应援色色值"
                        value={form.primary_color}
                        onChange={(e) => setForm({ ...form, primary_color: e.target.value })}
                      />
                    </div>
                  </div>

                  <div className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">客串轨道副色</span>
                    <div className="md-row">
                      <input
                        type="color"
                        aria-label="选择客串轨道副色"
                        value={/^#[0-9A-Fa-f]{6}$/.test(form.secondary_color) ? form.secondary_color : "#6B7280"}
                        onChange={(e) => setForm({ ...form, secondary_color: e.target.value.toUpperCase() })}
                        style={{ width: 44, height: 38, border: "none", background: "transparent", cursor: "pointer" }}
                      />
                      <input
                        className="md-input tabular-nums"
                        aria-label="客串轨道副色色值"
                        value={form.secondary_color}
                        onChange={(e) => setForm({ ...form, secondary_color: e.target.value })}
                      />
                    </div>
                  </div>
                </div>

                <div className="md-row">
                  <label className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">封面角标文案（留空则不贴任何东西）</span>
                    <input
                      className="md-input"
                      maxLength={24}
                      value={form.badge_text}
                      onChange={(e) => setForm({ ...form, badge_text: e.target.value })}
                      placeholder="留空保持干净原封面"
                    />
                  </label>
                </div>

                <div className="md-field">
                  <div className="md-row-between">
                    <span className="md-field-label">Nonoka 术语知识库主体（支持逗号填写多个，如：ルンルン, にじさんじ）</span>
                    <button
                      type="button"
                      className="md-btn text sm"
                      disabled={loadingKnowledge}
                      onClick={async () => {
                        setLoadingKnowledge(true);
                        try {
                          const res = await api.getNonokaKnowledge();
                          setKnowledgeEntries(res.entries || []);
                          onToast(
                            res.entries?.length
                              ? `已载入 ${res.entries.length} 个 Nonoka 知识库主体，点击即可添加`
                              : "当前 Nonoka 知识库暂无条目，可直接手动输入名称"
                          );
                        } catch (err) {
                          onToast(`载入知识库失败：${err instanceof Error ? err.message : String(err)}`);
                        } finally {
                          setLoadingKnowledge(false);
                        }
                      }}
                    >
                      {loadingKnowledge ? "载入中..." : "从 Nonoka 知识库点选"}
                    </button>
                  </div>
                  <input
                    className="md-input"
                    value={form.knowledge_subject}
                    onChange={(e) => setForm({ ...form, knowledge_subject: e.target.value })}
                    placeholder="选填，多个主题用逗号分隔，例如：ルンルン, にじさんじ"
                  />
                  {knowledgeEntries.length > 0 && (
                    <div className="md-row" style={{ flexWrap: "wrap", gap: 6, marginTop: 4 }}>
                      {knowledgeEntries.slice(0, 24).map((entry) => {
                        const existingList = form.knowledge_subject
                          .split(/[,，、;；\r\n]+/)
                          .map((s) => s.trim())
                          .filter(Boolean);
                        const selected = existingList.some(
                          (s) => s.toLowerCase() === entry.name.toLowerCase()
                        );
                        return (
                          <button
                            key={entry.id || entry.name}
                            type="button"
                            aria-pressed={selected}
                            className={`md-chip ${selected ? "selected" : ""}`}
                            style={{ height: 26, fontSize: 12 }}
                            onClick={() => {
                              const next = selected
                                ? existingList.filter((s) => s.toLowerCase() !== entry.name.toLowerCase())
                                : [...existingList, entry.name];
                              setForm({ ...form, knowledge_subject: next.join(", ") });
                            }}
                          >
                            {selected && <Icon name="check" size={12} />}
                            {entry.name}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                <div className="md-row">
                  <label className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">自动压制时长上限（分钟）</span>
                    <input
                      type="number"
                      min={1}
                      className="md-input tabular-nums"
                      value={form.max_auto_duration_min || ""}
                      onChange={(e) => setForm({ ...form, max_auto_duration_min: Number(e.target.value) })}
                      onBlur={() =>
                        setForm((prev) => ({
                          ...prev,
                          max_auto_duration_min: Math.max(1, Math.round(Number(prev.max_auto_duration_min) || 45)),
                        }))
                      }
                    />
                  </label>
                  <label className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">超长直播策略</span>
                    <select
                      className="md-select"
                      value={form.long_video_policy}
                      onChange={(e) =>
                        setForm({ ...form, long_video_policy: e.target.value as "subtitle_only" | "skip" | "full" })
                      }
                    >
                      <option value="subtitle_only">仅自动归档字幕</option>
                      <option value="skip">直接跳过不下载</option>
                      <option value="full">仍全自动压制</option>
                    </select>
                  </label>
                </div>

                <div
                  className="md-card outlined"
                  style={{ padding: 12, display: "flex", flexDirection: "column", gap: 10 }}
                >
                  <div style={{ fontWeight: 600, fontSize: 13.5 }}>追更内容过滤规则（可选）</div>
                  <div className="md-row-between" style={{ gap: 10 }}>
                    <div>
                      <div style={{ fontWeight: 500, fontSize: 13 }}>跳过 YouTube Shorts 短视频</div>
                      <div className="md-card-subtitle">自动跳过 #shorts 标签或 60 秒以内的短视频</div>
                    </div>
                    <MdSwitch
                      checked={form.skip_shorts}
                      label="跳过 YouTube Shorts 短视频"
                      onChange={() => setForm((prev) => ({ ...prev, skip_shorts: !prev.skip_shorts }))}
                    />
                  </div>
                  <label className="md-field">
                    <span className="md-field-label">最短自动收录时长（秒，0 表示不限）</span>
                    <input
                      type="number"
                      min={0}
                      max={86400}
                      className="md-input tabular-nums"
                      value={form.min_auto_duration_sec}
                      onChange={(e) =>
                        setForm({ ...form, min_auto_duration_sec: Math.max(0, Number(e.target.value) || 0) })
                      }
                      placeholder="例如 120 表示跳过 2 分钟以内的预告/短片"
                    />
                  </label>
                  <label className="md-field">
                    <span className="md-field-label">仅追更标题关键词（逗号分隔，留空不限）</span>
                    <input
                      className="md-input"
                      value={form.title_include_keywords}
                      onChange={(e) => setForm({ ...form, title_include_keywords: e.target.value })}
                      placeholder="例如：歌枠, 雑談, 朝雑（填写后仅收录标题含任一词的视频）"
                    />
                  </label>
                  <label className="md-field">
                    <span className="md-field-label">排除标题关键词（逗号分隔，命中则跳过）</span>
                    <input
                      className="md-input"
                      value={form.title_exclude_keywords}
                      onChange={(e) => setForm({ ...form, title_exclude_keywords: e.target.value })}
                      placeholder="例如：メン限, 告知, Shorts, メンバー限定"
                    />
                  </label>
                </div>

                <label className="md-field">
                  <span className="md-field-label">绑定 B 站发布模板（自动套用简介/标题前缀/分区/标签）</span>
                  <select
                    className="md-select"
                    value={form.publish_template_id ?? ""}
                    onChange={(e) => handleSelectTemplate(e.target.value)}
                  >
                    <option value="">跟随系统默认发布模板</option>
                    {templates.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.name} {t.is_default ? "(默认)" : ""}
                      </option>
                    ))}
                  </select>
                </label>

                <div className="md-row">
                  <label className="md-field" style={{ width: 170 }}>
                    <span className="md-field-label">B 站投稿分区</span>
                    <select
                      className="md-select"
                      value={form.bili_tid}
                      onChange={(e) => setForm({ ...form, bili_tid: Number(e.target.value) })}
                    >
                      {partitions.map((p) => (
                        <option key={p.tid} value={p.tid}>
                          {p.name} ({p.tid})
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="md-field" style={{ flex: 1 }}>
                    <span className="md-field-label">B 站默认标签（逗号分隔）</span>
                    <input
                      className="md-input"
                      value={form.bili_tags_text}
                      onChange={(e) => setForm({ ...form, bili_tags_text: e.target.value })}
                    />
                  </label>
                </div>

                <BilibiliSeasonField
                  label="B 站默认投稿合集（可选）"
                  emptyLabel="跟随模板 / 不加入合集"
                  seasons={seasons}
                  configured={seasonsConfigured}
                  loading={seasonsLoading}
                  error={seasonsError}
                  seasonId={form.bili_season_id}
                  sectionId={form.bili_section_id}
                  onChange={(sid, secId) =>
                    setForm((prev) => ({ ...prev, bili_season_id: sid, bili_section_id: secId }))
                  }
                  onRefresh={loadSeasons}
                />

                <div className="md-row-between">
                  <div>
                    <div style={{ fontWeight: 600 }}>该 VTB 视频永久保留</div>
                    <div className="md-card-subtitle">开启后磁盘自动回收不会删除该频道的大体积缓存</div>
                  </div>
                  <MdSwitch
                    checked={form.keep_forever}
                    label="该 VTB 视频永久保留"
                    onChange={() => setForm({ ...form, keep_forever: !form.keep_forever })}
                  />
                </div>

                <div className="md-row-between">
                  <div>
                    <div style={{ fontWeight: 600 }}>成品就绪后自动投稿至 B 站</div>
                    <div className="md-card-subtitle">
                      免人工审片，严格按所绑模板的缓冲模式（仅自己可见/定时发布）与转载规范自动上传
                    </div>
                  </div>
                  <MdSwitch
                    checked={form.auto_upload}
                    label="成品就绪后自动投稿至 B 站"
                    onChange={() => setForm({ ...form, auto_upload: !form.auto_upload })}
                  />
                </div>

                <div className="md-row-between">
                  <div>
                    <div style={{ fontWeight: 600 }}>已核验二创/搬运规范</div>
                    <div className="md-card-subtitle">确认目标 VTB/箱允许非营利 AI 熟肉搬运</div>
                  </div>
                  <MdSwitch
                    checked={form.allow_repost_confirmed}
                    label="已核验二创/搬运规范"
                    onChange={() =>
                      setForm({ ...form, allow_repost_confirmed: !form.allow_repost_confirmed })
                    }
                  />
                </div>

                {editingId != null && (
                  <div
                    className="md-card outlined"
                    style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}
                  >
                    <div style={{ fontWeight: 600 }}>多人联动声纹样本（WeSpeaker 256 维）</div>
                    <div className="md-card-subtitle">
                      上传 10–30 秒纯人声 WAV/MP3，联动时自动识别该 VTB 并套用应援色
                    </div>
                    <button
                      type="button"
                      className="md-btn tonal sm"
                      style={{ width: "fit-content" }}
                      disabled={uploadingVp}
                      onClick={() => vpFileInputRef.current?.click()}
                    >
                      <Icon name="upload" size={16} />
                      {uploadingVp ? "正在提取声纹..." : "上传人声样本"}
                    </button>
                    <input
                      ref={vpFileInputRef}
                      type="file"
                      accept=".wav,.mp3,.m4a,.flac,.ogg"
                      disabled={uploadingVp}
                      style={{ display: "none" }}
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        if (file) handleUploadVoiceprint(file);
                        e.target.value = "";
                      }}
                    />
                    {voiceprints.length === 0 ? (
                      <span className="md-card-subtitle">尚未录入声纹样本（联动默认使用副色）</span>
                    ) : (
                      voiceprints.map((vp) => (
                        <div key={vp.id} className="md-row-between" style={{ fontSize: 12 }}>
                          <span className="tabular-nums">
                            #{vp.id} · {vp.model_version} ({vp.dim}d)
                          </span>
                          <button
                            type="button"
                            className="md-btn text sm"
                            onClick={() => handleDeleteVoiceprint(vp.id)}
                          >
                            删除
                          </button>
                        </div>
                      ))
                    )}
                  </div>
                )}
              </div>
              <div className="md-side-sheet-footer">
                <button type="button" className="md-btn text" onClick={closeSheet}>
                  取消
                </button>
                <button className="md-btn filled" disabled={saving} onClick={handleSave}>
                  {saving ? "保存中..." : "保存档案"}
                </button>
              </div>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
