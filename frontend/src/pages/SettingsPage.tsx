import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  EngineBackend,
  NonokaCapabilities,
  NonokaSettingsSnapshot,
  SubtitleStyleConfig,
  SystemStatus,
} from "../api/types";
import { Icon } from "../components/Icon";
import {
  DEFAULT_JA_LANE,
  DEFAULT_ZH_LANE,
  normalizeSubtitleStyle,
  SubtitleStyleEditor,
} from "../components/SubtitleStyleEditor";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onGoEnvironment: () => void;
  onToast: (msg: string) => void;
}

const DEFAULT_ASR_ENGINES = [
  { id: "finesub", label: "FineSub 本地 Whisper 工程" },
  { id: "moss-local", label: "MOSS Local 本地语音模型（0.9B）" },
  { id: "gemini-transcribe", label: "Gemini 3.5 Transcribe（云端 API）" },
  { id: "mai2", label: "MAI-Transcribe-2.5（云端 API）" },
  { id: "scribe", label: "ElevenLabs Scribe v3（云端 API）" },
  { id: "moss-pro", label: "MOSS Pro（云端 API）" },
];

export const SettingsPage: React.FC<Props> = ({
  system,
  onRefreshSystem,
  onGoEnvironment,
  onToast,
}) => {
  const engineBackend: EngineBackend = system?.engine_backend === "finesub" ? "finesub" : "nonoka";

  // 1. Strict bidirectional Nonoka global translation model sync
  const [nonokaSettings, setNonokaSettings] = useState<NonokaSettingsSnapshot | null>(null);
  const [loadingNonokaSettings, setLoadingNonokaSettings] = useState(false);
  const [savingNonokaSettings, setSavingNonokaSettings] = useState(false);
  const [globalProvider, setGlobalProvider] = useState("");
  const [globalModel, setGlobalModel] = useState("");
  const [taskRouteEdits, setTaskRouteEdits] = useState<Record<string, { provider: string; model: string }>>({});
  const [showTaskRoutes, setShowTaskRoutes] = useState(false);

  // 2. Video processing (ASR / Render / Subtitle style)
  const [nonokaCaps, setNonokaCaps] = useState<NonokaCapabilities | null>(null);
  const [loadingCaps, setLoadingCaps] = useState(false);
  const [transcriptionEngine, setTranscriptionEngine] = useState("finesub");
  const [aiLanguage, setAiLanguage] = useState("ja");
  const [aiTarget, setAiTarget] = useState("final-srt");
  const [aiSeparate, setAiSeparate] = useState(true);
  const [aiDiarization, setAiDiarization] = useState("acoustics");
  const [aiMaxSpeakers, setAiMaxSpeakers] = useState("");
  const [aiDevice, setAiDevice] = useState("cuda");
  const [aiGpuTier, setAiGpuTier] = useState("auto");
  const [aiKnowledge, setAiKnowledge] = useState("read");
  const [finesubLlmModel, setFinesubLlmModel] = useState("");
  const [correctionMedia, setCorrectionMedia] = useState("audio");
  const [correctionRetrieval, setCorrectionRetrieval] = useState("none");
  const [correctionDifficulty, setCorrectionDifficulty] = useState("intermediate");
  const [correctionFast, setCorrectionFast] = useState("auto");
  const [correctionExtraStyle, setCorrectionExtraStyle] = useState("");
  const [correctionExtraInfo, setCorrectionExtraInfo] = useState("");
  const [maxHeight, setMaxHeight] = useState(1080);
  const [preferNvenc, setPreferNvenc] = useState(true);
  const [renderCrf, setRenderCrf] = useState(21);
  const [renderScaleHeight, setRenderScaleHeight] = useState(0);
  const [subtitleStyle, setSubtitleStyle] = useState<SubtitleStyleConfig>({
    zh: { ...DEFAULT_ZH_LANE },
    ja: { ...DEFAULT_JA_LANE },
  });

  // 2b. Monitor polling interval & post-stream cooldown (hot-reloaded)
  const [pollIntervalMin, setPollIntervalMin] = useState(15);
  const [cooldownMin, setCooldownMin] = useState(20);

  // 3. Notifications & Windows Autostart
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [discordUrl, setDiscordUrl] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [autostartSupported, setAutostartSupported] = useState(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [saving, setSaving] = useState(false);

  const loadLiveNonokaSettings = useCallback(
    async (silent = true) => {
      setLoadingNonokaSettings(true);
      try {
        const snap = await api.getNonokaSettings();
        setNonokaSettings(snap);
        setGlobalProvider(snap.modelRouting.defaultRoute.provider || "");
        setGlobalModel(snap.modelRouting.defaultRoute.model || "");
        const routes: Record<string, { provider: string; model: string }> = {};
        for (const tr of snap.modelRouting.taskRoutes) {
          routes[tr.id] = { provider: tr.route.provider || "", model: tr.route.model || "" };
        }
        setTaskRouteEdits(routes);
        if (!silent) onToast("已与 Nonoka Sub X 全局翻译模型严格同步");
      } catch (err) {
        if (!silent) onToast(`读取 Nonoka 设置失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setLoadingNonokaSettings(false);
      }
    },
    [onToast]
  );

  useEffect(() => {
    if (engineBackend === "nonoka" && system?.nonoka_detection?.status === "READY" && !nonokaSettings) {
      loadLiveNonokaSettings(true);
    }
  }, [engineBackend, system?.nonoka_detection?.status, nonokaSettings, loadLiveNonokaSettings]);

  useEffect(() => {
    api
      .getAutostart()
      .then((a) => {
        setAutostartSupported(a.supported);
        setAutostartEnabled(a.enabled);
      })
      .catch(() => {});

    api
      .getSettings()
      .then((s) => {
        const dl = (s.download as Record<string, unknown>) || {};
        const ai = (s.ai as Record<string, unknown>) || {};
        const rn = (s.render as Record<string, unknown>) || {};
        const st = (s.subtitle_style as Record<string, unknown>) || {};
        const mn = (s.monitor as Record<string, unknown>) || {};
        const nt = (s.notify as Record<string, string>) || {};

        setMaxHeight(Number(dl.max_height) || 1080);

        setTranscriptionEngine(String(ai.transcription_engine || "finesub"));
        setAiLanguage(String(ai.language || "ja"));
        setAiTarget(String(ai.target || "final-srt"));
        setAiSeparate(ai.separate !== false);
        setAiDiarization(String(ai.diarization || "acoustics"));
        setAiMaxSpeakers(ai.diarization_max_speakers != null && ai.diarization_max_speakers !== "" ? String(ai.diarization_max_speakers) : "");
        setAiDevice(String(ai.device || "cuda"));
        setAiGpuTier(String(ai.gpu_tier || "auto"));
        setAiKnowledge(String(ai.knowledge || "read"));
        setFinesubLlmModel(String(ai.llm_model || ""));
        setCorrectionMedia(String(ai.correction_media || "audio"));
        setCorrectionRetrieval(String(ai.correction_retrieval || "none"));
        setCorrectionDifficulty(String(ai.correction_difficulty || "intermediate"));
        setCorrectionFast(String(ai.correction_fast || "auto"));
        setCorrectionExtraStyle(String(ai.correction_extra_style || ""));
        setCorrectionExtraInfo(String(ai.correction_extra_info || ""));

        setPreferNvenc(rn.prefer_nvenc !== false);
        setRenderCrf(Number(rn.crf) || 21);
        setRenderScaleHeight(Number(rn.scale_height) || 0);
        setSubtitleStyle(normalizeSubtitleStyle(st));
        setPollIntervalMin(Number(mn.poll_interval_minutes) || 15);
        setCooldownMin(mn.post_stream_cooldown_minutes !== undefined ? Number(mn.post_stream_cooldown_minutes) : 20);

        setTgToken(nt.telegram_bot_token || "");
        setTgChatId(nt.telegram_chat_id || "");
        setDiscordUrl(nt.discord_webhook_url || "");
        setWebhookUrl(nt.generic_webhook_url || "");
      })
      .catch(() => {});
  }, []);

  const handleSave = async () => {
    setSaving(true);
    try {
      // Preserve `download.*` & `render.ffmpeg_bin` managed on EnvironmentPage
      const latest = await api.getSettings();
      const prevDl = (latest.download as Record<string, unknown>) || {};
      const prevRender = (latest.render as Record<string, unknown>) || {};
      const parsedMaxSpeakers = aiMaxSpeakers.trim() ? Number(aiMaxSpeakers.trim()) : null;
      const validMaxSpeakers =
        parsedMaxSpeakers !== null && Number.isInteger(parsedMaxSpeakers) && parsedMaxSpeakers >= 1 && parsedMaxSpeakers <= 32
          ? parsedMaxSpeakers
          : null;
      await api.saveSettings({
        download: {
          ...prevDl,
          max_height: Number(maxHeight) || 1080,
        },
        ai: {
          transcription_engine: transcriptionEngine,
          language: aiLanguage,
          target: aiTarget,
          separate: aiSeparate,
          diarization: aiDiarization,
          diarization_max_speakers: validMaxSpeakers,
          device: aiDevice,
          gpu_tier: aiGpuTier,
          knowledge: aiKnowledge,
          // In Nonoka mode keep per-task llm_model blank so it strictly obeys Nonoka's global route!
          llm_model: engineBackend === "finesub" ? finesubLlmModel.trim() : "",
          correction_media: correctionMedia,
          correction_retrieval: correctionRetrieval,
          correction_difficulty: correctionDifficulty,
          correction_fast: correctionFast,
          correction_extra_style: correctionExtraStyle.trim(),
          correction_extra_info: correctionExtraInfo.trim(),
        },
        render: {
          ...prevRender,
          prefer_nvenc: preferNvenc,
          crf: Number(renderCrf) || 21,
          scale_height: Number(renderScaleHeight) || 0,
        },
        subtitle_style: {
          ...subtitleStyle,
          show_source_lane: subtitleStyle.ja.visible,
        },
        monitor: {
          poll_interval_minutes: Math.max(1, Math.min(1440, Math.round(Number(pollIntervalMin) || 15))),
          post_stream_cooldown_minutes: Math.max(0, Math.min(240, Math.round(Number(cooldownMin) || 0))),
        },
        notify: {
          telegram_bot_token: tgToken.trim(),
          telegram_chat_id: tgChatId.trim(),
          discord_webhook_url: discordUrl.trim(),
          generic_webhook_url: webhookUrl.trim(),
        },
      });
      await onRefreshSystem();
      onToast("已保存视频处理与通知设置");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleSaveNonokaModelRouting = async () => {
    setSavingNonokaSettings(true);
    try {
      const updates: Record<string, string | null> = {
        LLM_DEFAULT_PROVIDER: globalProvider || null,
        LLM_DEFAULT_MODEL: globalModel.trim() || null,
      };
      for (const [routeId, pair] of Object.entries(taskRouteEdits)) {
        const upper = routeId.toUpperCase();
        updates[`LLM_ROUTE_${upper}_PROVIDER`] = pair.provider || null;
        updates[`LLM_ROUTE_${upper}_MODEL`] = pair.model.trim() || null;
      }
      const snap = await api.updateNonokaSettings(updates);
      setNonokaSettings(snap);
      onToast("已严格同步写入 Nonoka Sub X 全局翻译模型配置");
    } catch (err) {
      onToast(`同步写入失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingNonokaSettings(false);
    }
  };

  const handleSelectGlobalProvider = (providerId: string) => {
    setGlobalProvider(providerId);
    const spec = nonokaSettings?.modelRouting.providers.find((p) => p.id === providerId);
    if (spec && spec.defaultModel) {
      setGlobalModel(spec.defaultModel);
    } else if (spec && spec.models.length > 0) {
      setGlobalModel(spec.models[0].id);
    }
  };

  const handleSyncNonokaCaps = async () => {
    setLoadingCaps(true);
    try {
      const caps = await api.getNonokaCapabilities();
      setNonokaCaps(caps);
      onToast(`已同步本机 Nonoka ${caps.transcription_engines.length} 个转写引擎`);
    } catch (err) {
      onToast(`读取 Nonoka 能力失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setLoadingCaps(false);
    }
  };

  const handleTestNotify = async () => {
    try {
      const res = await api.testNotify({
        telegram_bot_token: tgToken.trim(),
        telegram_chat_id: tgChatId.trim(),
        discord_webhook_url: discordUrl.trim(),
        generic_webhook_url: webhookUrl.trim(),
      });
      onToast(res.delivered.length > 0 ? `已保存并推送至：${res.delivered.join(", ")}` : "尚未配置推送渠道");
    } catch (err) {
      onToast(`推送失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleToggleAutostart = async () => {
    try {
      const res = await api.setAutostart(!autostartEnabled);
      setAutostartEnabled(res.enabled);
      onToast(res.enabled ? "已开启 Windows 开机自启" : "已关闭 Windows 开机自启");
    } catch (err) {
      onToast(`开机自启设置失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const selectedProviderSpec = nonokaSettings?.modelRouting.providers.find((p) => p.id === globalProvider);

  const engineOptions =
    nonokaCaps && nonokaCaps.transcription_engines.length > 0
      ? nonokaCaps.transcription_engines.map((e) => ({
          id: e.id,
          label: `${e.label || e.id} (${e.readiness?.ready ? "已就绪" : "需在 Nonoka 配置"})`,
        }))
      : DEFAULT_ASR_ENGINES;

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>模型、视频处理与系统设置</h2>
          <p className="md-card-subtitle">
            配置 Nonoka 全局翻译模型双向同步、语音转写与压制参数、审片推送通知及开机自启。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving} onClick={handleSave}>
          {saving ? "保存中..." : "保存处理与通知设置"}
        </button>
      </div>

      {/* 1. Strict Bidirectional Nonoka Global Translation Model Sync */}
      {engineBackend === "nonoka" ? (
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <div className="md-row-between" style={{ flexWrap: "wrap" }}>
            <div>
              <h3 className="md-card-title">1. 纠错与翻译 · 全局模型（与 Nonoka Sub X 严格双向同步）</h3>
              <p className="md-card-subtitle">
                直接读写本机 Nonoka Sub X 的提供商与模型配置（含本地 Antigravity / Codex / CodeBuddy CLI、Gemini、OpenAI、DeepSeek 等）。
              </p>
            </div>
            <div className="md-row">
              {nonokaSettings && (
                <span className={`md-status-pill ${nonokaSettings.llmReady ? "success" : "warning"}`}>
                  {nonokaSettings.llmReady ? "已就绪" : "需配置模型/凭据"}
                </span>
              )}
              <button
                type="button"
                className="md-btn tonal sm"
                disabled={loadingNonokaSettings}
                onClick={() => loadLiveNonokaSettings(false)}
              >
                <Icon name="refresh" size={15} className={loadingNonokaSettings ? "md-spin" : undefined} />
                从 Nonoka 刷新
              </button>
              <button
                type="button"
                className="md-btn filled sm"
                disabled={savingNonokaSettings || !nonokaSettings}
                onClick={handleSaveNonokaModelRouting}
              >
                {savingNonokaSettings ? "同步中..." : "同步保存至 Nonoka"}
              </button>
            </div>
          </div>

          {!nonokaSettings ? (
            <div className="md-row-between" style={{ flexWrap: "wrap" }}>
              <p className="md-card-subtitle">
                点击右上角「从 Nonoka 刷新」读取你本机 Nonoka Sub X 当前已配置的全局翻译模型。
              </p>
              <button type="button" className="md-btn text sm" onClick={onGoEnvironment}>
                前往环境配置检查 Nonoka 路径 →
              </button>
            </div>
          ) : (
            <>
              <div className="md-grid-2">
                <label className="md-field">
                  <span className="md-field-label">全局提供商（与 Nonoka 设置一致）</span>
                  <select
                    className="md-select"
                    value={globalProvider}
                    onChange={(e) => handleSelectGlobalProvider(e.target.value)}
                  >
                    <option value="">-- 请选择提供商 --</option>
                    {nonokaSettings.modelRouting.providers.map((p) => {
                      const suffix =
                        p.kind === "local"
                          ? p.available
                            ? "（本地 CLI · 已检测到）"
                            : "（本地 CLI · 未安装）"
                          : p.kind === "cloud"
                            ? p.available
                              ? "（已登录云端）"
                              : "（需登录云端）"
                            : p.keyConfigured
                              ? "（已配置 Key）"
                              : "（未配置）";
                      return (
                        <option key={p.id} value={p.id}>
                          {p.label} {suffix}
                        </option>
                      );
                    })}
                  </select>
                </label>

                <label className="md-field">
                  <span className="md-field-label">全局模型</span>
                  {selectedProviderSpec && selectedProviderSpec.mode === "select" ? (
                    <select
                      className="md-select"
                      value={globalModel}
                      onChange={(e) => setGlobalModel(e.target.value)}
                    >
                      {selectedProviderSpec.models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.label} · {m.id}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      className="md-input"
                      value={globalModel}
                      onChange={(e) => setGlobalModel(e.target.value)}
                      placeholder="输入该提供商的模型 ID"
                    />
                  )}
                </label>
              </div>

              {selectedProviderSpec?.note && (
                <p className="md-card-subtitle" style={{ marginTop: -4 }}>
                  提示：{selectedProviderSpec.note}
                </p>
              )}

              <div>
                <button
                  type="button"
                  className="md-btn text sm"
                  onClick={() => setShowTaskRoutes((v) => !v)}
                >
                  {showTaskRoutes ? "收起分阶段模型路由 ▲" : "展开分阶段模型路由（纠错/研究/知识库） ▼"}
                </button>
                {showTaskRoutes && (
                  <div className="md-grid-3" style={{ marginTop: 10 }}>
                    {nonokaSettings.modelRouting.taskRoutes.map((tr) => {
                      const pair = taskRouteEdits[tr.id] || { provider: "", model: "" };
                      const pSpec = nonokaSettings.modelRouting.providers.find((p) => p.id === pair.provider);
                      return (
                        <div
                          key={tr.id}
                          className="md-card"
                          style={{ padding: 12, display: "flex", flexDirection: "column", gap: 8 }}
                        >
                          <strong style={{ fontSize: 13 }}>{tr.label}</strong>
                          <select
                            className="md-select"
                            value={pair.provider}
                            onChange={(e) => {
                              const nextP = e.target.value;
                              const sp = nonokaSettings.modelRouting.providers.find((p) => p.id === nextP);
                              setTaskRouteEdits((prev) => ({
                                ...prev,
                                [tr.id]: { provider: nextP, model: sp?.defaultModel || "" },
                              }));
                            }}
                          >
                            <option value="">跟随全局模型</option>
                            {nonokaSettings.modelRouting.providers.map((p) => (
                              <option key={p.id} value={p.id}>
                                {p.label}
                              </option>
                            ))}
                          </select>
                          {pair.provider &&
                            (pSpec && pSpec.mode === "select" ? (
                              <select
                                className="md-select"
                                value={pair.model}
                                onChange={(e) =>
                                  setTaskRouteEdits((prev) => ({
                                    ...prev,
                                    [tr.id]: { ...pair, model: e.target.value },
                                  }))
                                }
                              >
                                {pSpec.models.map((m) => (
                                  <option key={m.id} value={m.id}>
                                    {m.label}
                                  </option>
                                ))}
                              </select>
                            ) : (
                              <input
                                className="md-input"
                                value={pair.model}
                                onChange={(e) =>
                                  setTaskRouteEdits((prev) => ({
                                    ...prev,
                                    [tr.id]: { ...pair, model: e.target.value },
                                  }))
                                }
                                placeholder="模型 ID"
                              />
                            ))}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      ) : (
        <div className="md-card outlined md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">当前外部引擎为 FineSub CLI</h3>
            <p className="md-card-subtitle">
              FineSub 纯命令行模式请在下方填写 `--llm-model` 或在 FineSub 工作目录的 `.env` 中配置 API Key；如需严格同步 Nonoka 全局翻译模型，请切换回 Nonoka Sub X。
            </p>
          </div>
          <button type="button" className="md-btn tonal sm" onClick={onGoEnvironment}>
            前往环境配置切换引擎
          </button>
        </div>
      )}

      {/* 2. Video Processing (ASR, Diarization, Rendering, Subtitle Style) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">2. 语音转写、分轨与压制参数</h3>
            <p className="md-card-subtitle">控制音频分离、转写引擎、分轨策略以及 FFmpeg 硬字幕压制画质。</p>
          </div>
          {engineBackend === "nonoka" && (
            <button
              type="button"
              className="md-btn tonal sm"
              disabled={loadingCaps || !system?.can_run_ai}
              onClick={handleSyncNonokaCaps}
            >
              <Icon name="refresh" size={15} className={loadingCaps ? "md-spin" : undefined} />
              {loadingCaps ? "读取中..." : "同步转写引擎就绪状态"}
            </button>
          )}
        </div>

        <div className="md-grid-3">
          {engineBackend === "nonoka" ? (
            <label className="md-field">
              <span className="md-field-label">语音转写引擎（ASR Engine）</span>
              <select
                className="md-select"
                value={transcriptionEngine}
                onChange={(e) => setTranscriptionEngine(e.target.value)}
              >
                {engineOptions.map((opt) => (
                  <option key={opt.id} value={opt.id}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <label className="md-field">
              <span className="md-field-label">FineSub `--llm-model` 模型名</span>
              <input
                className="md-input"
                value={finesubLlmModel}
                onChange={(e) => setFinesubLlmModel(e.target.value)}
                placeholder="留空走 FineSub 默认配置"
              />
            </label>
          )}

          <label className="md-field">
            <span className="md-field-label">流水线目标阶段</span>
            <select className="md-select" value={aiTarget} onChange={(e) => setAiTarget(e.target.value)}>
              <option value="final-srt">final-srt（听译 + 纠错润色成品）</option>
              <option value="translated-srt">translated-srt（初版听译）</option>
              <option value="raw-srt">raw-srt（仅原文转写不翻译）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">视频源语言</span>
            <select className="md-select" value={aiLanguage} onChange={(e) => setAiLanguage(e.target.value)}>
              <option value="ja">日语（ja）</option>
              <option value="en">英语（en）</option>
              <option value="ko">韩语（ko）</option>
              <option value="zh">中文（zh）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">LLM 纠错输入模式</span>
            <select
              className="md-select"
              value={correctionMedia}
              onChange={(e) => setCorrectionMedia(e.target.value)}
            >
              <option value="audio">audio（音频多模态听译纠错）</option>
              <option value="text">text（纯文本纠错）</option>
              <option value="video">video（视频画面多模态）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">资料检索模式（与 Nonoka 同步）</span>
            <select
              className="md-select"
              value={correctionRetrieval}
              onChange={(e) => setCorrectionRetrieval(e.target.value)}
            >
              <option value="none">none（关闭联网检索，最稳最快）</option>
              <option value="native">native（模型原生检索，适合 Antigravity CLI / Gemini）</option>
              <option value="local">local（本地外部检索，需 Exa / Tavily / Gemini Key）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">翻译纠错质量档位</span>
            <select
              className="md-select"
              value={correctionDifficulty}
              onChange={(e) => setCorrectionDifficulty(e.target.value)}
            >
              <option value="quality">quality（高质量精翻）</option>
              <option value="intermediate">intermediate（质量与速度平衡）</option>
              <option value="efficiency">efficiency（高速省额）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">快速纠错模式（Fast）</span>
            <select
              className="md-select"
              value={correctionFast}
              onChange={(e) => setCorrectionFast(e.target.value)}
            >
              <option value="auto">auto（自动按时长判断）</option>
              <option value="off">off（关闭快模式，逐窗精校）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">说话人分轨模式 / 人数上限</span>
            <div className="md-row" style={{ gap: 8 }}>
              <select
                className="md-select"
                style={{ flex: 1 }}
                value={aiDiarization}
                onChange={(e) => setAiDiarization(e.target.value)}
              >
                <option value="acoustics">acoustics（声学声纹分轨）</option>
                <option value="judge-text">judge-text（文本语义辅助分轨）</option>
                <option value="judge-audio">judge-audio（音频多模态校对分轨）</option>
                <option value="off">off（关闭分轨）</option>
              </select>
              <input
                type="number"
                min={1}
                max={32}
                className="md-input tabular-nums"
                style={{ width: 96 }}
                value={aiMaxSpeakers}
                onChange={(e) => setAiMaxSpeakers(e.target.value)}
                placeholder="人数自动"
                title="最大说话人数（1～32），留空自动识别"
              />
            </div>
          </label>

          <label className="md-field">
            <span className="md-field-label">推理设备与性能档位</span>
            <div className="md-row" style={{ gap: 8 }}>
              <select className="md-select" value={aiDevice} onChange={(e) => setAiDevice(e.target.value)}>
                <option value="cuda">CUDA GPU</option>
                <option value="cpu">CPU</option>
              </select>
              <select className="md-select" value={aiGpuTier} onChange={(e) => setAiGpuTier(e.target.value)}>
                <option value="auto">auto（自动检测）</option>
                <option value="entry">entry（轻量）</option>
                <option value="standard">standard（标准）</option>
                <option value="standard_large_vram">standard_large_vram（进阶）</option>
                <option value="high">high（高性能）</option>
                <option value="cpu">cpu</option>
              </select>
            </div>
          </label>

          <label className="md-field">
            <span className="md-field-label">VTB 术语知识库模式</span>
            <select className="md-select" value={aiKnowledge} onChange={(e) => setAiKnowledge(e.target.value)}>
              <option value="read">read（只读术语库）</option>
              <option value="update">update（自动沉淀新梗/人名）</option>
              <option value="none">none（关闭）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">下载最高清晰度 / 压制 CRF / 缩放</span>
            <div className="md-row" style={{ gap: 6 }}>
              <select
                className="md-select"
                value={maxHeight}
                onChange={(e) => setMaxHeight(Number(e.target.value))}
              >
                <option value={1080}>1080p</option>
                <option value={720}>720p</option>
                <option value={1440}>1440p</option>
              </select>
              <select
                className="md-select"
                value={renderCrf}
                onChange={(e) => setRenderCrf(Number(e.target.value))}
              >
                <option value={18}>CRF 18</option>
                <option value={21}>CRF 21</option>
                <option value={24}>CRF 24</option>
              </select>
              <select
                className="md-select"
                value={renderScaleHeight}
                onChange={(e) => setRenderScaleHeight(Number(e.target.value))}
              >
                <option value={0}>原画</option>
                <option value={1080}>1080p</option>
                <option value={720}>720p</option>
              </select>
            </div>
          </label>
        </div>

        <div className="md-grid-2">
          <label className="md-field">
            <span className="md-field-label">全局翻译风格指引（可选，同步 Nonoka `extra_style`）</span>
            <textarea
              className="md-textarea"
              rows={2}
              value={correctionExtraStyle}
              onChange={(e) => setCorrectionExtraStyle(e.target.value)}
              placeholder="例如：口语自然、贴近 VTB 熟肉语境，保留角色常用口癖与英文名"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">全局额外背景说明（可选，同步 Nonoka `extra_info`）</span>
            <textarea
              className="md-textarea"
              rows={2}
              value={correctionExtraInfo}
              onChange={(e) => setCorrectionExtraInfo(e.target.value)}
              placeholder="例如：所属企划/事务所背景、常见联动对象或梗说明（可留空）"
            />
          </label>
        </div>

        <div className="md-grid-2">
          <div
            className="md-card md-row-between"
            style={{
              padding: "12px 16px",
              borderRadius: 14,
              border: "1px solid var(--md-sys-color-outline-variant)",
            }}
          >
            <div>
              <div style={{ fontWeight: 600 }}>人声分离</div>
              <div className="md-card-subtitle">歌回 / BGM 降噪，听译前剥离伴奏</div>
            </div>
            <button
              type="button"
              className={`md-switch ${aiSeparate ? "checked" : ""}`}
              onClick={() => setAiSeparate(!aiSeparate)}
            />
          </div>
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
              <div className="md-card-subtitle">不支持硬件编码时自动降级 x264</div>
            </div>
            <button
              type="button"
              className={`md-switch ${preferNvenc ? "checked" : ""}`}
              onClick={() => setPreferNvenc(!preferNvenc)}
            />
          </div>
        </div>
      </div>

      {/* 3. Granular Subtitle Style & Position Editor (Figure 1 inspired) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">3. 字幕样式与位置精调</h3>
          <p className="md-card-subtitle">
            独立配置译文 / 原文显示开关、字体字号、B/I/U/S 字形、9 宫格对齐与边距位置、文字/描边/阴影颜色，并支持保存多套样式模板（点击右上角「保存处理与通知设置」生效）。
          </p>
        </div>
        <SubtitleStyleEditor value={subtitleStyle} onChange={setSubtitleStyle} onToast={onToast} />
      </div>

      {/* 4. Monitor Polling Interval & Cooldown (Hot-reloaded) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">4. 追更查询频率与下播缓冲</h3>
          <p className="md-card-subtitle">
            自定义自动检查 YouTube 频道新视频的时间间隔，保存后立即动态生效（无需重启软件）。
          </p>
        </div>
        <div className="md-grid-2">
          <div className="md-field">
            <span className="md-field-label">自动查询视频更新间隔（分钟，1～1440）</span>
            <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
              {[5, 10, 15, 30, 60].map((m) => (
                <button
                  key={m}
                  type="button"
                  className={`md-chip ${pollIntervalMin === m ? "selected" : ""}`}
                  style={{ height: 30, fontSize: 12 }}
                  onClick={() => setPollIntervalMin(m)}
                >
                  {m} 分钟
                </button>
              ))}
              <input
                type="number"
                min={1}
                max={1440}
                className="md-input tabular-nums"
                style={{ width: 92, padding: "5px 10px" }}
                value={pollIntervalMin}
                onChange={(e) => setPollIntervalMin(Math.max(1, Math.min(1440, Number(e.target.value) || 15)))}
              />
            </div>
          </div>

          <label className="md-field">
            <span className="md-field-label">直播结束后冷却缓冲时长（分钟，0～240，避开转码期）</span>
            <div className="md-row" style={{ gap: 8 }}>
              <input
                type="number"
                min={0}
                max={240}
                className="md-input tabular-nums"
                style={{ width: 110 }}
                value={cooldownMin}
                onChange={(e) => setCooldownMin(Math.max(0, Math.min(240, Number(e.target.value) || 0)))}
              />
              <span className="md-card-subtitle">设为 0 表示下播后立即可抓取</span>
            </div>
          </label>
        </div>
      </div>

      {/* 5. Review Push Notifications & Windows Autostart */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">5. 审片推送通知与系统启动</h3>
            <p className="md-card-subtitle">
              成品进入「待审片」状态时自动向手机/桌面端发送抽样字幕提醒，支持一键测试连通性。
            </p>
          </div>
          <button type="button" className="md-btn tonal sm" onClick={handleTestNotify}>
            发送测试推送
          </button>
        </div>

        <div className="md-grid-2">
          <label className="md-field">
            <span className="md-field-label">Telegram Bot Token</span>
            <input className="md-input" placeholder="123456:ABC-DEF..." value={tgToken} onChange={(e) => setTgToken(e.target.value)} />
          </label>
          <label className="md-field">
            <span className="md-field-label">Telegram Chat ID</span>
            <input className="md-input" placeholder="例如 987654321" value={tgChatId} onChange={(e) => setTgChatId(e.target.value)} />
          </label>
          <label className="md-field">
            <span className="md-field-label">Discord Webhook URL</span>
            <input className="md-input" placeholder="https://discord.com/api/webhooks/..." value={discordUrl} onChange={(e) => setDiscordUrl(e.target.value)} />
          </label>
          <label className="md-field">
            <span className="md-field-label">通用 Webhook（飞书 / 钉钉 / 企业微信等）</span>
            <input className="md-input" placeholder="https://..." value={webhookUrl} onChange={(e) => setWebhookUrl(e.target.value)} />
          </label>
        </div>

        {autostartSupported && (
          <div className="md-row-between" style={{ paddingTop: 6, borderTop: "1px solid var(--md-sys-color-outline-variant)" }}>
            <div>
              <div style={{ fontWeight: 600 }}>Windows 开机自启</div>
              <div className="md-card-subtitle">系统登录后自动启动托盘常驻追更（无黑框）</div>
            </div>
            <button
              type="button"
              className={`md-switch ${autostartEnabled ? "checked" : ""}`}
              onClick={handleToggleAutostart}
            />
          </div>
        )}
      </div>
    </div>
  );
};
