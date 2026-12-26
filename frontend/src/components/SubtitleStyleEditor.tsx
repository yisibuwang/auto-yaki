import React, { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { SubtitleLaneStyle, SubtitlePreset, SubtitleStyleConfig } from "../api/types";
import { useDialog } from "./ConfirmDialog";
import { Icon } from "./Icon";
import { MdSlider } from "./MdSlider";
import { MdSwitch } from "./MdSwitch";

export const DEFAULT_ZH_LANE: SubtitleLaneStyle = {
  visible: true,
  font: "Noto Sans SC",
  fontsize: 62,
  spacing: 0,
  bold: true,
  italic: false,
  underline: false,
  strikeout: false,
  alignment: 2,
  margin_v: 36,
  margin_lr: 40,
  text_color_mode: "fixed",
  text_color: "#FFFFFF",
  outline_color_mode: "oshi",
  outline_color: "#181818",
  outline: 3.5,
  shadow: 1.2,
  shadow_alpha: 128,
  back_color: "#000000",
};

export const DEFAULT_JA_LANE: SubtitleLaneStyle = {
  visible: true,
  font: "Noto Sans JP",
  fontsize: 38,
  spacing: 0,
  bold: false,
  italic: false,
  underline: false,
  strikeout: false,
  alignment: 2,
  margin_v: 104,
  margin_lr: 40,
  text_color_mode: "fixed",
  text_color: "#FFFFFF",
  outline_color_mode: "oshi",
  outline_color: "#181818",
  outline: 2.4,
  shadow: 1.2,
  shadow_alpha: 128,
  back_color: "#000000",
};

function clampNum(val: unknown, fallback: number, min: number, max: number, round = false): number {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  const clamped = Math.max(min, Math.min(max, n));
  return round ? Math.round(clamped) : clamped;
}

function clampLaneStyle(raw: Partial<SubtitleLaneStyle> | undefined, base: SubtitleLaneStyle): SubtitleLaneStyle {
  const merged: SubtitleLaneStyle = { ...base, ...(raw || {}) };
  return {
    ...merged,
    fontsize: clampNum(merged.fontsize, base.fontsize, 12, 180, true),
    spacing: clampNum(merged.spacing, base.spacing, -10, 40, false),
    alignment: clampNum(merged.alignment, base.alignment, 1, 9, true),
    margin_v: clampNum(merged.margin_v, base.margin_v, 0, 600, true),
    margin_lr: clampNum(merged.margin_lr, base.margin_lr, 0, 400, true),
    outline: clampNum(merged.outline, base.outline, 0, 16, false),
    shadow: clampNum(merged.shadow, base.shadow, 0, 16, false),
    shadow_alpha: clampNum(merged.shadow_alpha, base.shadow_alpha, 0, 255, true),
  };
}

export function normalizeSubtitleStyle(raw: Record<string, unknown> | undefined): SubtitleStyleConfig {
  if (!raw || typeof raw !== "object") {
    return { zh: { ...DEFAULT_ZH_LANE }, ja: { ...DEFAULT_JA_LANE }, active_preset_id: null };
  }
  const activePresetId =
    typeof raw.active_preset_id === "number" && Number.isFinite(raw.active_preset_id)
      ? raw.active_preset_id
      : null;
  const hasGranular = Boolean(raw.zh && typeof raw.zh === "object");
  if (hasGranular) {
    return {
      zh: clampLaneStyle(raw.zh as Partial<SubtitleLaneStyle>, DEFAULT_ZH_LANE),
      ja: clampLaneStyle(raw.ja as Partial<SubtitleLaneStyle>, DEFAULT_JA_LANE),
      active_preset_id: activePresetId,
    };
  }
  // Upgrade legacy flat subtitle_style object smoothly
  const useOshiText = raw.color_mode === "primary";
  const showSource = raw.show_source_lane !== false;
  return {
    zh: {
      ...DEFAULT_ZH_LANE,
      text_color_mode: useOshiText ? "oshi" : "fixed",
      outline_color_mode: useOshiText ? "fixed" : "oshi",
    },
    ja: {
      ...DEFAULT_JA_LANE,
      visible: showSource,
      text_color_mode: useOshiText ? "oshi" : "fixed",
      outline_color_mode: useOshiText ? "fixed" : "oshi",
    },
    active_preset_id: activePresetId,
  };
}

interface Props {
  value: SubtitleStyleConfig;
  onChange: (next: SubtitleStyleConfig) => void;
  onCommitStyle?: (next: SubtitleStyleConfig) => Promise<void>;
  onToast: (msg: string) => void;
}

const PREVIEW_OSHI_COLORS = [
  { name: "樱粉", hex: "#FF7EB6" },
  { name: "星蓝", hex: "#38BDF8" },
  { name: "紫罗兰", hex: "#A78BFA" },
  { name: "薄荷绿", hex: "#34D399" },
  { name: "暖橘", hex: "#FB923C" },
];

type HAlign = "left" | "center" | "right";
type VAlign = "top" | "middle" | "bottom";

function splitAlignment(align: number): { h: HAlign; v: VAlign } {
  const a = Math.max(1, Math.min(9, Math.round(align || 2)));
  const h: HAlign = a % 3 === 1 ? "left" : a % 3 === 2 ? "center" : "right";
  const v: VAlign = a >= 7 ? "top" : a >= 4 ? "middle" : "bottom";
  return { h, v };
}

function combineAlignment(h: HAlign, v: VAlign): number {
  const base = v === "bottom" ? 0 : v === "middle" ? 3 : 6;
  const col = h === "left" ? 1 : h === "center" ? 2 : 3;
  return base + col;
}

function hexToRgba(hex: string, alpha01: number): string {
  const clean = hex.replace("#", "");
  if (clean.length !== 6) return `rgba(0,0,0,${alpha01})`;
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  return `rgba(${r},${g},${b},${alpha01.toFixed(2)})`;
}

function buildPreviewStyle(lane: SubtitleLaneStyle, oshiHex: string, scale: number): React.CSSProperties {
  const { h, v } = splitAlignment(lane.alignment);
  const textColor = lane.text_color_mode === "oshi" ? oshiHex : lane.text_color;
  const outlineColor = lane.outline_color_mode === "oshi" ? oshiHex : lane.outline_color;
  const outPx = Math.max(0, lane.outline * scale);
  const shPx = Math.max(0, lane.shadow * scale);
  const shAlpha = Math.max(0, Math.min(1, 1 - lane.shadow_alpha / 255));

  // Crisp CSS text-shadow ring approximating libass outline + drop shadow
  const shadows: string[] = [];
  if (outPx > 0.1) {
    const o = outPx.toFixed(2);
    const d = (outPx * 0.72).toFixed(2);
    shadows.push(
      `${o}px 0 0 ${outlineColor}`,
      `-${o}px 0 0 ${outlineColor}`,
      `0 ${o}px 0 ${outlineColor}`,
      `0 -${o}px 0 ${outlineColor}`,
      `${d}px ${d}px 0 ${outlineColor}`,
      `-${d}px ${d}px 0 ${outlineColor}`,
      `${d}px -${d}px 0 ${outlineColor}`,
      `-${d}px -${d}px 0 ${outlineColor}`
    );
  }
  if (shPx > 0.1 && shAlpha > 0.02) {
    shadows.push(
      `${(shPx + outPx * 0.5).toFixed(2)}px ${(shPx + outPx * 0.5).toFixed(2)}px ${(shPx * 0.8).toFixed(2)}px ${hexToRgba(
        lane.back_color,
        shAlpha
      )}`
    );
  }

  const decorations: string[] = [];
  if (lane.underline) decorations.push("underline");
  if (lane.strikeout) decorations.push("line-through");

  const marginVPct = (lane.margin_v / 1080) * 100;
  const marginLRPct = (lane.margin_lr / 1920) * 100;

  const posStyle: React.CSSProperties = {
    position: "absolute",
    left: `${marginLRPct}%`,
    right: `${marginLRPct}%`,
    textAlign: h,
    pointerEvents: "none",
  };
  if (v === "bottom") {
    posStyle.bottom = `${marginVPct}%`;
  } else if (v === "top") {
    posStyle.top = `${marginVPct}%`;
  } else {
    posStyle.top = "50%";
    posStyle.transform = "translateY(-50%)";
  }

  return {
    ...posStyle,
    fontFamily: `"${lane.font}", "Noto Sans SC", "Microsoft YaHei", sans-serif`,
    fontSize: `${Math.max(10, lane.fontsize * scale)}px`,
    letterSpacing: `${((Number.isFinite(lane.spacing) ? lane.spacing : 0) * scale).toFixed(2)}px`,
    fontWeight: lane.bold ? 700 : 400,
    fontStyle: lane.italic ? "italic" : "normal",
    textDecoration: decorations.length > 0 ? decorations.join(" ") : "none",
    color: textColor,
    textShadow: shadows.join(", "),
    lineHeight: 1.25,
    whiteSpace: "pre-wrap",
    wordBreak: "break-word",
  };
}

export const SubtitleStyleEditor: React.FC<Props> = ({ value, onChange, onCommitStyle, onToast }) => {
  const [activeLane, setActiveLane] = useState<"zh" | "ja">("zh");
  const [fonts, setFonts] = useState<string[]>([]);
  const [presets, setPresets] = useState<SubtitlePreset[]>([]);
  const dialog = useDialog();
  const [selectedPresetId, setSelectedPresetId] = useState<string>(
    value.active_preset_id ? String(value.active_preset_id) : ""
  );
  const [savingPreset, setSavingPreset] = useState(false);
  const [previewOshi, setPreviewOshi] = useState(PREVIEW_OSHI_COLORS[0].hex);
  const previewBoxRef = useRef<HTMLDivElement | null>(null);
  const [previewWidth, setPreviewWidth] = useState(556);
  const [spacingDraft, setSpacingDraft] = useState<string>(String(value.zh.spacing ?? 0));

  useEffect(() => {
    const el = previewBoxRef.current;
    if (!el) return;
    const update = () => {
      const w = el.getBoundingClientRect().width;
      if (w > 40) setPreviewWidth(w);
    };
    update();
    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver(update);
      ro.observe(el);
      return () => ro.disconnect();
    }
    return undefined;
  }, []);

  const loadPresets = async (preferredId?: number | null): Promise<SubtitlePreset[]> => {
    try {
      const list = await api.listSubtitlePresets();
      setPresets(list);
      const targetId = preferredId ?? value.active_preset_id ?? (selectedPresetId ? Number(selectedPresetId) : null);
      if (targetId && list.some((p) => p.id === targetId)) {
        setSelectedPresetId(String(targetId));
      } else if (list.length > 0) {
        const def = list.find((p) => p.is_default) || list[0];
        setSelectedPresetId(String(def.id));
      }
      return list;
    } catch {
      return [];
    }
  };

  useEffect(() => {
    api
      .getSystemFonts()
      .then(setFonts)
      .catch(() => {});
    loadPresets(value.active_preset_id);
  }, []);

  // Sync dropdown selection when persisted `active_preset_id` arrives from async `api.getSettings()`
  useEffect(() => {
    if (value.active_preset_id && presets.some((p) => p.id === value.active_preset_id)) {
      setSelectedPresetId(String(value.active_preset_id));
    }
  }, [value.active_preset_id, presets]);

  const lane = value[activeLane];
  const { h, v } = splitAlignment(lane.alignment);

  useEffect(() => {
    setSpacingDraft(String(Number.isFinite(lane.spacing) ? lane.spacing : 0));
  }, [activeLane, lane.spacing]);

  const updateLane = (patch: Partial<SubtitleLaneStyle>) => {
    onChange({
      ...value,
      [activeLane]: { ...lane, ...patch },
    });
  };

  const handleSelectPreset = async (rawId: string) => {
    setSelectedPresetId(rawId);
    const found = presets.find((p) => String(p.id) === rawId);
    if (!found) return;
    const loaded: SubtitleStyleConfig = {
      ...normalizeSubtitleStyle(found.style as unknown as Record<string, unknown>),
      active_preset_id: found.id,
    };
    onChange(loaded);
    if (onCommitStyle) {
      try {
        await onCommitStyle(loaded);
        onToast(`已载入并启用字幕样式模板：${found.name}`);
      } catch (err) {
        onToast(`启用模板失败：${err instanceof Error ? err.message : String(err)}`);
      }
    } else {
      onToast(`已载入字幕样式模板：${found.name}`);
    }
  };

  const handleUpdateCurrentPreset = async () => {
    const id = Number(selectedPresetId);
    if (!id) return;
    setSavingPreset(true);
    try {
      const clamped = normalizeSubtitleStyle(value as unknown as Record<string, unknown>);
      const styleToPersist: SubtitleStyleConfig = {
        zh: clamped.zh,
        ja: clamped.ja,
        show_source_lane: clamped.ja.visible,
        active_preset_id: id,
      };
      const updated = await api.updateSubtitlePreset(id, { style: styleToPersist });
      const freshList = await loadPresets(id);
      onChange(styleToPersist);
      if (onCommitStyle) {
        await onCommitStyle(styleToPersist);
      }
      const found = freshList.find((p) => p.id === id) || updated;
      onToast(`已覆盖保存并立即应用样式模板：${found?.name || id}`);
    } catch (err) {
      onToast(`保存模板失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingPreset(false);
    }
  };

  const handleSaveAsNewPreset = async () => {
    const name = await dialog.prompt({
      title: "另存为字幕样式模板",
      message: "请输入新字幕样式模板名称：",
      defaultValue: "我的专属字幕样式",
      placeholder: "例如：杂谈双语描边",
      confirmLabel: "保存模板",
      icon: "subtitles",
    });
    if (!name || !name.trim()) return;
    setSavingPreset(true);
    try {
      const clamped = normalizeSubtitleStyle(value as unknown as Record<string, unknown>);
      const created = await api.createSubtitlePreset({
        name: name.trim(),
        style: { zh: clamped.zh, ja: clamped.ja, show_source_lane: clamped.ja.visible },
      });
      const styleToPersist: SubtitleStyleConfig = {
        zh: clamped.zh,
        ja: clamped.ja,
        show_source_lane: clamped.ja.visible,
        active_preset_id: created.id,
      };
      await loadPresets(created.id);
      setSelectedPresetId(String(created.id));
      onChange(styleToPersist);
      if (onCommitStyle) {
        await onCommitStyle(styleToPersist);
      }
      onToast(`已另存并应用样式模板：${created.name}`);
    } catch (err) {
      onToast(`另存模板失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingPreset(false);
    }
  };

  const handleDeletePreset = async () => {
    const id = Number(selectedPresetId);
    if (!id) return;
    const found = presets.find((p) => p.id === id);
    if (presets.length <= 1) {
      onToast("至少需保留一套默认字幕样式模板");
      return;
    }
    const ok = await dialog.confirm({
      title: "删除字幕样式模板",
      message: `确定删除字幕样式模板「${found?.name || id}」吗？`,
      confirmLabel: "删除模板",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    try {
      await api.deleteSubtitlePreset(id);
      setSelectedPresetId("");
      const remaining = await loadPresets(null);
      if (remaining.length > 0 && onCommitStyle) {
        const fallback = remaining.find((p) => p.is_default) || remaining[0];
        const nextStyle: SubtitleStyleConfig = {
          ...normalizeSubtitleStyle(fallback.style as unknown as Record<string, unknown>),
          active_preset_id: fallback.id,
        };
        onChange(nextStyle);
        await onCommitStyle(nextStyle);
      }
      onToast("已删除字幕样式模板");
    } catch (err) {
      onToast(`删除模板失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleSwapVerticalMargins = () => {
    onChange({
      ...value,
      zh: { ...value.zh, margin_v: value.ja.margin_v },
      ja: { ...value.ja, margin_v: value.zh.margin_v },
    });
    onToast("已互换译文与原文的上下位置");
  };

  // Scale relative to 1920x1080 PlayRes based on live measured preview box width
  const previewScale = Math.max(0.14, previewWidth / 1920);
  const safeHex = (raw: string, fallback: string) => (/^#[0-9A-Fa-f]{6}$/.test(raw) ? raw : fallback);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* Top Bar: Style Template Selector + Original / Translation Segmented Switch (Figure 1) */}
      <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
        <div className="md-row" style={{ flexWrap: "wrap", gap: 8, flex: 1 }}>
          <span className="md-field-label" style={{ whiteSpace: "nowrap" }}>
            样式模板
          </span>
          <select
            className="md-select"
            style={{ minWidth: 190, width: "auto" }}
            value={selectedPresetId}
            onChange={(e) => handleSelectPreset(e.target.value)}
          >
            {presets.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name} {p.is_default ? "(默认)" : ""}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="md-btn tonal sm"
            disabled={savingPreset || !selectedPresetId}
            onClick={handleUpdateCurrentPreset}
            title="将当前参数写回选中的模板"
          >
            更新模板
          </button>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={savingPreset}
            onClick={handleSaveAsNewPreset}
          >
            + 另存为模板
          </button>
          {presets.length > 1 && (
            <button
              type="button"
              className="md-icon-btn"
              onClick={handleDeletePreset}
              title="删除当前模板"
            >
              <Icon name="delete" size={16} />
            </button>
          )}
        </div>

        <div className="md-btn-group" role="group" aria-label="编辑字幕轨道">
          <button
            type="button"
            aria-pressed={activeLane === "ja"}
            className={`md-btn-group-item ${activeLane === "ja" ? "active" : ""}`}
            onClick={() => setActiveLane("ja")}
          >
            原文 {!value.ja.visible && "（已隐藏）"}
          </button>
          <button
            type="button"
            aria-pressed={activeLane === "zh"}
            className={`md-btn-group-item ${activeLane === "zh" ? "active" : ""}`}
            onClick={() => setActiveLane("zh")}
          >
            译文 {!value.zh.visible && "（已隐藏）"}
          </button>
        </div>
      </div>

      {/* Main 2-column Layout: Left = Live 16:9 Preview + Quick Display Toggles, Right = Fine Controls */}
      <div className="md-grid-2" style={{ alignItems: "start" }}>
        {/* Left: Live 16:9 Stage Preview */}
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div
            ref={previewBoxRef}
            style={{
              position: "relative",
              width: "100%",
              aspectRatio: "16 / 9",
              borderRadius: 16,
              overflow: "hidden",
              background:
                "radial-gradient(circle at 30% 25%, #2a3352 0%, #151929 58%, #0c0e17 100%)",
              border: "1px solid var(--md-sys-color-outline-variant)",
              boxShadow: "var(--md-sys-elevation-1)",
            }}
          >
            {/* Subtle safe-area frame */}
            <div
              style={{
                position: "absolute",
                inset: "5%",
                border: "1px dashed rgba(255,255,255,0.12)",
                borderRadius: 6,
                pointerEvents: "none",
              }}
            />
            <span
              style={{
                position: "absolute",
                top: 10,
                left: 12,
                fontSize: 11,
                color: "rgba(255,255,255,0.55)",
                pointerEvents: "none",
              }}
            >
              16:9 实时预览（1920×1080 比例）
            </span>

            {value.ja.visible && (
              <div style={buildPreviewStyle(value.ja, previewOshi, previewScale)}>
                こんばんは！今日も一緒に歌おうね！
              </div>
            )}
            {value.zh.visible && (
              <div style={buildPreviewStyle(value.zh, previewOshi, previewScale)}>
                晚上好呀！今天也一起唱歌吧！
              </div>
            )}
            {!value.zh.visible && !value.ja.visible && (
              <div
                style={{
                  position: "absolute",
                  inset: 0,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  color: "rgba(255,255,255,0.5)",
                  fontSize: 13,
                }}
              >
                当前已隐藏全部字幕轨道
              </div>
            )}
          </div>

          {/* Preview Oshi Color Swatches + Bilateral Visibility Toggles */}
          <div className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 12 }}>
            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
              <span className="md-field-label">预览应援色效果</span>
              <div className="md-row" style={{ gap: 8 }}>
                {PREVIEW_OSHI_COLORS.map((c) => (
                  <button
                    key={c.hex}
                    type="button"
                    title={`${c.name} (${c.hex})`}
                    onClick={() => setPreviewOshi(c.hex)}
                    style={{
                      width: 22,
                      height: 22,
                      borderRadius: "50%",
                      border:
                        previewOshi === c.hex
                          ? "2px solid var(--md-sys-color-on-surface)"
                          : "1px solid rgba(255,255,255,0.25)",
                      background: c.hex,
                      cursor: "pointer",
                      padding: 0,
                    }}
                  />
                ))}
              </div>
            </div>

            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))",
                gap: 10,
              }}
            >
              <div
                className="md-row-between"
                style={{
                  padding: "10px 12px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                }}
              >
                <div>
                  <div style={{ fontWeight: 600, fontSize: 13 }}>显示译文（中文）</div>
                  <div className="md-card-subtitle">控制译文轨道压制开关</div>
                </div>
                <MdSwitch
                  checked={value.zh.visible}
                  label="显示译文（中文）"
                  onChange={() => onChange({ ...value, zh: { ...value.zh, visible: !value.zh.visible } })}
                />
              </div>

              <div
                className="md-row-between"
                style={{
                  padding: "10px 12px",
                  borderRadius: "var(--md-sys-shape-md)",
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                }}
              >
                <div>
                  <div style={{ fontWeight: 600, fontSize: 13 }}>显示原文（外文）</div>
                  <div className="md-card-subtitle">关闭则仅压制单语译文</div>
                </div>
                <MdSwitch
                  checked={value.ja.visible}
                  label="显示原文（外文）"
                  onChange={() => onChange({ ...value, ja: { ...value.ja, visible: !value.ja.visible } })}
                />
              </div>
            </div>

            <div className="md-row-between" style={{ paddingTop: 4 }}>
              <span className="md-card-subtitle">可自由微调译文/原文各自高度，或一键对调上下顺序</span>
              <button type="button" className="md-btn text sm" onClick={handleSwapVerticalMargins}>
                互换上下位置
              </button>
            </div>
          </div>
        </div>

        {/* Right: Figure-1 Style Inspector for Active Lane */}
        <div className="md-card" style={{ padding: 16, display: "flex", flexDirection: "column", gap: 14 }}>
          <div className="md-row-between">
            <strong style={{ fontSize: 14 }}>
              当前编辑：{activeLane === "zh" ? "译文（中文）轨道" : "原文（源语言）轨道"}
            </strong>
            <span className="md-status-pill neutral">
              {lane.visible ? "显示中" : "已隐藏"}
            </span>
          </div>

          {/* 基础：字体、字号、字间距、字形、对齐方式 */}
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="md-field-label" style={{ fontWeight: 700, color: "var(--md-sys-color-on-surface)" }}>
              基础
            </div>

            <label className="md-field">
              <span className="md-field-label">字体（可下拉选择本机已安装字体或手动输入）</span>
              <input
                className="md-input"
                list="auto-yaki-system-fonts"
                value={lane.font}
                onChange={(e) => updateLane({ font: e.target.value })}
                placeholder="如 方正准圆_GBK / Noto Sans SC / Microsoft YaHei"
              />
              <datalist id="auto-yaki-system-fonts">
                {fonts.map((f) => (
                  <option key={f} value={f} />
                ))}
              </datalist>
            </label>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                字号
              </span>
              <MdSlider
                min={20}
                max={120}
                step={1}
                label="字幕字号"
                style={{ flex: 1 }}
                value={lane.fontsize}
                onChange={(val) => updateLane({ fontsize: val })}
              />
              <input
                type="number"
                min={12}
                max={180}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={lane.fontsize || ""}
                onChange={(e) => updateLane({ fontsize: Number(e.target.value) })}
                onBlur={() => updateLane({ fontsize: Math.max(12, Math.min(180, Math.round(Number(lane.fontsize) || 40))) })}
              />
            </div>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                字间距
              </span>
              <MdSlider
                min={-4}
                max={20}
                step={0.5}
                label="字幕字间距"
                style={{ flex: 1 }}
                value={Number.isFinite(lane.spacing) ? lane.spacing : 0}
                onChange={(val) => {
                  setSpacingDraft(String(val));
                  updateLane({ spacing: val });
                }}
              />
              <input
                type="number"
                min={-10}
                max={40}
                step={0.5}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={spacingDraft}
                onChange={(e) => {
                  const raw = e.target.value;
                  setSpacingDraft(raw);
                  if (raw === "" || raw === "-" || raw === "." || raw === "-.") return;
                  const n = Number(raw);
                  if (Number.isFinite(n)) updateLane({ spacing: n });
                }}
                onBlur={() => {
                  const n = Number(spacingDraft);
                  const clamped = Number.isFinite(n) ? Math.max(-10, Math.min(40, n)) : 0;
                  setSpacingDraft(String(clamped));
                  updateLane({ spacing: clamped });
                }}
              />
            </div>

            {/* 字形 B I U S */}
            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                字形
              </span>
              <div className="md-row" style={{ gap: 6 }}>
                <button
                  type="button"
                  className={`md-btn sm ${lane.bold ? "filled" : "outlined"}`}
                  style={{ minWidth: 38, padding: "0 10px", fontWeight: 800 }}
                  onClick={() => updateLane({ bold: !lane.bold })}
                  title="粗体"
                >
                  B
                </button>
                <button
                  type="button"
                  className={`md-btn sm ${lane.italic ? "filled" : "outlined"}`}
                  style={{ minWidth: 38, padding: "0 10px", fontStyle: "italic" }}
                  onClick={() => updateLane({ italic: !lane.italic })}
                  title="斜体"
                >
                  I
                </button>
                <button
                  type="button"
                  className={`md-btn sm ${lane.underline ? "filled" : "outlined"}`}
                  style={{ minWidth: 38, padding: "0 10px", textDecoration: "underline" }}
                  onClick={() => updateLane({ underline: !lane.underline })}
                  title="下划线"
                >
                  U
                </button>
                <button
                  type="button"
                  className={`md-btn sm ${lane.strikeout ? "filled" : "outlined"}`}
                  style={{ minWidth: 38, padding: "0 10px", textDecoration: "line-through" }}
                  onClick={() => updateLane({ strikeout: !lane.strikeout })}
                  title="删除线"
                >
                  S
                </button>
              </div>
            </div>

            {/* 对齐方式（水平 3 档 + 垂直 3 档，对应 ASS 1-9 九宫格） */}
            <div className="md-row" style={{ gap: 10, flexWrap: "wrap" }}>
              <span className="md-field-label" style={{ width: 58 }}>
                对齐方式
              </span>
              <div className="md-btn-group sm" role="group" aria-label="水平对齐">
                {(
                  [
                    { id: "left", label: "左" },
                    { id: "center", label: "中" },
                    { id: "right", label: "右" },
                  ] as const
                ).map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    aria-pressed={h === item.id}
                    className={`md-btn-group-item ${h === item.id ? "active" : ""}`}
                    onClick={() => updateLane({ alignment: combineAlignment(item.id, v) })}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
              <div className="md-btn-group sm" role="group" aria-label="垂直对齐">
                {(
                  [
                    { id: "top", label: "顶" },
                    { id: "middle", label: "中" },
                    { id: "bottom", label: "底" },
                  ] as const
                ).map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    aria-pressed={v === item.id}
                    className={`md-btn-group-item ${v === item.id ? "active" : ""}`}
                    onClick={() => updateLane({ alignment: combineAlignment(h, item.id) })}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            </div>

            {/* 字幕位置边距 */}
            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                垂直边距
              </span>
              <MdSlider
                min={0}
                max={420}
                step={2}
                label="垂直边距"
                style={{ flex: 1 }}
                value={lane.margin_v}
                onChange={(val) => updateLane({ margin_v: val })}
              />
              <input
                type="number"
                min={0}
                max={600}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={lane.margin_v}
                onChange={(e) => updateLane({ margin_v: Math.max(0, Math.min(600, Number(e.target.value) || 0)) })}
              />
            </div>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                左右边距
              </span>
              <MdSlider
                min={0}
                max={300}
                step={2}
                label="左右边距"
                style={{ flex: 1 }}
                value={lane.margin_lr}
                onChange={(val) => updateLane({ margin_lr: val })}
              />
              <input
                type="number"
                min={0}
                max={400}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={lane.margin_lr}
                onChange={(e) => updateLane({ margin_lr: Math.max(0, Math.min(400, Number(e.target.value) || 0)) })}
              />
            </div>
          </div>

          <hr style={{ border: "none", borderTop: "1px solid var(--md-sys-color-outline-variant)", margin: 0 }} />

          {/* 颜色 & 描边与阴影 */}
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="md-field-label" style={{ fontWeight: 700, color: "var(--md-sys-color-on-surface)" }}>
              颜色与描边
            </div>

            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
              <span className="md-field-label">文字颜色</span>
              <div className="md-row" style={{ gap: 8 }}>
                <div className="md-btn-group sm" role="group" aria-label="文字颜色模式">
                  <button
                    type="button"
                    aria-pressed={lane.text_color_mode === "fixed"}
                    className={`md-btn-group-item ${lane.text_color_mode === "fixed" ? "active" : ""}`}
                    onClick={() => updateLane({ text_color_mode: "fixed" })}
                  >
                    固定色
                  </button>
                  <button
                    type="button"
                    aria-pressed={lane.text_color_mode === "oshi"}
                    className={`md-btn-group-item ${lane.text_color_mode === "oshi" ? "active" : ""}`}
                    onClick={() => updateLane({ text_color_mode: "oshi" })}
                  >
                    跟随应援色
                  </button>
                </div>
                {lane.text_color_mode === "fixed" && (
                  <input
                    type="color"
                    aria-label="文字固定色"
                    value={safeHex(lane.text_color, "#FFFFFF")}
                    onChange={(e) => updateLane({ text_color: e.target.value.toUpperCase() })}
                    style={{ width: 34, height: 30, border: "none", background: "transparent", cursor: "pointer" }}
                  />
                )}
              </div>
            </div>

            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
              <span className="md-field-label">描边颜色</span>
              <div className="md-row" style={{ gap: 8 }}>
                <div className="md-btn-group sm" role="group" aria-label="描边颜色模式">
                  <button
                    type="button"
                    aria-pressed={lane.outline_color_mode === "oshi"}
                    className={`md-btn-group-item ${lane.outline_color_mode === "oshi" ? "active" : ""}`}
                    onClick={() => updateLane({ outline_color_mode: "oshi" })}
                  >
                    跟随应援色
                  </button>
                  <button
                    type="button"
                    aria-pressed={lane.outline_color_mode === "fixed"}
                    className={`md-btn-group-item ${lane.outline_color_mode === "fixed" ? "active" : ""}`}
                    onClick={() => updateLane({ outline_color_mode: "fixed" })}
                  >
                    固定色
                  </button>
                </div>
                {lane.outline_color_mode === "fixed" && (
                  <input
                    type="color"
                    aria-label="描边固定色"
                    value={safeHex(lane.outline_color, "#181818")}
                    onChange={(e) => updateLane({ outline_color: e.target.value.toUpperCase() })}
                    style={{ width: 34, height: 30, border: "none", background: "transparent", cursor: "pointer" }}
                  />
                )}
              </div>
            </div>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                描边粗细
              </span>
              <MdSlider
                min={0}
                max={10}
                step={0.5}
                label="描边粗细"
                style={{ flex: 1 }}
                value={lane.outline}
                onChange={(val) => updateLane({ outline: val })}
              />
              <input
                type="number"
                min={0}
                max={16}
                step={0.5}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={lane.outline}
                onChange={(e) => updateLane({ outline: Math.max(0, Math.min(16, Number(e.target.value) || 0)) })}
              />
            </div>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                阴影深度
              </span>
              <MdSlider
                min={0}
                max={8}
                step={0.2}
                label="阴影深度"
                style={{ flex: 1 }}
                value={lane.shadow}
                onChange={(val) => updateLane({ shadow: val })}
              />
              <input
                type="number"
                min={0}
                max={16}
                step={0.2}
                className="md-input tabular-nums"
                style={{ width: 72, padding: "6px 10px" }}
                value={lane.shadow}
                onChange={(e) => updateLane({ shadow: Math.max(0, Math.min(16, Number(e.target.value) || 0)) })}
              />
            </div>

            <div className="md-row" style={{ gap: 10 }}>
              <span className="md-field-label" style={{ width: 58 }}>
                阴影颜色
              </span>
              <input
                type="color"
                aria-label="阴影颜色"
                value={safeHex(lane.back_color, "#000000")}
                onChange={(e) => updateLane({ back_color: e.target.value.toUpperCase() })}
                style={{ width: 34, height: 30, border: "none", background: "transparent", cursor: "pointer" }}
              />
              <span className="md-field-label" style={{ marginLeft: 4 }}>
                不透明度
              </span>
              <MdSlider
                min={0}
                max={100}
                step={5}
                label="阴影不透明度"
                style={{ flex: 1 }}
                value={Math.round(((255 - lane.shadow_alpha) / 255) * 100)}
                onChange={(pct) => {
                  updateLane({ shadow_alpha: Math.round(((100 - pct) / 100) * 255) });
                }}
              />
              <span className="md-card-subtitle tabular-nums" style={{ width: 42, textAlign: "right" }}>
                {Math.round(((255 - lane.shadow_alpha) / 255) * 100)}%
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
