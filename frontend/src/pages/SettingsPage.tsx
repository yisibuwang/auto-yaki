import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { CookieStatusItem, NonokaCapabilities, SystemStatus, ToolCatalogItem } from "../api/types";
import { Icon } from "../components/Icon";
import { NonokaStatusPill } from "../components/StatusPill";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onToast: (msg: string) => void;
}

const DEFAULT_ASR_ENGINES = [
  { id: "finesub", label: "FineSub 本地 Whisper 工程（推荐 / 4GB 显存支持）" },
  { id: "moss-local", label: "MOSS Local 本地语音模型（0.9B）" },
  { id: "gemini-35t", label: "Gemini 3.5 Transcribe（云端 API）" },
  { id: "mai2", label: "MAI-Transcribe-2.5（云端 API）" },
  { id: "scribe", label: "ElevenLabs Scribe v3（云端 API）" },
  { id: "moss-pro", label: "MOSS Pro（云端 API）" },
];

export const SettingsPage: React.FC<Props> = ({ system, onRefreshSystem, onToast }) => {
  // External Nonoka Sub X paths
  const [nonokaDataDir, setNonokaDataDir] = useState("");
  const [nonokaSourceDir, setNonokaSourceDir] = useState("");
  const [nonokaPython, setNonokaPython] = useState("");

  // Network & download
  const [proxy, setProxy] = useState("");
  const [potServerHome, setPotServerHome] = useState("");
  const [maxHeight, setMaxHeight] = useState(1080);

  // In-app cookies editors (write-only security model)
  const [cookieStatus, setCookieStatus] = useState<{
    youtube: CookieStatusItem;
    bilibili: CookieStatusItem;
  } | null>(null);
  const [ytCookieDraft, setYtCookieDraft] = useState("");
  const [biliCookieDraft, setBiliCookieDraft] = useState("");
  const [savingCookie, setSavingCookie] = useState(false);

  // Tool catalog & one-click installer
  const [tools, setTools] = useState<ToolCatalogItem[]>([]);
  const [loadingCaps, setLoadingCaps] = useState(false);
  const [nonokaCaps, setNonokaCaps] = useState<NonokaCapabilities | null>(null);

  // Video processing: ASR, translation LLM, diarization, rendering, subtitle style
  const [transcriptionEngine, setTranscriptionEngine] = useState("finesub");
  const [aiLanguage, setAiLanguage] = useState("ja");
  const [aiTarget, setAiTarget] = useState("final-srt");
  const [aiSeparate, setAiSeparate] = useState(true);
  const [aiDiarization, setAiDiarization] = useState("acoustics");
  const [aiDevice, setAiDevice] = useState("cuda");
  const [aiGpuTier, setAiGpuTier] = useState("auto");
  const [aiKnowledge, setAiKnowledge] = useState("read");
  const [llmModel, setLlmModel] = useState("");
  const [correctionMedia, setCorrectionMedia] = useState("audio");
  const [correctionDifficulty, setCorrectionDifficulty] = useState("intermediate");
  const [correctionFast, setCorrectionFast] = useState("auto");

  // Render & Subtitle appearance
  const [preferNvenc, setPreferNvenc] = useState(true);
  const [renderCrf, setRenderCrf] = useState(21);
  const [renderPreset, setRenderPreset] = useState("medium");
  const [renderScaleHeight, setRenderScaleHeight] = useState(0);
  const [showSourceLane, setShowSourceLane] = useState(true);
  const [colorMode, setColorMode] = useState("outline");

  // Notifications & Autostart
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [discordUrl, setDiscordUrl] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [autostartSupported, setAutostartSupported] = useState(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [saving, setSaving] = useState(false);

  const loadToolsAndCookies = useCallback(async () => {
    try {
      const [catalog, ck] = await Promise.all([api.getToolsCatalog(), api.getCookiesStatus()]);
      setTools(catalog);
      setCookieStatus(ck);
    } catch {
      // ignore transient errors
    }
  }, []);

  useEffect(() => {
    loadToolsAndCookies();
    const timer = window.setInterval(loadToolsAndCookies, 3000);
    return () => window.clearInterval(timer);
  }, [loadToolsAndCookies]);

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
        const nk = (s.nonoka as Record<string, string>) || {};
        const dl = (s.download as Record<string, unknown>) || {};
        const ai = (s.ai as Record<string, unknown>) || {};
        const rn = (s.render as Record<string, unknown>) || {};
        const st = (s.subtitle_style as Record<string, unknown>) || {};
        const nt = (s.notify as Record<string, string>) || {};

        setNonokaDataDir(nk.data_dir || "");
        setNonokaSourceDir(nk.source_dir || "");
        setNonokaPython(nk.python_path || "");

        setProxy(String(s.proxy || ""));
        setPotServerHome(String(dl.pot_server_home || ""));
        setMaxHeight(Number(dl.max_height) || 1080);

        setTranscriptionEngine(String(ai.transcription_engine || "finesub"));
        setAiLanguage(String(ai.language || "ja"));
        setAiTarget(String(ai.target || "final-srt"));
        setAiSeparate(ai.separate !== false);
        setAiDiarization(String(ai.diarization || "acoustics"));
        setAiDevice(String(ai.device || "cuda"));
        setAiGpuTier(String(ai.gpu_tier || "auto"));
        setAiKnowledge(String(ai.knowledge || "read"));
        setLlmModel(String(ai.llm_model || ""));
        setCorrectionMedia(String(ai.correction_media || "audio"));
        setCorrectionDifficulty(String(ai.correction_difficulty || "intermediate"));
        setCorrectionFast(String(ai.correction_fast || "auto"));

        setPreferNvenc(rn.prefer_nvenc !== false);
        setRenderCrf(Number(rn.crf) || 21);
        setRenderPreset(String(rn.preset || "medium"));
        setRenderScaleHeight(Number(rn.scale_height) || 0);

        setShowSourceLane(st.show_source_lane !== false);
        setColorMode(String(st.color_mode || "outline"));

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
      await api.saveSettings({
        nonoka: {
          data_dir: nonokaDataDir.trim(),
          source_dir: nonokaSourceDir.trim(),
          python_path: nonokaPython.trim(),
        },
        proxy: proxy.trim(),
        download: {
          pot_server_home: potServerHome.trim(),
          pot_plugin_dir: potServerHome.trim(),
          max_height: Number(maxHeight) || 1080,
          cookies_file: cookieStatus?.youtube.configured ? cookieStatus.youtube.path : "",
        },
        ai: {
          transcription_engine: transcriptionEngine,
          language: aiLanguage,
          target: aiTarget,
          separate: aiSeparate,
          diarization: aiDiarization,
          device: aiDevice,
          gpu_tier: aiGpuTier,
          knowledge: aiKnowledge,
          llm_model: llmModel.trim(),
          correction_media: correctionMedia,
          correction_difficulty: correctionDifficulty,
          correction_fast: correctionFast,
        },
        render: {
          prefer_nvenc: preferNvenc,
          crf: Number(renderCrf) || 21,
          preset: renderPreset,
          scale_height: Number(renderScaleHeight) || 0,
        },
        subtitle_style: {
          show_source_lane: showSourceLane,
          color_mode: colorMode,
        },
        notify: {
          telegram_bot_token: tgToken.trim(),
          telegram_chat_id: tgChatId.trim(),
          discord_webhook_url: discordUrl.trim(),
          generic_webhook_url: webhookUrl.trim(),
        },
      });
      await onRefreshSystem();
      onToast("所有环境与视频处理设置已保存");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleInstallTool = async (toolId: string, toolName: string) => {
    try {
      await api.installTool(toolId);
      onToast(`已开始后台下载安装 ${toolName}，请稍候...`);
      await loadToolsAndCookies();
    } catch (err) {
      onToast(`启动下载失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleSyncNonokaCaps = async () => {
    setLoadingCaps(true);
    try {
      const caps = await api.getNonokaCapabilities();
      setNonokaCaps(caps);
      onToast(`已从本机 Nonoka Sub X 同步 ${caps.transcription_engines.length} 个转写引擎`);
    } catch (err) {
      onToast(`读取 Nonoka 能力失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setLoadingCaps(false);
    }
  };

  const handleSaveYoutubeCookies = async () => {
    setSavingCookie(true);
    try {
      const res = await api.saveYoutubeCookies(ytCookieDraft);
      setYtCookieDraft("");
      setCookieStatus((prev) => (prev ? { ...prev, youtube: res } : null));
      await onRefreshSystem();
      onToast(`YouTube Cookies 已安全保存（有效 ${res.line_count} 条）`);
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingCookie(false);
    }
  };

  const handleClearYoutubeCookies = async () => {
    const res = await api.clearYoutubeCookies();
    setCookieStatus((prev) => (prev ? { ...prev, youtube: res } : null));
    await onRefreshSystem();
    onToast("已清除 YouTube Cookies");
  };

  const handleSaveBiliCookies = async () => {
    setSavingCookie(true);
    try {
      const res = await api.saveBilibiliCookies(biliCookieDraft);
      setBiliCookieDraft("");
      setCookieStatus((prev) => (prev ? { ...prev, bilibili: res } : null));
      await onRefreshSystem();
      onToast("B 站 biliup cookies.json 已安全保存");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingCookie(false);
    }
  };

  const handleClearBiliCookies = async () => {
    const res = await api.clearBilibiliCookies();
    setCookieStatus((prev) => (prev ? { ...prev, bilibili: res } : null));
    await onRefreshSystem();
    onToast("已清除 B 站登录凭据");
  };

  const readFileInto = (file: File, setter: (text: string) => void) => {
    const reader = new FileReader();
    reader.onload = () => setter(String(reader.result || ""));
    reader.readAsText(file, "utf-8");
  };

  const handleTestNotify = async () => {
    try {
      const res = await api.testNotify();
      onToast(
        res.delivered.length > 0
          ? `测试推送已发送至：${res.delivered.join(", ")}`
          : "尚未配置任何推送渠道"
      );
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

  const nk = system?.nonoka;

  // Merge live engines discovered from Nonoka with known built-in defaults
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
          <h2 style={{ margin: 0, fontSize: 22 }}>环境依赖、Cookies 与视频处理设置</h2>
          <p className="md-card-subtitle">
            支持一键下载工具链、软件内安全粘贴 Cookies，以及自定义语音转写、翻译纠错与压制模型参数。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving} onClick={handleSave}>
          {saving ? "保存并探测中..." : "保存全部设置"}
        </button>
      </div>

      {/* 1. External Nonoka Sub X Gatekeeper Card */}
      <div
        className="md-card outlined"
        style={{
          borderWidth: 2,
          borderColor:
            nk?.status === "READY"
              ? "var(--md-sys-color-success)"
              : nk?.status === "NOT_INSTALLED"
                ? "var(--md-sys-color-error)"
                : "var(--md-sys-color-warning)",
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">外部依赖：Nonoka Sub X（强门禁）</h3>
            <p className="md-card-subtitle">{nk?.message || "正在探测..."}</p>
          </div>
          <div className="md-row" style={{ flexWrap: "wrap" }}>
            {nk && <NonokaStatusPill status={nk.status} />}
            <a
              href="https://github.com/Ricori/nonoka-sub-x/releases"
              target="_blank"
              rel="noreferrer"
              className="md-btn tonal sm"
              style={{ textDecoration: "none" }}
            >
              下载官方 Nonoka Sub X
              <Icon name="open" size={15} />
            </a>
          </div>
        </div>

        <div className="md-grid-3">
          <label className="md-field">
            <span className="md-field-label">Nonoka 数据目录（留空自动探测 %APPDATA%\Nonoka X）</span>
            <input
              className="md-input"
              value={nonokaDataDir}
              onChange={(e) => setNonokaDataDir(e.target.value)}
              placeholder={nk?.data_dir || "C:\\Users\\...\\AppData\\Roaming\\Nonoka X"}
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">可选：源码检出目录覆盖</span>
            <input
              className="md-input"
              value={nonokaSourceDir}
              onChange={(e) => setNonokaSourceDir(e.target.value)}
              placeholder="官方安装包留空即可"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">可选：Python 3.12 路径覆盖</span>
            <input
              className="md-input"
              value={nonokaPython}
              onChange={(e) => setNonokaPython(e.target.value)}
              placeholder={nk?.python_path || "留空自动使用 Nonoka 内置环境"}
            />
          </label>
        </div>
      </div>

      {/* 2. Tool Chain with One-Click Auto-Download & Official Links */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">环境工具链与一键下载</h3>
            <p className="md-card-subtitle">
              支持自动下载官方 Windows x64 二进制到本软件 `data/tools/`（受上方代理设置加速），无需手改环境变量。
            </p>
          </div>
          <label className="md-row" style={{ gap: 8 }}>
            <span className="md-field-label">全局下载/网络代理：</span>
            <input
              className="md-input"
              style={{ width: 220, padding: "6px 12px" }}
              value={proxy}
              onChange={(e) => setProxy(e.target.value)}
              placeholder="http://127.0.0.1:7898"
            />
          </label>
        </div>

        <div className="md-grid-2">
          {tools.map((tool) => (
            <div
              key={tool.id}
              className="md-card"
              style={{ padding: 16, display: "flex", flexDirection: "column", gap: 10 }}
            >
              <div className="md-row-between">
                <div>
                  <div style={{ fontWeight: 600, fontSize: 15 }}>{tool.name}</div>
                  <div className="md-card-subtitle">{tool.description}</div>
                </div>
                <span className={`md-status-pill ${tool.installed ? "success" : "warning"}`}>
                  {tool.installed ? "已就绪" : "未安装"}
                </span>
              </div>

              {tool.resolved_path && (
                <div
                  className="md-card-subtitle"
                  style={{
                    fontFamily: "var(--md-sys-font-mono)",
                    fontSize: 11,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                  title={tool.resolved_path}
                >
                  {tool.resolved_path}
                </div>
              )}

              {tool.install_state.running && (
                <div>
                  <div className="md-progress-track">
                    <div
                      className="md-progress-bar"
                      style={{ width: `${Math.max(5, tool.install_state.progress)}%` }}
                    />
                  </div>
                  <div className="md-card-subtitle" style={{ marginTop: 4 }}>
                    {tool.install_state.message}
                  </div>
                </div>
              )}

              {tool.install_state.error && (
                <div style={{ color: "var(--md-sys-color-error)", fontSize: 12 }}>
                  下载失败：{tool.install_state.error}
                </div>
              )}

              <div className="md-row" style={{ marginTop: "auto", gap: 8 }}>
                <button
                  type="button"
                  className={`md-btn ${tool.installed ? "tonal" : "filled"} sm`}
                  disabled={tool.install_state.running}
                  onClick={() => handleInstallTool(tool.id, tool.name)}
                >
                  {tool.install_state.running
                    ? "下载安装中..."
                    : tool.installed
                      ? "重新下载 / 更新"
                      : "一键下载安装"}
                </button>
                <a
                  href={tool.download_url}
                  target="_blank"
                  rel="noreferrer"
                  className="md-btn text sm"
                  style={{ textDecoration: "none" }}
                >
                  官网下载
                  <Icon name="open" size={14} />
                </a>
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* 3. Video Processing & AI Model Settings */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">视频处理、转写与翻译模型设定</h3>
            <p className="md-card-subtitle">
              自定义语音识别（ASR）引擎、LLM 翻译纠错模型、分轨与硬字幕压制画质；调用时自动透传至外部 Nonoka 引擎。
            </p>
          </div>
          <button
            type="button"
            className="md-btn tonal sm"
            disabled={loadingCaps || !system?.can_run_ai}
            onClick={handleSyncNonokaCaps}
          >
            <Icon name="refresh" size={15} className={loadingCaps ? "md-spin" : undefined} />
            {loadingCaps ? "读取中..." : "同步本机 Nonoka 可用引擎"}
          </button>
        </div>

        <div className="md-grid-3">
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

          <label className="md-field">
            <span className="md-field-label">翻译 / 纠错 LLM 模型（留空沿用 Nonoka 默认路由）</span>
            <input
              className="md-input"
              list="llm-model-presets"
              value={llmModel}
              onChange={(e) => setLlmModel(e.target.value)}
              placeholder="留空默认 / 如 gemini-2.5-pro / gpt-5"
            />
            <datalist id="llm-model-presets">
              <option value="gemini-2.5-pro" />
              <option value="gemini-2.5-flash" />
              <option value="gpt-5" />
              <option value="gpt-4.1" />
              <option value="claude-sonnet-4-5" />
              <option value="deepseek-chat" />
            </datalist>
          </label>

          <label className="md-field">
            <span className="md-field-label">流水线目标阶段</span>
            <select className="md-select" value={aiTarget} onChange={(e) => setAiTarget(e.target.value)}>
              <option value="final-srt">final-srt（听译 + 纠错润色成品，推荐）</option>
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
              <option value="audio">audio（音频多模态听译纠错，推荐）</option>
              <option value="text">text（纯文本纠错，更省 Token 额度）</option>
              <option value="video">video（视频画面多模态，最高精度）</option>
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
            <span className="md-field-label">说话人分轨模式</span>
            <select
              className="md-select"
              value={aiDiarization}
              onChange={(e) => setAiDiarization(e.target.value)}
            >
              <option value="acoustics">acoustics（声学声纹分轨，推荐）</option>
              <option value="judge-text">judge-text（文本语义辅助分轨）</option>
              <option value="judge-audio">judge-audio（音频多模态校对分轨）</option>
              <option value="off">off（关闭分轨，单色字幕）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">推理设备与显存档位（4GB VRAM 推荐 entry/auto）</span>
            <div className="md-row" style={{ gap: 8 }}>
              <select className="md-select" value={aiDevice} onChange={(e) => setAiDevice(e.target.value)}>
                <option value="cuda">CUDA GPU</option>
                <option value="cpu">CPU</option>
              </select>
              <select className="md-select" value={aiGpuTier} onChange={(e) => setAiGpuTier(e.target.value)}>
                <option value="auto">auto</option>
                <option value="entry">entry (4GB)</option>
                <option value="standard">standard (8GB+)</option>
                <option value="high">high</option>
                <option value="cpu">cpu</option>
              </select>
            </div>
          </label>

          <label className="md-field">
            <span className="md-field-label">VTB 术语知识库模式</span>
            <select className="md-select" value={aiKnowledge} onChange={(e) => setAiKnowledge(e.target.value)}>
              <option value="read">read（只读术语库，推荐）</option>
              <option value="update">update（翻译后自动沉淀新梗/人名）</option>
              <option value="none">none（关闭知识库）</option>
            </select>
          </label>
        </div>

        <hr style={{ border: "none", borderTop: "1px solid var(--md-sys-color-outline-variant)", width: "100%" }} />

        <div className="md-grid-4">
          <label className="md-field">
            <span className="md-field-label">下载最高清晰度</span>
            <select
              className="md-select"
              value={maxHeight}
              onChange={(e) => setMaxHeight(Number(e.target.value))}
            >
              <option value={1080}>1080p（推荐）</option>
              <option value={720}>720p（更省空间与压制时间）</option>
              <option value={1440}>1440p (2K)</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">压制输出画质（CRF，越小越清晰）</span>
            <select
              className="md-select"
              value={renderCrf}
              onChange={(e) => setRenderCrf(Number(e.target.value))}
            >
              <option value={18}>CRF 18（高画质，体积较大）</option>
              <option value={21}>CRF 21（标准推荐）</option>
              <option value={24}>CRF 24（轻量省体积）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">压制分辨率缩放</span>
            <select
              className="md-select"
              value={renderScaleHeight}
              onChange={(e) => setRenderScaleHeight(Number(e.target.value))}
            >
              <option value={0}>保持原片分辨率</option>
              <option value={1080}>限制 1080p</option>
              <option value={720}>缩放至 720p</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">应援色字幕风格</span>
            <select className="md-select" value={colorMode} onChange={(e) => setColorMode(e.target.value)}>
              <option value="outline">白字 + VTB 应援色粗描边（清晰度最佳）</option>
              <option value="primary">VTB 应援色文字 + 深色描边</option>
            </select>
          </label>
        </div>

        <div className="md-grid-3">
          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>启用人声分离（BGM/歌回降噪）</div>
              <div className="md-card-subtitle">纯杂谈可关闭以加速识别</div>
            </div>
            <button
              type="button"
              className={`md-switch ${aiSeparate ? "checked" : ""}`}
              onClick={() => setAiSeparate(!aiSeparate)}
            />
          </div>

          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>优先 NVIDIA NVENC 硬件压制</div>
              <div className="md-card-subtitle">失败时自动降级 CPU libx264</div>
            </div>
            <button
              type="button"
              className={`md-switch ${preferNvenc ? "checked" : ""}`}
              onClick={() => setPreferNvenc(!preferNvenc)}
            />
          </div>

          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>硬字幕显示双语原文</div>
              <div className="md-card-subtitle">关闭后仅压制中文译文</div>
            </div>
            <button
              type="button"
              className={`md-switch ${showSourceLane ? "checked" : ""}`}
              onClick={() => setShowSourceLane(!showSourceLane)}
            />
          </div>
        </div>
      </div>

      {/* 4. In-App Cookies Management (YouTube & Bilibili) */}
      <div className="md-grid-2">
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between">
            <div>
              <h3 className="md-card-title">YouTube Cookies（软件内输入）</h3>
              <p className="md-card-subtitle">
                粘贴浏览器导出的 Netscape `cookies.txt` 文本；保存后仅写不读，保护账号安全。
              </p>
            </div>
            <span className={`md-status-pill ${cookieStatus?.youtube.configured ? "success" : "neutral"}`}>
              {cookieStatus?.youtube.configured
                ? `已配置 · ${cookieStatus.youtube.line_count} 条`
                : "未配置"}
            </span>
          </div>

          <textarea
            className="md-textarea"
            rows={5}
            style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
            value={ytCookieDraft}
            onChange={(e) => setYtCookieDraft(e.target.value)}
            placeholder="# Netscape HTTP Cookie File&#10;.youtube.com&#9;TRUE&#9;/&#9;TRUE&#9;..."
          />

          <label className="md-field">
            <span className="md-field-label">可选：bgutil PO Token 目录（含 build/generate_once.js）</span>
            <input
              className="md-input"
              value={potServerHome}
              onChange={(e) => setPotServerHome(e.target.value)}
              placeholder="四要素齐全时自动启用抗 SABR 模式"
            />
          </label>

          <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
            <button
              type="button"
              className="md-btn filled sm"
              disabled={savingCookie || !ytCookieDraft.trim()}
              onClick={handleSaveYoutubeCookies}
            >
              保存 YouTube Cookies
            </button>
            <label className="md-btn tonal sm">
              从文件导入
              <input
                type="file"
                accept=".txt"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) readFileInto(f, setYtCookieDraft);
                  e.target.value = "";
                }}
              />
            </label>
            {cookieStatus?.youtube.configured && (
              <button type="button" className="md-btn text sm" onClick={handleClearYoutubeCookies}>
                清除已存
              </button>
            )}
          </div>
        </div>

        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between">
            <div>
              <h3 className="md-card-title">B 站投稿 Cookies（biliup cookies.json）</h3>
              <p className="md-card-subtitle">
                粘贴 `biliup login` 生成的 `cookies.json` 内容或导入文件，自动保存至软件凭据目录。
              </p>
            </div>
            <span className={`md-status-pill ${cookieStatus?.bilibili.configured ? "success" : "warning"}`}>
              {cookieStatus?.bilibili.configured ? "已登录就绪" : "未登录"}
            </span>
          </div>

          <textarea
            className="md-textarea"
            rows={5}
            style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
            value={biliCookieDraft}
            onChange={(e) => setBiliCookieDraft(e.target.value)}
            placeholder='{"cookie_info": {"cookies": [...]}, "token_info": {...}}'
          />

          <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
            <button
              type="button"
              className="md-btn filled sm"
              disabled={savingCookie || !biliCookieDraft.trim()}
              onClick={handleSaveBiliCookies}
            >
              保存 B 站 Cookies
            </button>
            <label className="md-btn tonal sm">
              导入 cookies.json
              <input
                type="file"
                accept=".json"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) readFileInto(f, setBiliCookieDraft);
                  e.target.value = "";
                }}
              />
            </label>
            {cookieStatus?.bilibili.configured && (
              <button type="button" className="md-btn text sm" onClick={handleClearBiliCookies}>
                清除登录态
              </button>
            )}
          </div>

          <hr style={{ border: "none", borderTop: "1px solid var(--md-sys-color-outline-variant)", width: "100%" }} />

          <div className="md-row-between">
            <h3 className="md-card-title" style={{ margin: 0 }}>
              审片通知推送与开机自启
            </h3>
            <button type="button" className="md-btn tonal sm" onClick={handleTestNotify}>
              发送测试推送
            </button>
          </div>
          <div className="md-row">
            <input
              className="md-input"
              placeholder="Telegram Bot Token"
              value={tgToken}
              onChange={(e) => setTgToken(e.target.value)}
            />
            <input
              className="md-input"
              placeholder="Telegram Chat ID"
              value={tgChatId}
              onChange={(e) => setTgChatId(e.target.value)}
            />
          </div>
          <div className="md-row">
            <input
              className="md-input"
              placeholder="Discord Webhook URL"
              value={discordUrl}
              onChange={(e) => setDiscordUrl(e.target.value)}
            />
            <input
              className="md-input"
              placeholder="通用 Webhook（企微/Server酱）"
              value={webhookUrl}
              onChange={(e) => setWebhookUrl(e.target.value)}
            />
          </div>

          {autostartSupported && (
            <div className="md-row-between">
              <div>
                <div style={{ fontWeight: 600 }}>Windows 开机自启</div>
                <div className="md-card-subtitle">登录后自动启动托盘常驻服务</div>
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
    </div>
  );
};
