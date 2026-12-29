import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  SystemStatus,
  TimelineConfig,
  TimelineLlmProviderMode,
  TimelineMode,
  TimelineOverflowPolicy,
} from "../api/types";
import { Icon } from "./Icon";
import { MdSwitch } from "./MdSwitch";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onToast: (msg: string) => void;
}

const DEFAULT_TIMELINE_CONFIG: TimelineConfig = {
  enabled: false,
  auto_generate_on_post_process: true,
  default_mode: "auto",
  min_duration_sec: 300,
  lead_in_sec: 1,
  use_youtube_chapters: true,
  llm_role: "general_capable",
  llm_provider_mode: "nonoka_first",
  custom_llm_base_url: "",
  custom_llm_api_key: "",
  custom_llm_model: "",
  custom_llm_timeout_sec: 180,
  auto_post_comment: false,
  auto_pin_comment: true,
  comment_overflow_policy: "split_reply",
  comment_header: "📌 本期空降目录（AI 自动整理，点击时间跳转）",
  comment_max_wait_hours: 72,
  enable_chapters: false,
  auto_submit_chapters: false,
  chapters_max_count: 8,
  chapters_min_gap_sec: 30,
  chapters_max_title_len: 12,
  chapters_merge_qa: true,
  include_in_desc: false,
};

function mergeTimelineConfig(raw: unknown): TimelineConfig {
  if (!raw || typeof raw !== "object") return { ...DEFAULT_TIMELINE_CONFIG };
  const d = raw as Record<string, unknown>;
  const mode = String(d.default_mode || "auto");
  const role = String(d.llm_role || "general_capable");
  const prov = String(d.llm_provider_mode || "nonoka_first");
  const ov = String(d.comment_overflow_policy || "split_reply");
  return {
    enabled: Boolean(d.enabled),
    auto_generate_on_post_process: d.auto_generate_on_post_process !== false,
    default_mode: (mode === "qa_list" || mode === "highlights" ? mode : "auto") as TimelineMode,
    min_duration_sec: Number.isFinite(Number(d.min_duration_sec)) ? Number(d.min_duration_sec) : 300,
    lead_in_sec: Number.isFinite(Number(d.lead_in_sec)) ? Number(d.lead_in_sec) : 1,
    use_youtube_chapters: d.use_youtube_chapters !== false,
    llm_role: role === "lightweight" ? "lightweight" : "general_capable",
    llm_provider_mode: (
      prov === "custom_openai" || prov === "nonoka_only" ? prov : "nonoka_first"
    ) as TimelineLlmProviderMode,
    custom_llm_base_url: String(d.custom_llm_base_url || ""),
    custom_llm_api_key: String(d.custom_llm_api_key || ""),
    custom_llm_model: String(d.custom_llm_model || ""),
    custom_llm_timeout_sec: Number.isFinite(Number(d.custom_llm_timeout_sec))
      ? Number(d.custom_llm_timeout_sec)
      : 180,
    auto_post_comment: Boolean(d.auto_post_comment),
    auto_pin_comment: d.auto_pin_comment !== false,
    comment_overflow_policy: (ov === "compact" ? "compact" : "split_reply") as TimelineOverflowPolicy,
    comment_header:
      typeof d.comment_header === "string"
        ? d.comment_header
        : DEFAULT_TIMELINE_CONFIG.comment_header,
    comment_max_wait_hours: Number.isFinite(Number(d.comment_max_wait_hours))
      ? Number(d.comment_max_wait_hours)
      : 72,
    enable_chapters: Boolean(d.enable_chapters),
    auto_submit_chapters: Boolean(d.enable_chapters && d.auto_submit_chapters),
    chapters_max_count: Number.isFinite(Number(d.chapters_max_count)) ? Number(d.chapters_max_count) : 8,
    chapters_min_gap_sec: Number.isFinite(Number(d.chapters_min_gap_sec))
      ? Number(d.chapters_min_gap_sec)
      : 30,
    chapters_max_title_len: Number.isFinite(Number(d.chapters_max_title_len))
      ? Number(d.chapters_max_title_len)
      : 12,
    chapters_merge_qa: d.chapters_merge_qa !== false,
    include_in_desc: Boolean(d.include_in_desc),
  };
}

export const TimelineSettingsCard: React.FC<Props> = ({
  system,
  onRefreshSystem,
  onToast,
}) => {
  const [cfg, setCfg] = useState<TimelineConfig>(DEFAULT_TIMELINE_CONFIG);
  const [loaded, setLoaded] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [showCustomLlm, setShowCustomLlm] = useState(false);
  const [showApiKey, setShowApiKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testingLlm, setTestingLlm] = useState(false);
  const [dirty, setDirty] = useState(false);

  const isFinesubBackend = system?.engine_backend === "finesub";

  const loadConfig = useCallback(async () => {
    try {
      const all = await api.getSettings();
      const parsed = mergeTimelineConfig(all.timeline);
      setCfg(parsed);
      setExpanded(parsed.enabled);
      setShowCustomLlm(
        parsed.llm_provider_mode === "custom_openai" ||
          Boolean(parsed.custom_llm_base_url.trim()) ||
          isFinesubBackend
      );
      setDirty(false);
    } catch {
      // keep safe defaults
    } finally {
      setLoaded(true);
    }
  }, [isFinesubBackend]);

  useEffect(() => {
    loadConfig();
  }, [loadConfig]);

  const updateField = <K extends keyof TimelineConfig>(key: K, value: TimelineConfig[K]) => {
    setDirty(true);
    setCfg((prev) => {
      const next = { ...prev, [key]: value };
      if (key === "enable_chapters" && !value) {
        next.auto_submit_chapters = false;
      }
      return next;
    });
  };

  const persistConfig = async (targetCfg: TimelineConfig, toastMsg?: string) => {
    setSaving(true);
    try {
      const saved = await api.saveSettings({ timeline: targetCfg });
      const normalized = mergeTimelineConfig(saved.timeline);
      setCfg(normalized);
      setDirty(false);
      await onRefreshSystem();
      onToast(toastMsg || "已保存 AI 时间轴与分段看点设置");
    } catch (err) {
      onToast(`保存 AI 时间轴设置失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleToggleMaster = async () => {
    const nextEnabled = !cfg.enabled;
    const nextCfg = { ...cfg, enabled: nextEnabled };
    setCfg(nextCfg);
    setExpanded(nextEnabled);
    await persistConfig(
      nextCfg,
      nextEnabled
        ? "已启用 AI 时间轴空降目录功能（可展开配置自动发评与分段看点细则）"
        : "已关闭 AI 时间轴自动功能（仍可在审片台按需手动生成）"
    );
  };

  const handleTestCustomLlm = async () => {
    if (!cfg.custom_llm_base_url.trim() || !cfg.custom_llm_model.trim()) {
      onToast("请先填写自定义 LLM 的 Base URL 和模型名称");
      return;
    }
    setTestingLlm(true);
    try {
      const res = await api.testTimelineCustomLlm({
        base_url: cfg.custom_llm_base_url.trim(),
        api_key: cfg.custom_llm_api_key.trim(),
        model: cfg.custom_llm_model.trim(),
        timeout_sec: 30,
      });
      onToast(`自定义模型接口连通正常：${res.model}（${res.latency_ms} ms）`);
    } catch (err) {
      onToast(`自定义模型接口测试失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setTestingLlm(false);
    }
  };

  return (
    <div
      className="md-card outlined"
      style={{ padding: "14px 18px", display: "flex", flexDirection: "column", gap: 14 }}
    >
      {/* Compact Header Row */}
      <div className="md-row-between" style={{ flexWrap: "wrap", gap: 12 }}>
        <div style={{ flex: 1, minWidth: 240 }}>
          <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
            <span style={{ fontWeight: 600, fontSize: 15 }}>
              AI 时间轴空降目录与分段看点
            </span>
            {cfg.enabled && cfg.auto_post_comment && (
              <span className="md-status-pill success">自动置顶评论</span>
            )}
            {cfg.enabled && cfg.enable_chapters && (
              <span className="md-status-pill neutral">分段看点</span>
            )}
          </div>
          <div className="md-card-subtitle" style={{ marginTop: 2 }}>
            根据字幕自动总结问答时间点或联动话题，支持在稿件公开后自动发布置顶空降评论与进度条分段看点。
          </div>
        </div>
        <div className="md-row" style={{ gap: 10 }}>
          <button
            type="button"
            className="md-btn text sm"
            onClick={() => setExpanded((v) => !v)}
          >
            {expanded ? "收起细则" : "展开细则"}
          </button>
          <MdSwitch
            checked={cfg.enabled}
            disabled={saving || !loaded}
            label="启用 AI 时间轴空降目录与分段看点"
            onChange={handleToggleMaster}
          />
        </div>
      </div>

      {/* Expandable Detailed Configuration */}
      {expanded && (
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 14,
            paddingTop: 12,
            borderTop: "1px solid var(--md-sys-color-outline-variant)",
          }}
        >
          {/* Group A: Generation Policy */}
          <div className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ fontWeight: 600, fontSize: 13.5 }}>A. AI 字幕总结策略</div>
            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
              <div>
                <div style={{ fontSize: 13, fontWeight: 500 }}>压制完成后自动生成</div>
                <div className="md-card-subtitle">
                  开启后视频进入待审片前自动提取时间轴；关闭则仅在审片台手动点击生成
                </div>
              </div>
              <MdSwitch
                checked={cfg.auto_generate_on_post_process}
                label="压制完成后自动生成时间轴"
                onChange={() =>
                  updateField("auto_generate_on_post_process", !cfg.auto_generate_on_post_process)
                }
              />
            </div>

            <div className="md-row" style={{ flexWrap: "wrap", gap: 12 }}>
              <label className="md-field" style={{ flex: 1, minWidth: 180 }}>
                <span className="md-field-label">默认提取模式</span>
                <select
                  className="md-select"
                  value={cfg.default_mode}
                  onChange={(e) => updateField("default_mode", e.target.value as TimelineMode)}
                >
                  <option value="auto">自动识别（推荐：30问逐题 / 联动自动切换）</option>
                  <option value="qa_list">问答/条目逐项（30问、棉花糖、歌回尽量不漏项）</option>
                  <option value="highlights">自由话题/联动高光（过滤水话抓名场面）</option>
                </select>
              </label>

              <label className="md-field" style={{ width: 150 }}>
                <span className="md-field-label">最短触发时长（秒）</span>
                <input
                  type="number"
                  min={0}
                  max={7200}
                  step={60}
                  className="md-input tabular-nums"
                  value={cfg.min_duration_sec}
                  onChange={(e) => updateField("min_duration_sec", Math.max(0, Number(e.target.value) || 0))}
                  title="低于该时长的短视频切片不自动触发（设为 0 表示全部触发）"
                />
              </label>

              <label className="md-field" style={{ width: 120 }}>
                <span className="md-field-label">空降提前（秒）</span>
                <input
                  type="number"
                  min={0}
                  max={5}
                  step={1}
                  className="md-input tabular-nums"
                  value={cfg.lead_in_sec}
                  onChange={(e) =>
                    updateField("lead_in_sec", Math.max(0, Math.min(5, Number(e.target.value) || 0)))
                  }
                  title="空降跳转提前 1 秒进入，避免切在半句话中间"
                />
              </label>
            </div>

            <div className="md-row" style={{ flexWrap: "wrap", gap: 16 }}>
              <label className="md-row" style={{ gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  className="md-checkbox"
                  checked={cfg.use_youtube_chapters}
                  onChange={(e) => updateField("use_youtube_chapters", e.target.checked)}
                />
                <span className="md-field-label">参考原视频 YouTube 自带章节</span>
              </label>

              <label className="md-row" style={{ gap: 8 }}>
                <span className="md-field-label">模型档位</span>
                <select
                  className="md-select"
                  style={{ height: 30, padding: "2px 8px", fontSize: 12 }}
                  value={cfg.llm_role}
                  onChange={(e) =>
                    updateField("llm_role", e.target.value as "general_capable" | "lightweight")
                  }
                >
                  <option value="general_capable">通用主力（推荐）</option>
                  <option value="lightweight">轻量快速</option>
                </select>
              </label>
            </div>
          </div>

          {/* Group B: Model Source & Custom OpenAI-Compatible Endpoint */}
          <div className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
              <div>
                <div style={{ fontWeight: 600, fontSize: 13.5 }}>B. AI 模型来源</div>
                <div className="md-card-subtitle">
                  默认使用 Nonoka Sub X 已配置的模型；如使用独立 FineSub 或希望单独指定其他模型，可填写下方自定义接口。
                </div>
              </div>
              <button
                type="button"
                className="md-btn text sm"
                onClick={() => setShowCustomLlm((v) => !v)}
              >
                {showCustomLlm ? "收起自定义接口" : "配置自定义接口"}
              </button>
            </div>

            {isFinesubBackend && !cfg.custom_llm_base_url.trim() && (
              <div
                style={{
                  padding: "8px 10px",
                  borderRadius: 10,
                  fontSize: 12,
                  background: "var(--md-sys-color-secondary-container)",
                  color: "var(--md-sys-color-on-secondary-container)",
                }}
              >
                当前使用的是独立 FineSub 模式，请先填写下方自定义模型接口后再使用时间轴总结。
              </div>
            )}

            <label className="md-field" style={{ maxWidth: 460 }}>
              <span className="md-field-label">模型调用方式</span>
              <select
                className="md-select"
                value={cfg.llm_provider_mode}
                onChange={(e) => {
                  const next = e.target.value as TimelineLlmProviderMode;
                  updateField("llm_provider_mode", next);
                  if (next === "custom_openai") setShowCustomLlm(true);
                }}
              >
                <option value="nonoka_first">优先使用 Nonoka 模型，不可用时自动切换自定义接口（推荐）</option>
                <option value="custom_openai">始终使用自定义模型接口</option>
                <option value="nonoka_only">仅使用 Nonoka 模型</option>
              </select>
            </label>

            {showCustomLlm && (
              <div
                style={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                  paddingTop: 8,
                  borderTop: "1px dashed var(--md-sys-color-outline-variant)",
                }}
              >
                <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
                  <label className="md-field" style={{ flex: 2, minWidth: 220 }}>
                    <span className="md-field-label">接口地址（OpenAI 兼容，如 https://api.deepseek.com/v1）</span>
                    <input
                      className="md-input"
                      value={cfg.custom_llm_base_url}
                      onChange={(e) => updateField("custom_llm_base_url", e.target.value)}
                      placeholder="https://api.openai.com/v1"
                    />
                  </label>
                  <label className="md-field" style={{ flex: 1, minWidth: 160 }}>
                    <span className="md-field-label">模型名称</span>
                    <input
                      className="md-input"
                      value={cfg.custom_llm_model}
                      onChange={(e) => updateField("custom_llm_model", e.target.value)}
                      placeholder="gemini-2.5-flash / deepseek-chat"
                    />
                  </label>
                </div>

                <div className="md-row" style={{ flexWrap: "wrap", gap: 10, alignItems: "flex-end" }}>
                  <label className="md-field" style={{ flex: 2, minWidth: 220 }}>
                    <span className="md-field-label">API Key（仅保存在本机）</span>
                    <div className="md-row" style={{ gap: 6 }}>
                      <input
                        className="md-input"
                        type={showApiKey ? "text" : "password"}
                        value={cfg.custom_llm_api_key}
                        onChange={(e) => updateField("custom_llm_api_key", e.target.value)}
                        placeholder="sk-..."
                        style={{ flex: 1 }}
                      />
                      <button
                        type="button"
                        className="md-btn text sm"
                        onClick={() => setShowApiKey((v) => !v)}
                      >
                        {showApiKey ? "隐藏" : "显示"}
                      </button>
                    </div>
                  </label>
                  <label className="md-field" style={{ width: 120 }}>
                    <span className="md-field-label">超时（秒）</span>
                    <input
                      type="number"
                      min={15}
                      max={600}
                      className="md-input tabular-nums"
                      value={cfg.custom_llm_timeout_sec}
                      onChange={(e) =>
                        updateField(
                          "custom_llm_timeout_sec",
                          Math.max(15, Math.min(600, Number(e.target.value) || 180))
                        )
                      }
                    />
                  </label>
                  <button
                    type="button"
                    className="md-btn tonal sm"
                    disabled={testingLlm}
                    onClick={handleTestCustomLlm}
                    style={{ height: 38 }}
                  >
                    <Icon name="refresh" size={14} className={testingLlm ? "md-spin" : undefined} />
                    {testingLlm ? "测试中..." : "测试连通性"}
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* Group C & D: Channel Switches side-by-side */}
          <div className="md-grid-2">
            {/* Channel 1: Pinned Comment */}
            <div className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
              <div className="md-row-between">
                <strong style={{ fontSize: 13.5 }}>C. B 站置顶空降评论</strong>
                <span className="md-status-pill success">全端可点击</span>
              </div>

              <div className="md-row-between" style={{ gap: 10 }}>
                <div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>过审公开后自动发评</div>
                  <div className="md-card-subtitle">
                    后台定时检测，兼容仅自己可见转公开、定时发布与审核中稿件
                  </div>
                </div>
                <MdSwitch
                  checked={cfg.auto_post_comment}
                  label="过审公开后自动发评"
                  onChange={() => updateField("auto_post_comment", !cfg.auto_post_comment)}
                />
              </div>

              <div className="md-row-between" style={{ gap: 10 }}>
                <div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>发评后自动置顶</div>
                  <div className="md-card-subtitle">若置顶临时失败会自动补置顶，不会重复发评</div>
                </div>
                <MdSwitch
                  checked={cfg.auto_pin_comment}
                  disabled={!cfg.auto_post_comment}
                  label="发评后自动置顶"
                  onChange={() => updateField("auto_pin_comment", !cfg.auto_pin_comment)}
                />
              </div>

              <label className="md-field">
                <span className="md-field-label">评论首行引导语（可留空）</span>
                <input
                  className="md-input"
                  maxLength={120}
                  value={cfg.comment_header}
                  onChange={(e) => updateField("comment_header", e.target.value)}
                />
              </label>

              <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
                <label className="md-field" style={{ flex: 1, minWidth: 160 }}>
                  <span className="md-field-label">超过 1000 字时处理</span>
                  <select
                    className="md-select"
                    value={cfg.comment_overflow_policy}
                    onChange={(e) =>
                      updateField("comment_overflow_policy", e.target.value as TimelineOverflowPolicy)
                    }
                  >
                    <option value="split_reply">拆为主评 + UP 楼中楼续评</option>
                    <option value="compact">自动精简到单条 1000 字内</option>
                  </select>
                </label>
                <label className="md-field" style={{ width: 120 }}>
                  <span className="md-field-label">最长等待（小时）</span>
                  <input
                    type="number"
                    min={1}
                    max={168}
                    className="md-input tabular-nums"
                    value={cfg.comment_max_wait_hours}
                    onChange={(e) =>
                      updateField(
                        "comment_max_wait_hours",
                        Math.max(1, Math.min(168, Number(e.target.value) || 72))
                      )
                    }
                  />
                </label>
              </div>
            </div>

            {/* Channel 2 & 3: Progress-Bar Chapters & Optional Desc */}
            <div className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
              <div className="md-row-between">
                <strong style={{ fontSize: 13.5 }}>D. 进度条分段看点</strong>
              </div>

              <div className="md-row-between" style={{ gap: 10 }}>
                <div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>启用分段看点生成与编辑</div>
                  <div className="md-card-subtitle">
                    同步生成 00:00 对齐的大段落（3–12 段），支持审片台微调与一键复制
                  </div>
                </div>
                <MdSwitch
                  checked={cfg.enable_chapters}
                  label="启用分段看点生成与编辑"
                  onChange={() => updateField("enable_chapters", !cfg.enable_chapters)}
                />
              </div>

              <div className="md-row-between" style={{ gap: 10 }}>
                <div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>过审后自动提交看点</div>
                  <div className="md-card-subtitle">
                    自动同步至视频进度条看点；如提交失败不影响投稿与置顶评论，仍可一键复制手动填写
                  </div>
                </div>
                <MdSwitch
                  checked={cfg.auto_submit_chapters}
                  disabled={!cfg.enable_chapters}
                  label="过审后自动提交分段看点"
                  onChange={() => updateField("auto_submit_chapters", !cfg.auto_submit_chapters)}
                />
              </div>

              {cfg.enable_chapters && (
                <>
                  <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
                    <label className="md-field" style={{ flex: 1, minWidth: 90 }}>
                      <span className="md-field-label">最多段数</span>
                      <input
                        type="number"
                        min={2}
                        max={12}
                        className="md-input tabular-nums"
                        value={cfg.chapters_max_count}
                        onChange={(e) =>
                          updateField(
                            "chapters_max_count",
                            Math.max(2, Math.min(12, Number(e.target.value) || 8))
                          )
                        }
                      />
                    </label>
                    <label className="md-field" style={{ flex: 1, minWidth: 90 }}>
                      <span className="md-field-label">最短间隔(秒)</span>
                      <input
                        type="number"
                        min={5}
                        max={300}
                        className="md-input tabular-nums"
                        value={cfg.chapters_min_gap_sec}
                        onChange={(e) =>
                          updateField(
                            "chapters_min_gap_sec",
                            Math.max(5, Math.min(300, Number(e.target.value) || 30))
                          )
                        }
                      />
                    </label>
                    <label className="md-field" style={{ flex: 1, minWidth: 90 }}>
                      <span className="md-field-label">标题上限(字)</span>
                      <input
                        type="number"
                        min={4}
                        max={20}
                        className="md-input tabular-nums"
                        value={cfg.chapters_max_title_len}
                        onChange={(e) =>
                          updateField(
                            "chapters_max_title_len",
                            Math.max(4, Math.min(20, Number(e.target.value) || 12))
                          )
                        }
                      />
                    </label>
                  </div>
                  <label className="md-row" style={{ gap: 8, cursor: "pointer" }}>
                    <input
                      type="checkbox"
                      className="md-checkbox"
                      checked={cfg.chapters_merge_qa}
                      onChange={(e) => updateField("chapters_merge_qa", e.target.checked)}
                    />
                    <span className="md-field-label">
                      30 问等超多条目自动归并为大段用于进度条（置顶评论仍保留全部逐题）
                    </span>
                  </label>
                </>
              )}

              <div
                className="md-row-between"
                style={{
                  gap: 10,
                  paddingTop: 8,
                  borderTop: "1px dashed var(--md-sys-color-outline-variant)",
                }}
              >
                <div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>E. 简介自动附带精简大纲</div>
                  <div className="md-card-subtitle">
                    开启后自动附在视频简介中；也可在发布模板里通过 <code>{"{timeline}"}</code> 自由排版
                  </div>
                </div>
                <MdSwitch
                  checked={cfg.include_in_desc}
                  label="简介自动附带精简时间轴大纲"
                  onChange={() => updateField("include_in_desc", !cfg.include_in_desc)}
                />
              </div>
            </div>
          </div>

          <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <span className="md-card-subtitle">
              {dirty ? "有未保存的修改" : ""}
            </span>
            <button
              type="button"
              className="md-btn filled sm"
              disabled={saving}
              onClick={() => persistConfig(cfg)}
            >
              {saving ? "保存中..." : "保存 AI 时间轴设置"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
