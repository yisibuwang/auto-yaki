import React, { useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api/client";
import type { VoiceprintRecord, Vtuber } from "../api/types";
import { Icon } from "../components/Icon";
import { oshiTonalStyle } from "../theme/color";

interface Props {
  vtubers: Vtuber[];
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
}

const EMPTY_FORM = {
  name: "",
  channel_id: "",
  channel_url: "",
  platform: "youtube",
  primary_color: "#FF7EB6",
  secondary_color: "#6B7280",
  knowledge_subject: "",
  badge_text: "AI熟肉",
  bili_tid: 21,
  bili_tags_text: "VTuber, AI熟肉",
  max_auto_duration_min: 45,
  long_video_policy: "subtitle_only" as "subtitle_only" | "skip" | "full",
  allow_repost_confirmed: true,
  keep_forever: false,
  enabled: true,
};

export const VtubersPage: React.FC<Props> = ({ vtubers, onRefresh, onToast }) => {
  const [sheetOpen, setSheetOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [voiceprints, setVoiceprints] = useState<VoiceprintRecord[]>([]);
  const [uploadingVp, setUploadingVp] = useState(false);

  const openCreate = () => {
    setEditingId(null);
    setForm(EMPTY_FORM);
    setVoiceprints([]);
    setSheetOpen(true);
  };

  const openEdit = (v: Vtuber) => {
    setEditingId(v.id);
    setForm({
      name: v.name,
      channel_id: v.channel_id,
      channel_url: v.channel_url,
      platform: v.platform,
      primary_color: v.primary_color,
      secondary_color: v.secondary_color,
      knowledge_subject: v.knowledge_subject,
      badge_text: v.badge_text,
      bili_tid: v.bili_tid,
      bili_tags_text: v.bili_tags.join(", "),
      max_auto_duration_min: Math.round(v.max_auto_duration_sec / 60),
      long_video_policy: v.long_video_policy,
      allow_repost_confirmed: v.allow_repost_confirmed,
      keep_forever: v.keep_forever,
      enabled: v.enabled,
    });
    setSheetOpen(true);
    api
      .listVoiceprints(v.id)
      .then(setVoiceprints)
      .catch(() => setVoiceprints([]));
  };

  const handleUploadVoiceprint = async (file: File) => {
    if (editingId == null) return;
    setUploadingVp(true);
    try {
      const buf = await file.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let binary = "";
      for (let i = 0; i < bytes.length; i += 1) {
        binary += String.fromCharCode(bytes[i]);
      }
      const b64 = window.btoa(binary);
      await api.enrollVoiceprint(editingId, { filename: file.name, content_base64: b64 });
      const latest = await api.listVoiceprints(editingId);
      setVoiceprints(latest);
      onToast("已提取 WeSpeaker 256 维声纹并入库");
    } catch (err) {
      onToast(`声纹入库失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUploadingVp(false);
    }
  };

  const handleDeleteVoiceprint = async (vpId: number) => {
    if (editingId == null) return;
    await api.deleteVoiceprint(vpId);
    setVoiceprints((prev) => prev.filter((item) => item.id !== vpId));
    onToast("已移除声纹样本");
  };

  const handleSave = async () => {
    if (!form.name.trim() || !form.channel_id.trim()) {
      onToast("请填写 VTB 名称和 YouTube Channel ID");
      return;
    }
    setSaving(true);
    try {
      const tags = form.bili_tags_text
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      const url =
        form.channel_url.trim() || `https://www.youtube.com/channel/${form.channel_id.trim()}`;
      if (editingId == null) {
        await api.createVtuber({
          name: form.name.trim(),
          channel_id: form.channel_id.trim(),
          channel_url: url,
          platform: "youtube",
          primary_color: form.primary_color,
          secondary_color: form.secondary_color,
          knowledge_subject: form.knowledge_subject.trim(),
          badge_text: form.badge_text.trim() || "AI熟肉",
          bili_tid: Number(form.bili_tid) || 21,
          bili_tags: tags,
          max_auto_duration_sec: Math.max(60, Math.round(form.max_auto_duration_min * 60)),
          long_video_policy: form.long_video_policy,
          allow_repost_confirmed: form.allow_repost_confirmed,
          keep_forever: form.keep_forever,
          enabled: form.enabled,
        });
        onToast(`已添加 VTB：${form.name}`);
      } else {
        await api.updateVtuber(editingId, {
          name: form.name.trim(),
          channel_url: url,
          primary_color: form.primary_color,
          secondary_color: form.secondary_color,
          knowledge_subject: form.knowledge_subject.trim(),
          badge_text: form.badge_text.trim() || "AI熟肉",
          bili_tid: Number(form.bili_tid) || 21,
          bili_tags: tags,
          max_auto_duration_sec: Math.max(60, Math.round(form.max_auto_duration_min * 60)),
          long_video_policy: form.long_video_policy,
          allow_repost_confirmed: form.allow_repost_confirmed,
          keep_forever: form.keep_forever,
          enabled: form.enabled,
        });
        onToast(`已更新档案：${form.name}`);
      }
      setSheetOpen(false);
      await onRefresh();
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const toggleEnabled = async (v: Vtuber) => {
    await api.updateVtuber(v.id, { enabled: !v.enabled });
    await onRefresh();
  };

  const removeVtb = async (v: Vtuber) => {
    if (!window.confirm(`确定删除 ${v.name} 的监控档案吗？（已下载视频记录会保留）`)) return;
    await api.deleteVtuber(v.id);
    onToast(`已删除 ${v.name}`);
    await onRefresh();
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between">
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>VTB 监控与应援色档案</h2>
          <p className="md-card-subtitle">
            配置 YouTube 频道、主/客场字幕应援色、Nonoka 知识库主题及长短视频分流策略。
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
            点击右上角「添加 VTB」绑定 YouTube 频道与专属应援色，系统将按计划自动追更。
          </p>
          <button className="md-btn tonal" onClick={openCreate}>
            <Icon name="add" size={18} />
            创建第一个 VTB 档案
          </button>
        </div>
      ) : (
        <div className="md-grid-3">
          {vtubers.map((v, idx) => {
            const accent = oshiTonalStyle(v.primary_color);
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
                  <div className="md-row">
                    <span
                      style={{
                        width: 36,
                        height: 36,
                        borderRadius: "50%",
                        background: v.primary_color,
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        color: "#fff",
                        fontWeight: 700,
                      }}
                    >
                      {v.name.slice(0, 1)}
                    </span>
                    <div>
                      <div style={{ fontWeight: 600, fontSize: 16 }}>{v.name}</div>
                      <div className="md-card-subtitle tabular-nums">{v.channel_id}</div>
                    </div>
                  </div>
                  <button
                    type="button"
                    className={`md-switch ${v.enabled ? "checked" : ""}`}
                    onClick={() => toggleEnabled(v)}
                    aria-label="启用监控"
                  />
                </div>

                <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                  <span
                    className="md-status-pill"
                    style={{
                      background: accent.backgroundColor,
                      color: accent.color,
                      border: `1px solid ${accent.borderColor}`,
                    }}
                  >
                    <Icon name="palette" size={14} />
                    主色 {v.primary_color}
                  </span>
                  <span className="md-status-pill neutral">角标：{v.badge_text}</span>
                  <span className="md-status-pill neutral">
                    分流 ≤ {Math.round(v.max_auto_duration_sec / 60)}m ({v.long_video_policy})
                  </span>
                  {v.keep_forever && (
                    <span className="md-status-pill primary">
                      <Icon name="lock" size={13} /> 永久保留
                    </span>
                  )}
                </div>

                <div className="md-row-between" style={{ marginTop: "auto", paddingTop: 6 }}>
                  <button className="md-btn tonal sm" onClick={() => openEdit(v)}>
                    编辑配置
                  </button>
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
          <div className="md-scrim" onClick={() => setSheetOpen(false)}>
            <div className="md-side-sheet" onClick={(e) => e.stopPropagation()}>
            <div className="md-side-sheet-header">
              <h3 style={{ margin: 0 }}>{editingId == null ? "添加 VTB 档案" : "编辑 VTB 档案"}</h3>
              <button className="md-icon-btn" onClick={() => setSheetOpen(false)}>
                <Icon name="close" />
              </button>
            </div>
            <div className="md-side-sheet-body">
              <label className="md-field">
                <span className="md-field-label">VTB 名称 *</span>
                <input
                  className="md-input"
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="例如：星街彗星"
                />
              </label>

              <label className="md-field">
                <span className="md-field-label">YouTube Channel ID *</span>
                <input
                  className="md-input"
                  disabled={editingId != null}
                  value={form.channel_id}
                  onChange={(e) => setForm({ ...form, channel_id: e.target.value })}
                  placeholder="UC5CwaMl1eIgY8h02uZw7u8A"
                />
              </label>

              <label className="md-field">
                <span className="md-field-label">频道链接（可选，留空自动拼接）</span>
                <input
                  className="md-input"
                  value={form.channel_url}
                  onChange={(e) => setForm({ ...form, channel_url: e.target.value })}
                  placeholder="https://www.youtube.com/channel/..."
                />
              </label>

              <div className="md-row">
                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">主说话人应援色</span>
                  <div className="md-row">
                    <input
                      type="color"
                      value={form.primary_color}
                      onChange={(e) => setForm({ ...form, primary_color: e.target.value.toUpperCase() })}
                      style={{ width: 44, height: 38, border: "none", background: "transparent", cursor: "pointer" }}
                    />
                    <input
                      className="md-input tabular-nums"
                      value={form.primary_color}
                      onChange={(e) => setForm({ ...form, primary_color: e.target.value })}
                    />
                  </div>
                </label>

                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">客串轨道副色</span>
                  <div className="md-row">
                    <input
                      type="color"
                      value={form.secondary_color}
                      onChange={(e) => setForm({ ...form, secondary_color: e.target.value.toUpperCase() })}
                      style={{ width: 44, height: 38, border: "none", background: "transparent", cursor: "pointer" }}
                    />
                    <input
                      className="md-input tabular-nums"
                      value={form.secondary_color}
                      onChange={(e) => setForm({ ...form, secondary_color: e.target.value })}
                    />
                  </div>
                </label>
              </div>

              <div className="md-row">
                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">封面角标文案</span>
                  <input
                    className="md-input"
                    value={form.badge_text}
                    onChange={(e) => setForm({ ...form, badge_text: e.target.value })}
                  />
                </label>
                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">Nonoka 术语知识库标签</span>
                  <input
                    className="md-input"
                    value={form.knowledge_subject}
                    onChange={(e) => setForm({ ...form, knowledge_subject: e.target.value })}
                    placeholder="选填，如 hololive"
                  />
                </label>
              </div>

              <div className="md-row">
                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">自动压制时长上限（分钟）</span>
                  <input
                    type="number"
                    min={1}
                    className="md-input tabular-nums"
                    value={form.max_auto_duration_min}
                    onChange={(e) => setForm({ ...form, max_auto_duration_min: Number(e.target.value) })}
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

              <div className="md-row">
                <label className="md-field" style={{ width: 120 }}>
                  <span className="md-field-label">B站分区 tid</span>
                  <input
                    type="number"
                    className="md-input tabular-nums"
                    value={form.bili_tid}
                    onChange={(e) => setForm({ ...form, bili_tid: Number(e.target.value) })}
                  />
                </label>
                <label className="md-field" style={{ flex: 1 }}>
                  <span className="md-field-label">B站默认标签（逗号分隔）</span>
                  <input
                    className="md-input"
                    value={form.bili_tags_text}
                    onChange={(e) => setForm({ ...form, bili_tags_text: e.target.value })}
                  />
                </label>
              </div>

              <div className="md-row-between">
                <div>
                  <div style={{ fontWeight: 600 }}>该 VTB 视频永久保留</div>
                  <div className="md-card-subtitle">开启后磁盘自动回收不会删除该频道的大体积缓存</div>
                </div>
                <button
                  type="button"
                  className={`md-switch ${form.keep_forever ? "checked" : ""}`}
                  onClick={() => setForm({ ...form, keep_forever: !form.keep_forever })}
                />
              </div>

              <div className="md-row-between">
                <div>
                  <div style={{ fontWeight: 600 }}>已核验二创/搬运规范</div>
                  <div className="md-card-subtitle">确认目标 VTB/箱允许非营利 AI 熟肉搬运</div>
                </div>
                <button
                  type="button"
                  className={`md-switch ${form.allow_repost_confirmed ? "checked" : ""}`}
                  onClick={() =>
                    setForm({ ...form, allow_repost_confirmed: !form.allow_repost_confirmed })
                  }
                />
              </div>

              {editingId != null && (
                <div
                  className="md-card outlined"
                  style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}
                >
                  <div className="md-row-between">
                    <div>
                      <div style={{ fontWeight: 600 }}>多人联动声纹样本（WeSpeaker 256 维）</div>
                      <div className="md-card-subtitle">
                        上传 10–30 秒纯人声 WAV/MP3，联动时自动识别该 VTB 并套用应援色
                      </div>
                    </div>
                  </div>
                  <label className="md-btn tonal sm" style={{ width: "fit-content" }}>
                    <Icon name="upload" size={16} />
                    {uploadingVp ? "正在提取声纹..." : "上传人声样本"}
                    <input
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
                  </label>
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
              <button className="md-btn text" onClick={() => setSheetOpen(false)}>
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
