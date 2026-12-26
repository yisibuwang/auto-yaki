import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  EngineBackend,
  NonokaCapabilities,
  NonokaSettingsSnapshot,
  SystemStatus,
} from "../api/types";
import { Icon } from "../components/Icon";
import { MdSwitch } from "../components/MdSwitch";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onGoEnvironment: () => void;
  onGoSubtitle?: () => void;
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
  onGoSubtitle,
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
  const [chunkMode, setChunkMode] = useState<"auto" | "custom" | "off">("auto");
  const [chunkMinutes, setChunkMinutes] = useState(20);

  // 2a. YouTube download controls (yt-dlp quality, size cap & speed)
  const [maxHeight, setMaxHeight] = useState(1080);
  const [maxFps, setMaxFps] = useState(0);
  const [codecPreference, setCodecPreference] = useState<"auto" | "compact" | "h264" | "vp9" | "av1">("auto");
  const [audioQuality, setAudioQuality] = useState<"best" | "128k">("best");
  const [maxFilesizeMb, setMaxFilesizeMb] = useState(0);
  const [concurrentFragments, setConcurrentFragments] = useState(4);
  const [limitRate, setLimitRate] = useState("");
  const [dlExtraArgs, setDlExtraArgs] = useState("");

  // 2b. Monitor polling interval & post-stream cooldown (hot-reloaded)
  const [pollIntervalMin, setPollIntervalMin] = useState(15);
  const [cooldownMin, setCooldownMin] = useState(20);

  // 2c. Configurable Timeouts & Exponential Backoff Auto-Retry
  const [dlStallMin, setDlStallMin] = useState(15);
  const [dlMaxMin, setDlMaxMin] = useState(240);
  const [renderStallMin, setRenderStallMin] = useState(15);
  const [renderMaxMin, setRenderMaxMin] = useState(360);
  const [uploadMaxMin, setUploadMaxMin] = useState(360);

  const [retryEnabled, setRetryEnabled] = useState(true);
  const [retryMaxAttempts, setRetryMaxAttempts] = useState(2);
  const [retryBaseDelaySec, setRetryBaseDelaySec] = useState(60);
  const [retryMaxDelaySec, setRetryMaxDelaySec] = useState(1800);

  // 3. Notifications & Windows Autostart
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [discordUrl, setDiscordUrl] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [notifyOnReview, setNotifyOnReview] = useState(true);
  const [notifyOnUploadSuccess, setNotifyOnUploadSuccess] = useState(true);
  const [notifyOnUploadFailure, setNotifyOnUploadFailure] = useState(true);
  const [autostartSupported, setAutostartSupported] = useState(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testingNotify, setTestingNotify] = useState(false);
  const [togglingAutostart, setTogglingAutostart] = useState(false);

  const hydrateSettings = useCallback((s: Record<string, unknown>) => {
    const dl = (s.download as Record<string, unknown>) || {};
    const ai = (s.ai as Record<string, unknown>) || {};
    const mn = (s.monitor as Record<string, unknown>) || {};
    const to = (s.timeouts as Record<string, unknown>) || {};
    const rt = (s.retry as Record<string, unknown>) || {};
    const nt = (s.notify as Record<string, unknown>) || {};

    setMaxHeight(dl.max_height !== undefined ? Number(dl.max_height) : 1080);
    setMaxFps(dl.max_fps !== undefined ? Number(dl.max_fps) : 0);
    const cp = String(dl.codec_preference || "auto").toLowerCase();
    setCodecPreference(
      cp === "compact" || cp === "h264" || cp === "vp9" || cp === "av1" ? cp : "auto"
    );
    setAudioQuality(String(dl.audio_quality || "best").toLowerCase() === "128k" ? "128k" : "best");
    setMaxFilesizeMb(dl.max_filesize_mb !== undefined ? Math.max(0, Number(dl.max_filesize_mb) || 0) : 0);
    setConcurrentFragments(
      dl.concurrent_fragments !== undefined
        ? Math.max(1, Math.min(16, Number(dl.concurrent_fragments) || 4))
        : 4
    );
    setLimitRate(String(dl.limit_rate || ""));
    setDlExtraArgs(String(dl.extra_args || ""));

    setTranscriptionEngine(String(ai.transcription_engine || "finesub"));
    setAiLanguage(String(ai.language || "ja"));
    setAiTarget(String(ai.target || "final-srt"));
    setAiSeparate(ai.separate !== false);
    setAiDiarization(String(ai.diarization || "acoustics"));
    setAiMaxSpeakers(
      ai.diarization_max_speakers != null && ai.diarization_max_speakers !== ""
        ? String(ai.diarization_max_speakers)
        : ""
    );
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
    const cm = String(ai.chunk_mode || "auto");
    setChunkMode(cm === "custom" || cm === "off" ? cm : "auto");
    setChunkMinutes(Math.max(5, Math.min(180, Number(ai.chunk_minutes) || 20)));

    setPollIntervalMin(Number(mn.poll_interval_minutes) || 15);
    setCooldownMin(mn.post_stream_cooldown_minutes !== undefined ? Number(mn.post_stream_cooldown_minutes) : 20);

    setDlStallMin(to.download_stall_minutes !== undefined ? Number(to.download_stall_minutes) : 15);
    setDlMaxMin(to.download_max_minutes !== undefined ? Number(to.download_max_minutes) : 240);
    setRenderStallMin(to.render_stall_minutes !== undefined ? Number(to.render_stall_minutes) : 15);
    setRenderMaxMin(to.render_max_minutes !== undefined ? Number(to.render_max_minutes) : 360);
    setUploadMaxMin(to.upload_max_minutes !== undefined ? Number(to.upload_max_minutes) : 360);

    setRetryEnabled(rt.enabled !== false);
    setRetryMaxAttempts(rt.max_attempts !== undefined ? Number(rt.max_attempts) : 2);
    setRetryBaseDelaySec(rt.base_delay_sec !== undefined ? Number(rt.base_delay_sec) : 60);
    setRetryMaxDelaySec(rt.max_delay_sec !== undefined ? Number(rt.max_delay_sec) : 1800);

    setTgToken(String(nt.telegram_bot_token || ""));
    setTgChatId(String(nt.telegram_chat_id || ""));
    setDiscordUrl(String(nt.discord_webhook_url || ""));
    setWebhookUrl(String(nt.generic_webhook_url || ""));
    setNotifyOnReview(nt.notify_on_review !== false);
    setNotifyOnUploadSuccess(nt.notify_on_upload_success !== false);
    setNotifyOnUploadFailure(nt.notify_on_upload_failure !== false);
  }, []);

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
        hydrateSettings(s);
        setSettingsLoaded(true);
      })
      .catch(() => {
        onToast("读取设置失败，请稍后刷新页面重试");
      });
  }, [hydrateSettings, onToast]);

  const handleSave = async () => {
    setSaving(true);
    try {
      // Preserve `download.*` managed on EnvironmentPage (render & subtitle_style live on SubtitleRenderPage)
      const latest = await api.getSettings();
      const prevDl = (latest.download as Record<string, unknown>) || {};
      const parsedMaxSpeakers = aiMaxSpeakers.trim() ? Number(aiMaxSpeakers.trim()) : null;
      const validMaxSpeakers =
        parsedMaxSpeakers !== null && Number.isInteger(parsedMaxSpeakers) && parsedMaxSpeakers >= 1 && parsedMaxSpeakers <= 32
          ? parsedMaxSpeakers
          : null;
      const saved = await api.saveSettings({
        download: {
          ...prevDl,
          max_height: maxHeight <= 0 ? 0 : Math.max(144, Math.min(4320, Math.round(Number(maxHeight) || 1080))),
          max_fps: maxFps <= 0 ? 0 : Math.max(15, Math.min(120, Math.round(Number(maxFps) || 0))),
          codec_preference: codecPreference,
          audio_quality: audioQuality,
          max_filesize_mb: Math.max(0, Math.min(102400, Math.round(Number(maxFilesizeMb) || 0))),
          concurrent_fragments: Math.max(1, Math.min(16, Math.round(Number(concurrentFragments) || 4))),
          limit_rate: limitRate.trim(),
          extra_args: dlExtraArgs.trim(),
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
          chunk_mode: chunkMode,
          chunk_minutes: Math.max(5, Math.min(180, Math.round(Number(chunkMinutes) || 20))),
        },
        monitor: {
          poll_interval_minutes: Math.max(1, Math.min(1440, Math.round(Number(pollIntervalMin) || 15))),
          post_stream_cooldown_minutes: Math.max(0, Math.min(240, Math.round(Number(cooldownMin) || 0))),
        },
        timeouts: {
          download_stall_minutes: Math.max(0, Math.min(720, Math.round(Number(dlStallMin) || 0))),
          download_max_minutes: Math.max(0, Math.min(2880, Math.round(Number(dlMaxMin) || 0))),
          render_stall_minutes: Math.max(0, Math.min(720, Math.round(Number(renderStallMin) || 0))),
          render_max_minutes: Math.max(0, Math.min(2880, Math.round(Number(renderMaxMin) || 0))),
          upload_max_minutes: Math.max(0, Math.min(2880, Math.round(Number(uploadMaxMin) || 0))),
        },
        retry: {
          enabled: retryEnabled,
          max_attempts: retryEnabled
            ? Math.max(1, Math.min(5, Math.round(Number(retryMaxAttempts) || 2)))
            : Math.max(0, Math.min(5, Math.round(Number(retryMaxAttempts) || 0))),
          base_delay_sec: Math.max(10, Math.min(3600, Math.round(Number(retryBaseDelaySec) || 60))),
          max_delay_sec: Math.max(60, Math.min(86400, Math.round(Number(retryMaxDelaySec) || 1800))),
        },
        notify: {
          telegram_bot_token: tgToken.trim(),
          telegram_chat_id: tgChatId.trim(),
          discord_webhook_url: discordUrl.trim(),
          generic_webhook_url: webhookUrl.trim(),
          notify_on_review: notifyOnReview,
          notify_on_upload_success: notifyOnUploadSuccess,
          notify_on_upload_failure: notifyOnUploadFailure,
        },
      });
      hydrateSettings(saved);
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
    } else {
      setGlobalModel("");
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
    if (testingNotify) return;
    setTestingNotify(true);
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
    } finally {
      setTestingNotify(false);
    }
  };

  const handleToggleAutostart = async () => {
    if (togglingAutostart) return;
    setTogglingAutostart(true);
    try {
      const res = await api.setAutostart(!autostartEnabled);
      setAutostartEnabled(res.enabled);
      onToast(res.enabled ? "已开启 Windows 开机自启" : "已关闭 Windows 开机自启");
    } catch (err) {
      onToast(`开机自启设置失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setTogglingAutostart(false);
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
        <button className="md-btn filled" disabled={saving || !settingsLoaded} onClick={handleSave}>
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
                      {globalModel &&
                        !selectedProviderSpec.models.some((m) => m.id === globalModel) && (
                          <option value={globalModel}>{globalModel}（当前配置）</option>
                        )}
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
                                [tr.id]: {
                                  provider: nextP,
                                  model: sp?.defaultModel || sp?.models[0]?.id || "",
                                },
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
                                {pair.model &&
                                  !pSpec.models.some((m) => m.id === pair.model) && (
                                    <option value={pair.model}>{pair.model}（当前配置）</option>
                                  )}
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
              FineSub 纯命令行模式请在下方填写 <code>--llm-model</code> 或在 FineSub 工作目录的 <code>.env</code> 中配置 API Key；如需严格同步 Nonoka 全局翻译模型，请切换回 Nonoka Sub X。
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

        {/* Cross-Engine Adaptive Chunking & Risk Advisory */}
        {(() => {
          const activeEngineKey = engineBackend === "finesub" ? "finesub-cli" : transcriptionEngine || "finesub";
          const prof = system?.ai_engine_profiles?.[activeEngineKey];
          const autoMin = prof?.recommended_chunk_minutes ?? 30;
          return (
            <div
              className="md-card"
              style={{
                padding: 14,
                borderRadius: 14,
                border: "1px solid var(--md-sys-color-outline-variant)",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
                <div>
                  <div style={{ fontWeight: 600, fontSize: 14 }}>
                    超长视频自动分段听译与断点拼接（全引擎通用防护）
                  </div>
                  <div className="md-card-subtitle">
                    {prof
                      ? `${prof.label}：${prof.risk_note}`
                      : "超过单段上限时，按静音停顿自动切分无损音频分段送入引擎，完成后无缝拼接字幕并逐片缓存断点。"}
                  </div>
                </div>
                <span className="md-status-pill primary tabular-nums">
                  {chunkMode === "off"
                    ? "已关闭分段"
                    : chunkMode === "custom"
                      ? `自定义 ${chunkMinutes} 分钟/段`
                      : `自动 ${autoMin} 分钟/段`}
                </span>
              </div>

              <div className="md-row" style={{ flexWrap: "wrap", gap: 10, alignItems: "center" }}>
                <div className="md-btn-group" role="group" aria-label="超长视频分段策略">
                  <button
                    type="button"
                    aria-pressed={chunkMode === "auto"}
                    className={`md-btn-group-item ${chunkMode === "auto" ? "active" : ""}`}
                    onClick={() => setChunkMode("auto")}
                  >
                    {chunkMode === "auto" && <Icon name="check" size={15} />}
                    按引擎自动分段（{autoMin} 分钟）
                  </button>
                  <button
                    type="button"
                    aria-pressed={chunkMode === "custom"}
                    className={`md-btn-group-item ${chunkMode === "custom" ? "active" : ""}`}
                    onClick={() => {
                      if (chunkMode !== "custom" && (!chunkMinutes || chunkMinutes < 5)) {
                        setChunkMinutes(autoMin);
                      }
                      setChunkMode("custom");
                    }}
                  >
                    {chunkMode === "custom" && <Icon name="check" size={15} />}
                    自定义时长
                  </button>
                  <button
                    type="button"
                    aria-pressed={chunkMode === "off"}
                    className={`md-btn-group-item ${chunkMode === "off" ? "active" : ""}`}
                    onClick={() => setChunkMode("off")}
                  >
                    {chunkMode === "off" && <Icon name="check" size={15} />}
                    整段不分片
                  </button>
                </div>

                {chunkMode === "custom" && (
                  <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
                    {[15, 20, 25, 30, 45, 60].map((m) => (
                      <button
                        key={m}
                        type="button"
                        aria-pressed={chunkMinutes === m}
                        className={`md-chip ${chunkMinutes === m ? "selected" : ""}`}
                        style={{ height: 28, fontSize: 12 }}
                        onClick={() => setChunkMinutes(m)}
                      >
                        {m} 分钟
                      </button>
                    ))}
                    <input
                      type="number"
                      min={5}
                      max={180}
                      className="md-input tabular-nums"
                      style={{ width: 82, padding: "4px 8px" }}
                      value={chunkMinutes || ""}
                      onChange={(e) => setChunkMinutes(Number(e.target.value))}
                      onBlur={() => setChunkMinutes((v) => Math.max(5, Math.min(180, Math.round(Number(v) || 20))))}
                    />
                  </div>
                )}
              </div>
            </div>
          );
        })()}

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
              <span className="md-field-label">FineSub <code>--llm-model</code> 模型名</span>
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

          <div className="md-field">
            <span className="md-field-label">说话人分轨模式 / 人数上限</span>
            <div className="md-row" style={{ gap: 8 }}>
              <select
                className="md-select"
                aria-label="说话人分轨模式"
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
                aria-label="最大说话人数"
                className="md-input tabular-nums"
                style={{ width: 96 }}
                value={aiMaxSpeakers}
                onChange={(e) => setAiMaxSpeakers(e.target.value)}
                placeholder="人数自动"
                title="最大说话人数（1～32），留空自动识别"
              />
            </div>
          </div>

          <div className="md-field">
            <span className="md-field-label">推理设备与性能档位</span>
            <div className="md-row" style={{ gap: 8 }}>
              <select className="md-select" aria-label="推理设备" value={aiDevice} onChange={(e) => setAiDevice(e.target.value)}>
                <option value="cuda">CUDA GPU</option>
                <option value="cpu">CPU</option>
              </select>
              <select className="md-select" aria-label="GPU 性能档位" value={aiGpuTier} onChange={(e) => setAiGpuTier(e.target.value)}>
                <option value="auto">auto（自动检测）</option>
                <option value="entry">entry（轻量）</option>
                <option value="standard">standard（标准）</option>
                <option value="standard_large_vram">standard_large_vram（进阶）</option>
                <option value="high">high（高性能）</option>
                <option value="cpu">cpu</option>
              </select>
            </div>
          </div>

          <label className="md-field">
            <span className="md-field-label">VTB 术语知识库模式</span>
            <select className="md-select" value={aiKnowledge} onChange={(e) => setAiKnowledge(e.target.value)}>
              <option value="read">read（只读术语库）</option>
              <option value="update">update（自动沉淀新梗/人名）</option>
              <option value="none">none（关闭）</option>
            </select>
          </label>
        </div>

        <div className="md-grid-2">
          <label className="md-field">
            <span className="md-field-label">全局翻译风格指引（可选，同步 Nonoka <code>extra_style</code>）</span>
            <textarea
              className="md-textarea"
              rows={2}
              value={correctionExtraStyle}
              onChange={(e) => setCorrectionExtraStyle(e.target.value)}
              placeholder="例如：口语自然、贴近 VTB 熟肉语境，保留角色常用口癖与英文名"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">全局额外背景说明（可选，同步 Nonoka <code>extra_info</code>）</span>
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
            <MdSwitch
              checked={aiSeparate}
              label="开启人声分离"
              onChange={() => setAiSeparate(!aiSeparate)}
            />
          </div>
          {onGoSubtitle && (
            <div
              className="md-card md-row-between"
              style={{
                padding: "12px 16px",
                borderRadius: 14,
                border: "1px solid var(--md-sys-color-outline-variant)",
              }}
            >
              <div>
                <div style={{ fontWeight: 600 }}>硬字幕压制参数、体积预估与样式精调</div>
                <div className="md-card-subtitle">已独立至左侧「字幕压制」选项卡，支持实时预估压制大小</div>
              </div>
              <button type="button" className="md-btn tonal sm" onClick={onGoSubtitle}>
                前往字幕压制 →
              </button>
            </div>
          )}
        </div>
      </div>

      {/* 3. YouTube 原视频下载参数与体积控制 */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">3. YouTube 原视频下载参数与体积控制（yt-dlp）</h3>
            <p className="md-card-subtitle">
              控制原片清晰度、帧率、编码体积策略、目标大小上限及下载并发/限速；设置上限体积时会自动挑选合适流并逐级回退，避免下载过大原片占满磁盘。
            </p>
          </div>
          <span className="md-status-pill neutral tabular-nums">
            {maxHeight > 0 ? `≤ ${maxHeight}p` : "最高原画"}
            {maxFps > 0 ? ` · ≤ ${maxFps}fps` : ""}
            {maxFilesizeMb > 0 ? ` · ≤ ${maxFilesizeMb} MB` : ""}
          </span>
        </div>

        <div className="md-grid-3">
          <label className="md-field">
            <span className="md-field-label">最高分辨率</span>
            <select
              className="md-select"
              value={maxHeight}
              onChange={(e) => setMaxHeight(Number(e.target.value))}
            >
              <option value={0}>不限（最高原画）</option>
              <option value={2160}>2160p（4K）</option>
              <option value={1440}>1440p（2K）</option>
              <option value={1080}>1080p（推荐）</option>
              <option value={720}>720p（省空间 / 快速）</option>
              <option value={480}>480p（极省流量）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">最高帧率上限</span>
            <select
              className="md-select"
              value={maxFps}
              onChange={(e) => setMaxFps(Number(e.target.value))}
            >
              <option value={0}>不限（原片帧率）</option>
              <option value={60}>最高 60 fps</option>
              <option value={30}>最高 30 fps（杂谈/歌回极省体积）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">视频编码与体积策略</span>
            <select
              className="md-select"
              value={codecPreference}
              onChange={(e) =>
                setCodecPreference(e.target.value as "auto" | "compact" | "h264" | "vp9" | "av1")
              }
            >
              <option value="auto">自动平衡（默认最佳画质）</option>
              <option value="compact">体积优先（优先小体积 AV1 / VP9）</option>
              <option value="h264">H.264 / AVC（解码最快、兼容性最佳）</option>
              <option value="vp9">VP9（画质与体积均衡）</option>
              <option value="av1">AV1（同画质体积最小）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">音频流质量</span>
            <select
              className="md-select"
              value={audioQuality}
              onChange={(e) => setAudioQuality(e.target.value as "best" | "128k")}
            >
              <option value="best">最佳音质（推荐，利于 AI 听译）</option>
              <option value="128k">标准音质（≤128k，进一步省体积）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">单视频目标体积上限（MB，0=不限）</span>
            <input
              type="number"
              min={0}
              max={102400}
              step={100}
              className="md-input tabular-nums"
              value={Number.isNaN(maxFilesizeMb) ? "" : maxFilesizeMb}
              onChange={(e) => {
                const raw = e.target.value;
                setMaxFilesizeMb(raw === "" ? NaN : Number(raw));
              }}
              onBlur={() =>
                setMaxFilesizeMb((v) =>
                  Number.isFinite(v) ? Math.max(0, Math.min(102400, Math.round(v))) : 0
                )
              }
              placeholder="0 表示不限，例如 1500"
            />
          </label>

          <label className="md-field">
            <span className="md-field-label">分片并发数（-N，1～16）</span>
            <input
              type="number"
              min={1}
              max={16}
              className="md-input tabular-nums"
              value={Number.isNaN(concurrentFragments) ? "" : concurrentFragments}
              onChange={(e) => {
                const raw = e.target.value;
                setConcurrentFragments(raw === "" ? NaN : Number(raw));
              }}
              onBlur={() =>
                setConcurrentFragments((v) =>
                  Number.isFinite(v) ? Math.max(1, Math.min(16, Math.round(v))) : 4
                )
              }
            />
          </label>

          <label className="md-field">
            <span className="md-field-label">下载限速（留空不限，如 5M / 10M / 800K）</span>
            <input
              className="md-input tabular-nums"
              value={limitRate}
              onChange={(e) => setLimitRate(e.target.value)}
              placeholder="留空不限速，例如 8M"
            />
          </label>

          <label className="md-field md-col-span-2">
            <span className="md-field-label">高级自定义 yt-dlp 参数（可选，自动屏蔽 --exec / -o 等危险项）</span>
            <input
              className="md-input"
              value={dlExtraArgs}
              onChange={(e) => setDlExtraArgs(e.target.value)}
              placeholder="例如：--sleep-requests 1 --retries 10（一般留空即可）"
            />
          </label>
        </div>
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
                  aria-pressed={pollIntervalMin === m}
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
                value={pollIntervalMin || ""}
                onChange={(e) => setPollIntervalMin(Number(e.target.value))}
                onBlur={() => setPollIntervalMin((v) => Math.max(1, Math.min(1440, Math.round(Number(v) || 15))))}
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
                value={Number.isNaN(cooldownMin) ? "" : cooldownMin}
                onChange={(e) => setCooldownMin(e.target.value === "" ? NaN : Number(e.target.value))}
                onBlur={() =>
                  setCooldownMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(240, Math.round(v))) : 0))
                }
              />
              <span className="md-card-subtitle">设为 0 表示下播后立即可抓取</span>
            </div>
          </label>
        </div>
      </div>

      {/* 5. Timeouts & Automatic Exponential-Backoff Retry */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div>
          <h3 className="md-card-title">5. 任务超时时长与失败自动重试（指数退避）</h3>
          <p className="md-card-subtitle">
            下载与压制采用「防卡死超时 + 总时长上限」双保险：只要还在正常产出进度就不会误杀；任意项填 0 表示不限制。
          </p>
        </div>

        <div className="md-grid-3">
          <label className="md-field">
            <span className="md-field-label">下载防卡死超时（分钟，0=关闭）</span>
            <input
              type="number"
              min={0}
              max={720}
              className="md-input tabular-nums"
              value={Number.isNaN(dlStallMin) ? "" : dlStallMin}
              onChange={(e) => setDlStallMin(e.target.value === "" ? NaN : Number(e.target.value))}
              onBlur={() =>
                setDlStallMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(720, Math.round(v))) : 0))
              }
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">下载总时长上限（分钟，0=不限）</span>
            <input
              type="number"
              min={0}
              max={2880}
              className="md-input tabular-nums"
              value={Number.isNaN(dlMaxMin) ? "" : dlMaxMin}
              onChange={(e) => setDlMaxMin(e.target.value === "" ? NaN : Number(e.target.value))}
              onBlur={() =>
                setDlMaxMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(2880, Math.round(v))) : 0))
              }
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">B 站投稿总时长上限（分钟，0=不限）</span>
            <input
              type="number"
              min={0}
              max={2880}
              className="md-input tabular-nums"
              value={Number.isNaN(uploadMaxMin) ? "" : uploadMaxMin}
              onChange={(e) => setUploadMaxMin(e.target.value === "" ? NaN : Number(e.target.value))}
              onBlur={() =>
                setUploadMaxMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(2880, Math.round(v))) : 0))
              }
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">压制防卡死超时（分钟，0=关闭）</span>
            <input
              type="number"
              min={0}
              max={720}
              className="md-input tabular-nums"
              value={Number.isNaN(renderStallMin) ? "" : renderStallMin}
              onChange={(e) => setRenderStallMin(e.target.value === "" ? NaN : Number(e.target.value))}
              onBlur={() =>
                setRenderStallMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(720, Math.round(v))) : 0))
              }
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">压制总时长上限（分钟，0=不限）</span>
            <input
              type="number"
              min={0}
              max={2880}
              className="md-input tabular-nums"
              value={Number.isNaN(renderMaxMin) ? "" : renderMaxMin}
              onChange={(e) => setRenderMaxMin(e.target.value === "" ? NaN : Number(e.target.value))}
              onBlur={() =>
                setRenderMaxMin((v) => (Number.isFinite(v) ? Math.max(0, Math.min(2880, Math.round(v))) : 0))
              }
            />
          </label>
        </div>

        <div
          style={{
            paddingTop: 12,
            borderTop: "1px solid var(--md-sys-color-outline-variant)",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>开启临时失败自动重试（指数退避 + 原地断点续跑）</div>
              <div className="md-card-subtitle">
                遇到网络波动、代理 EOF、503 或云端 14001 时自动按倍增间隔重试（继承 Nonoka 缓存）；为防重复投稿，B 站上传失败不会自动重传。
              </div>
            </div>
            <MdSwitch
              checked={retryEnabled}
              label="开启临时失败自动重试"
              onChange={() => setRetryEnabled(!retryEnabled)}
            />
          </div>

          {retryEnabled && (
            <div className="md-grid-3">
              <label className="md-field">
                <span className="md-field-label">每阶段最多自动重试次数（1～5）</span>
                <input
                  type="number"
                  min={1}
                  max={5}
                  className="md-input tabular-nums"
                  value={retryMaxAttempts || ""}
                  onChange={(e) => setRetryMaxAttempts(Number(e.target.value))}
                  onBlur={() => setRetryMaxAttempts((v) => Math.max(1, Math.min(5, Math.round(Number(v) || 2))))}
                />
              </label>
              <label className="md-field">
                <span className="md-field-label">首次退避等待（秒，后续翻倍）</span>
                <input
                  type="number"
                  min={10}
                  max={3600}
                  className="md-input tabular-nums"
                  value={retryBaseDelaySec || ""}
                  onChange={(e) => setRetryBaseDelaySec(Number(e.target.value))}
                  onBlur={() => setRetryBaseDelaySec((v) => Math.max(10, Math.min(3600, Math.round(Number(v) || 60))))}
                />
              </label>
              <label className="md-field">
                <span className="md-field-label">单次最长退避上限（秒）</span>
                <input
                  type="number"
                  min={60}
                  max={86400}
                  className="md-input tabular-nums"
                  value={retryMaxDelaySec || ""}
                  onChange={(e) => setRetryMaxDelaySec(Number(e.target.value))}
                  onBlur={() => setRetryMaxDelaySec((v) => Math.max(60, Math.min(86400, Math.round(Number(v) || 1800))))}
                />
              </label>
            </div>
          )}
        </div>
      </div>

      {/* 6. Push Notifications (Review + Bilibili Upload Result) & Windows Autostart */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">6. 审片与 B 站投稿结果推送通知</h3>
            <p className="md-card-subtitle">
              支持在成品待审、B 站投稿成功（附 BVID 链接）或投稿失败时自动推送提醒，支持一键测试连通性。
            </p>
          </div>
          <button type="button" className="md-btn tonal sm" disabled={testingNotify} onClick={handleTestNotify}>
            {testingNotify ? "推送中..." : "发送测试推送"}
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

        <div className="md-grid-3">
          <div
            className="md-card md-row-between"
            style={{ padding: "10px 14px", borderRadius: 12, border: "1px solid var(--md-sys-color-outline-variant)" }}
          >
            <div>
              <div style={{ fontWeight: 600, fontSize: 13 }}>进入审片台通知</div>
              <div className="md-card-subtitle" style={{ fontSize: 11.5 }}>附抽样双语字幕</div>
            </div>
            <MdSwitch
              checked={notifyOnReview}
              label="进入审片台通知"
              onChange={() => setNotifyOnReview(!notifyOnReview)}
            />
          </div>
          <div
            className="md-card md-row-between"
            style={{ padding: "10px 14px", borderRadius: "var(--md-sys-shape-md)", border: "1px solid var(--md-sys-color-outline-variant)" }}
          >
            <div>
              <div style={{ fontWeight: 600, fontSize: 13 }}>B 站投稿成功通知</div>
              <div className="md-card-subtitle" style={{ fontSize: 11.5 }}>附 BVID 与稿件链接</div>
            </div>
            <MdSwitch
              checked={notifyOnUploadSuccess}
              label="B 站投稿成功通知"
              onChange={() => setNotifyOnUploadSuccess(!notifyOnUploadSuccess)}
            />
          </div>
          <div
            className="md-card md-row-between"
            style={{ padding: "10px 14px", borderRadius: "var(--md-sys-shape-md)", border: "1px solid var(--md-sys-color-outline-variant)" }}
          >
            <div>
              <div style={{ fontWeight: 600, fontSize: 13 }}>B 站投稿失败通知</div>
              <div className="md-card-subtitle" style={{ fontSize: 11.5 }}>第一时间推送失败原因</div>
            </div>
            <MdSwitch
              checked={notifyOnUploadFailure}
              label="B 站投稿失败通知"
              onChange={() => setNotifyOnUploadFailure(!notifyOnUploadFailure)}
            />
          </div>
        </div>

        {autostartSupported && (
          <div className="md-row-between" style={{ paddingTop: 6, borderTop: "1px solid var(--md-sys-color-outline-variant)" }}>
            <div>
              <div style={{ fontWeight: 600 }}>Windows 开机自启</div>
              <div className="md-card-subtitle">系统登录后自动启动托盘常驻追更（无黑框）</div>
            </div>
            <MdSwitch
              checked={autostartEnabled}
              disabled={togglingAutostart}
              label="Windows 开机自启"
              onChange={handleToggleAutostart}
            />
          </div>
        )}
      </div>
    </div>
  );
};
