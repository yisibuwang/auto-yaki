import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { RenderEstimateResult, SubtitleStyleConfig, VideoRecord } from "../api/types";
import { Icon } from "../components/Icon";
import { MdSlider } from "../components/MdSlider";
import { MdSwitch } from "../components/MdSwitch";
import {
  DEFAULT_JA_LANE,
  DEFAULT_ZH_LANE,
  normalizeSubtitleStyle,
  SubtitleStyleEditor,
} from "../components/SubtitleStyleEditor";
import { formatBytes, formatDuration } from "../theme/color";

interface Props {
  videos: VideoRecord[];
  onRefreshSystem: () => Promise<void>;
  onToast: (msg: string) => void;
}

const CRF_PRESETS = [
  { val: 18, label: "18 高清" },
  { val: 21, label: "21 均衡" },
  { val: 24, label: "24 省流" },
  { val: 26, label: "26 轻量" },
  { val: 28, label: "28 高压" },
];

const BITRATE_CAP_PRESETS = [
  { val: 0, label: "不限" },
  { val: 2500, label: "2.5 Mbps" },
  { val: 4000, label: "4 Mbps" },
  { val: 6000, label: "6 Mbps" },
  { val: 8000, label: "8 Mbps" },
];

const DURATION_PRESETS = [
  { min: 10, label: "10 分钟切片" },
  { min: 30, label: "30 分钟歌回" },
  { min: 60, label: "60 分钟杂谈" },
  { min: 90, label: "90 分钟长播" },
];

export const SubtitleRenderPage: React.FC<Props> = ({ videos, onRefreshSystem, onToast }) => {
  // 1. FFmpeg hard-subtitle render parameters
  const [preferNvenc, setPreferNvenc] = useState(true);
  const [renderCrf, setRenderCrf] = useState(21);
  const [renderPreset, setRenderPreset] = useState("medium");
  const [renderScaleHeight, setRenderScaleHeight] = useState(0);
  const [audioBitrate, setAudioBitrate] = useState("192k");
  const [maxBitrateKbps, setMaxBitrateKbps] = useState(0);

  // 2. Subtitle style config (synced with active preset)
  const [subtitleStyle, setSubtitleStyle] = useState<SubtitleStyleConfig>({
    zh: { ...DEFAULT_ZH_LANE },
    ja: { ...DEFAULT_JA_LANE },
    active_preset_id: null,
  });
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  // 3. Output size estimator inputs
  const [refVideoId, setRefVideoId] = useState<string>("");
  const [estMinutes, setEstMinutes] = useState(60);
  const [estSourceHeight, setEstSourceHeight] = useState(1080);
  const [estFps, setEstFps] = useState(30);
  const [estComplexity, setEstComplexity] = useState<"low" | "medium" | "high">("medium");
  const [estimate, setEstimate] = useState<RenderEstimateResult | null>(null);

  useEffect(() => {
    api
      .getSettings()
      .then((s) => {
        const rn = (s.render as Record<string, unknown>) || {};
        const st = (s.subtitle_style as Record<string, unknown>) || {};
        setPreferNvenc(rn.prefer_nvenc !== false);
        setRenderCrf(Number(rn.crf) || 21);
        setRenderPreset(String(rn.preset || "medium"));
        setRenderScaleHeight(Number(rn.scale_height) || 0);
        setAudioBitrate(String(rn.audio_bitrate || "192k"));
        setMaxBitrateKbps(Math.max(0, Number(rn.max_bitrate_kbps) || 0));
        setSubtitleStyle(normalizeSubtitleStyle(st));
        setLoaded(true);
      })
      .catch(() => {
        onToast("读取压制与字幕设置失败，请稍后刷新页面重试");
      });
  }, []);

  // Re-estimate output file size live whenever render or preview inputs change
  useEffect(() => {
    if (!loaded) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      api
        .estimateRenderSize({
          duration_sec: Math.max(60, Math.round((Number.isFinite(estMinutes) ? estMinutes : 30) * 60)),
          video_row_id: refVideoId ? Number(refVideoId) : null,
          source_height: estSourceHeight,
          scale_height: renderScaleHeight,
          fps: estFps,
          crf: renderCrf,
          prefer_nvenc: preferNvenc,
          preset: renderPreset,
          audio_bitrate: audioBitrate,
          max_bitrate_kbps: Number.isFinite(maxBitrateKbps) ? Math.max(0, Math.round(maxBitrateKbps)) : 0,
          complexity: estComplexity,
        })
        .then((res) => {
          if (!cancelled) setEstimate(res);
        })
        .catch(() => {});
    }, 120);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [
    loaded,
    refVideoId,
    estMinutes,
    estSourceHeight,
    estFps,
    estComplexity,
    preferNvenc,
    renderCrf,
    renderPreset,
    renderScaleHeight,
    audioBitrate,
    maxBitrateKbps,
  ]);

  const commitSubtitleStyle = useCallback(async (nextStyle: SubtitleStyleConfig) => {
    await api.saveSettings({
      subtitle_style: {
        ...nextStyle,
        show_source_lane: nextStyle.ja.visible,
      },
    });
  }, []);

  const handleSaveAll = async () => {
    setSaving(true);
    try {
      const latest = await api.getSettings();
      const prevRender = (latest.render as Record<string, unknown>) || {};
      await api.saveSettings({
        render: {
          ...prevRender,
          prefer_nvenc: preferNvenc,
          crf: Math.max(12, Math.min(36, Math.round(Number(renderCrf) || 21))),
          preset: renderPreset,
          scale_height: Number(renderScaleHeight) || 0,
          audio_bitrate: audioBitrate,
          max_bitrate_kbps: Math.max(0, Math.round(Number(maxBitrateKbps) || 0)),
        },
        subtitle_style: {
          ...subtitleStyle,
          zh: {
            ...subtitleStyle.zh,
            fontsize: Math.max(
              12,
              Math.min(180, Math.round(Number(subtitleStyle.zh.fontsize) || DEFAULT_ZH_LANE.fontsize))
            ),
            spacing: Math.max(-10, Math.min(40, Number.isFinite(subtitleStyle.zh.spacing) ? subtitleStyle.zh.spacing : 0)),
          },
          ja: {
            ...subtitleStyle.ja,
            fontsize: Math.max(
              12,
              Math.min(180, Math.round(Number(subtitleStyle.ja.fontsize) || DEFAULT_JA_LANE.fontsize))
            ),
            spacing: Math.max(-10, Math.min(40, Number.isFinite(subtitleStyle.ja.spacing) ? subtitleStyle.ja.spacing : 0)),
          },
          show_source_lane: subtitleStyle.ja.visible,
        },
      });
      await onRefreshSystem();
      onToast("已保存硬字幕压制参数与字幕样式");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const videosWithDuration = videos.filter((v) => v.duration_sec > 0);

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>字幕样式与硬压制工作台</h2>
          <p className="md-card-subtitle">
            独立调整 FFmpeg 压制画质与码率上限、实时预估成品体积，并精细配置双语字幕样式与模板。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving || !loaded} onClick={handleSaveAll}>
          {saving ? "保存中..." : "保存压制与字幕配置"}
        </button>
      </div>

      {/* 1. Render Parameters + Live Output Size Estimator */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div>
          <h3 className="md-card-title">1. FFmpeg 硬字幕压制参数与成品体积预估</h3>
          <p className="md-card-subtitle">
            调高 CRF/CQ 数值或设定视频码率上限可显著缩小长直播压制体积、缩短 B 站上传耗时（修改后记得点击右上角保存）。
          </p>
        </div>

        <div className="md-grid-2" style={{ alignItems: "start" }}>
          {/* Left: Encoding Controls */}
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div
              className="md-card md-row-between"
              style={{
                padding: "12px 16px",
                borderRadius: 14,
                border: "1px solid var(--md-sys-color-outline-variant)",
              }}
            >
              <div>
                <div style={{ fontWeight: 600 }}>NVENC 硬件压制</div>
                <div className="md-card-subtitle">优先使用硬件编码加速，不可用时自动降级 libx264</div>
              </div>
              <MdSwitch
                checked={preferNvenc}
                label="优先使用 NVENC 硬件压制"
                onChange={() => setPreferNvenc(!preferNvenc)}
              />
            </div>

            <div className="md-field">
              <div className="md-row-between">
                <span className="md-field-label">画质系数（CRF / CQ，越小越清晰体积越大）</span>
                <strong className="tabular-nums" style={{ fontSize: 14 }}>
                  CRF {renderCrf}
                </strong>
              </div>
              <MdSlider
                min={16}
                max={30}
                step={1}
                label="画质系数 CRF"
                value={renderCrf}
                onChange={(val) => setRenderCrf(val)}
              />
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {CRF_PRESETS.map((p) => (
                  <button
                    key={p.val}
                    type="button"
                    aria-pressed={renderCrf === p.val}
                    className={`md-chip ${renderCrf === p.val ? "selected" : ""}`}
                    style={{ height: 28, fontSize: 12 }}
                    onClick={() => setRenderCrf(p.val)}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="md-grid-3">
              <label className="md-field">
                <span className="md-field-label">输出分辨率</span>
                <select
                  className="md-select"
                  value={renderScaleHeight}
                  onChange={(e) => setRenderScaleHeight(Number(e.target.value))}
                >
                  <option value={0}>保持原画</option>
                  <option value={1080}>1080p</option>
                  <option value={720}>720p（省体积）</option>
                  <option value={480}>480p</option>
                </select>
              </label>

              <label className="md-field">
                <span className="md-field-label">编码预设</span>
                <select
                  className="md-select"
                  value={renderPreset}
                  onChange={(e) => setRenderPreset(e.target.value)}
                >
                  <option value="veryfast">veryfast（极速）</option>
                  <option value="fast">fast（较快）</option>
                  <option value="medium">medium（均衡）</option>
                  <option value="slow">slow（更高压缩率）</option>
                </select>
              </label>

              <label className="md-field">
                <span className="md-field-label">音频码率（AAC）</span>
                <select
                  className="md-select"
                  value={audioBitrate}
                  onChange={(e) => setAudioBitrate(e.target.value)}
                >
                  <option value="128k">128 kbps</option>
                  <option value="192k">192 kbps（标准）</option>
                  <option value="256k">256 kbps（歌回）</option>
                  <option value="320k">320 kbps</option>
                </select>
              </label>
            </div>

            <div className="md-field">
              <span className="md-field-label">最大视频码率上限（kbps，0 = 不限制；长直播防体积膨胀）</span>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {BITRATE_CAP_PRESETS.map((b) => (
                  <button
                    key={b.val}
                    type="button"
                    aria-pressed={maxBitrateKbps === b.val}
                    className={`md-chip ${maxBitrateKbps === b.val ? "selected" : ""}`}
                    style={{ height: 28, fontSize: 12 }}
                    onClick={() => setMaxBitrateKbps(b.val)}
                  >
                    {b.label}
                  </button>
                ))}
                <input
                  type="number"
                  min={0}
                  max={50000}
                  step={500}
                  className="md-input tabular-nums"
                  style={{ width: 108, padding: "5px 10px" }}
                  value={Number.isNaN(maxBitrateKbps) ? "" : maxBitrateKbps}
                  onChange={(e) => setMaxBitrateKbps(e.target.value === "" ? NaN : Number(e.target.value))}
                  onBlur={() =>
                    setMaxBitrateKbps((v) =>
                      Number.isFinite(v) ? Math.max(0, Math.min(50000, Math.round(v))) : 0
                    )
                  }
                  placeholder="kbps"
                />
              </div>
            </div>
          </div>

          {/* Right: Live Output Size Estimator Card */}
          <div
            className="md-card"
            style={{
              padding: 18,
              borderRadius: 16,
              border: "1px solid var(--md-sys-color-outline-variant)",
              display: "flex",
              flexDirection: "column",
              gap: 14,
            }}
          >
            <div className="md-row-between">
              <strong style={{ fontSize: 15 }}>压制成品体积预估</strong>
              <span className="md-status-pill primary tabular-nums">
                {estimate ? `${estimate.encoder} · ${estimate.effective_height}p` : "计算中..."}
              </span>
            </div>

            {videosWithDuration.length > 0 && (
              <label className="md-field">
                <span className="md-field-label">参考队列中已有视频（可选）</span>
                <select
                  className="md-select"
                  value={refVideoId}
                  onChange={(e) => {
                    const idStr = e.target.value;
                    setRefVideoId(idStr);
                    const picked = videosWithDuration.find((v) => String(v.id) === idStr);
                    if (picked) {
                      setEstMinutes(Math.max(1, Math.round(picked.duration_sec / 60)));
                    }
                  }}
                >
                  <option value="">自定义模拟时长</option>
                  {videosWithDuration.slice(0, 20).map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.title_zh || v.title_orig || v.video_id} ({formatDuration(v.duration_sec)})
                    </option>
                  ))}
                </select>
              </label>
            )}

            <div className="md-field">
              <span className="md-field-label">参考视频时长（分钟）</span>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {DURATION_PRESETS.map((d) => (
                  <button
                    key={d.min}
                    type="button"
                    aria-pressed={!refVideoId && estMinutes === d.min}
                    className={`md-chip ${!refVideoId && estMinutes === d.min ? "selected" : ""}`}
                    style={{ height: 28, fontSize: 12 }}
                    onClick={() => {
                      setRefVideoId("");
                      setEstMinutes(d.min);
                    }}
                  >
                    {d.label}
                  </button>
                ))}
                <input
                  type="number"
                  min={1}
                  max={600}
                  className="md-input tabular-nums"
                  style={{ width: 88, padding: "5px 10px" }}
                  value={estMinutes || ""}
                  onChange={(e) => {
                    setRefVideoId("");
                    setEstMinutes(Number(e.target.value));
                  }}
                  onBlur={() => setEstMinutes((v) => Math.max(1, Math.min(600, Math.round(Number(v) || 30))))}
                />
              </div>
            </div>

            <div className="md-grid-3">
              <label className="md-field">
                <span className="md-field-label">源片清晰度</span>
                <select
                  className="md-select"
                  value={estSourceHeight}
                  onChange={(e) => setEstSourceHeight(Number(e.target.value))}
                >
                  <option value={1440}>1440p</option>
                  <option value={1080}>1080p</option>
                  <option value={720}>720p</option>
                </select>
              </label>

              <label className="md-field">
                <span className="md-field-label">参考帧率</span>
                <select
                  className="md-select"
                  value={estFps}
                  onChange={(e) => setEstFps(Number(e.target.value))}
                >
                  <option value={30}>30 fps</option>
                  <option value={60}>60 fps</option>
                </select>
              </label>

              <label className="md-field">
                <span className="md-field-label">画面动态复杂度</span>
                <select
                  className="md-select"
                  value={estComplexity}
                  onChange={(e) => setEstComplexity(e.target.value as "low" | "medium" | "high")}
                >
                  <option value="low">静态杂谈 / 桌宠</option>
                  <option value="medium">常规直播 / 歌回</option>
                  <option value="high">高动态游戏 / 3D</option>
                </select>
              </label>
            </div>

            {estimate && (
              <div
                style={{
                  padding: 14,
                  borderRadius: 14,
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                }}
              >
                <div className="md-row-between" style={{ alignItems: "baseline" }}>
                  <span className="md-card-subtitle">预估成品体积（{formatDuration(estimate.duration_sec)}）</span>
                  <strong className="tabular-nums" style={{ fontSize: 24, color: "var(--md-sys-color-primary)" }}>
                    约 {formatBytes(estimate.estimated_bytes)}
                  </strong>
                </div>
                <div className="md-row-between" style={{ fontSize: 12 }}>
                  <span className="md-card-subtitle">
                    常见波动区间：{formatBytes(estimate.min_bytes)} ～ {formatBytes(estimate.max_bytes)}
                  </span>
                  <span className="md-card-subtitle tabular-nums">
                    视频 {(estimate.video_kbps / 1000).toFixed(2)} Mbps + 音频 {Math.round(estimate.audio_kbps)}k
                  </span>
                </div>
                <div className="md-row-between" style={{ fontSize: 12 }}>
                  <span className="md-card-subtitle">
                    B 站上传耗时参考：约 {estimate.upload_minutes_5mbs} 分钟（5 MB/s）/ {estimate.upload_minutes_10mbs} 分钟（10 MB/s）
                  </span>
                  {estimate.source_size_bytes > 0 && (
                    <span className="md-card-subtitle tabular-nums">
                      参考原片：{formatBytes(estimate.source_size_bytes)}
                    </span>
                  )}
                </div>
                {estimate.warning && (
                  <div
                    className="md-row"
                    style={{
                      gap: 8,
                      marginTop: 4,
                      padding: "8px 10px",
                      borderRadius: 10,
                      background: "var(--md-sys-color-tertiary-container)",
                      color: "var(--md-sys-color-on-tertiary-container)",
                      fontSize: 12,
                    }}
                  >
                    <Icon name="warning" size={16} />
                    <span>{estimate.warning}</span>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* 2. Granular Subtitle Style & Position Editor (Auto-persists on template update/select/save-as) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">2. 字幕样式与位置精调</h3>
          <p className="md-card-subtitle">
            切换模板、点击「更新模板」或「+ 另存为模板」均会自动保存并立即设为当前生效样式，切换界面不会丢失。
          </p>
        </div>
        <SubtitleStyleEditor
          value={subtitleStyle}
          onChange={setSubtitleStyle}
          onCommitStyle={commitSubtitleStyle}
          onToast={onToast}
        />
      </div>
    </div>
  );
};
