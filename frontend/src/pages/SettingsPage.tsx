import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  BilibiliPartition,
  CookieStatusItem,
  EngineBackend,
  NonokaCapabilities,
  NonokaSettingsSnapshot,
  PublishMode,
  PublishTemplate,
  SystemStatus,
  ToolCatalogItem,
} from "../api/types";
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

const TEMPLATE_PLACEHOLDERS = [
  { token: "{summary}", label: "AI简介摘要" },
  { token: "{orig_title}", label: "原标题" },
  { token: "{author}", label: "原作者" },
  { token: "{published_at}", label: "发布时间" },
  { token: "{source_url}", label: "原视频链接" },
  { token: "{vtuber_name}", label: "VTB名称" },
];

export const SettingsPage: React.FC<Props> = ({ system, onRefreshSystem, onToast }) => {
  // 1. External engine selector: Nonoka Sub X vs FineSub CLI
  const [engineBackend, setEngineBackend] = useState<EngineBackend>("nonoka");
  const [nonokaDataDir, setNonokaDataDir] = useState("");
  const [nonokaSourceDir, setNonokaSourceDir] = useState("");
  const [nonokaPython, setNonokaPython] = useState("");
  const [nonokaDesktopExe, setNonokaDesktopExe] = useState("");
  const [finesubCliPath, setFinesubCliPath] = useState("");
  const [finesubWorkDir, setFinesubWorkDir] = useState("");
  const [finesubExtraArgs, setFinesubExtraArgs] = useState("");

  // 2. Strict bidirectional Nonoka global translation model sync
  const [nonokaSettings, setNonokaSettings] = useState<NonokaSettingsSnapshot | null>(null);
  const [loadingNonokaSettings, setLoadingNonokaSettings] = useState(false);
  const [savingNonokaSettings, setSavingNonokaSettings] = useState(false);
  const [globalProvider, setGlobalProvider] = useState("");
  const [globalModel, setGlobalModel] = useState("");
  const [taskRouteEdits, setTaskRouteEdits] = useState<Record<string, { provider: string; model: string }>>({});
  const [showTaskRoutes, setShowTaskRoutes] = useState(false);

  // 3. Video processing (ASR / Render / Subtitle style)
  const [nonokaCaps, setNonokaCaps] = useState<NonokaCapabilities | null>(null);
  const [loadingCaps, setLoadingCaps] = useState(false);
  const [transcriptionEngine, setTranscriptionEngine] = useState("finesub");
  const [aiLanguage, setAiLanguage] = useState("ja");
  const [aiTarget, setAiTarget] = useState("final-srt");
  const [aiSeparate, setAiSeparate] = useState(true);
  const [aiDiarization, setAiDiarization] = useState("acoustics");
  const [aiDevice, setAiDevice] = useState("cuda");
  const [aiGpuTier, setAiGpuTier] = useState("auto");
  const [aiKnowledge, setAiKnowledge] = useState("read");
  const [finesubLlmModel, setFinesubLlmModel] = useState("");
  const [correctionMedia, setCorrectionMedia] = useState("audio");
  const [correctionDifficulty, setCorrectionDifficulty] = useState("intermediate");
  const [preferNvenc, setPreferNvenc] = useState(true);
  const [renderCrf, setRenderCrf] = useState(21);
  const [renderScaleHeight, setRenderScaleHeight] = useState(0);
  const [showSourceLane, setShowSourceLane] = useState(true);
  const [colorMode, setColorMode] = useState("outline");

  // 4. Bilibili Publish Templates
  const [templates, setTemplates] = useState<PublishTemplate[]>([]);
  const [partitions, setPartitions] = useState<BilibiliPartition[]>([]);
  const [editingTplId, setEditingTplId] = useState<number | null>(null);
  const [tplName, setTplName] = useState("");
  const [tplPrefix, setTplPrefix] = useState("【AI熟肉】");
  const [tplTid, setTplTid] = useState(21);
  const [tplTags, setTplTags] = useState("VTuber, AI熟肉");
  const [tplMode, setTplMode] = useState<PublishMode>("private");
  const [tplDelay, setTplDelay] = useState(8);
  const [tplDefault, setTplDefault] = useState(false);
  const [tplDesc, setTplDesc] = useState(
    "{summary}\n\n──────── 原视频信息 ────────\n原标题：{orig_title}\n原作者：{author}\n发布时间：{published_at}\n原链接：{source_url}\n\n※ 声明：本视频为转载搬运，字幕由 AI 辅助听译生成，非人工精翻。"
  );

  // 5. Tools, Proxy, Cookies, Notifications, Autostart
  const [proxy, setProxy] = useState("");
  const [potServerHome, setPotServerHome] = useState("");
  const [maxHeight, setMaxHeight] = useState(1080);
  const [tools, setTools] = useState<ToolCatalogItem[]>([]);
  const [cookieStatus, setCookieStatus] = useState<{
    youtube: CookieStatusItem;
    bilibili: CookieStatusItem;
  } | null>(null);
  const [ytCookieDraft, setYtCookieDraft] = useState("");
  const [biliCookieDraft, setBiliCookieDraft] = useState("");
  const [savingCookie, setSavingCookie] = useState(false);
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

  const loadTemplatesAndPartitions = useCallback(async () => {
    try {
      const [tpls, parts] = await Promise.all([api.listPublishTemplates(), api.getBilibiliPartitions()]);
      setTemplates(tpls);
      setPartitions(parts);
    } catch {
      // ignore
    }
  }, []);

  const loadLiveNonokaSettings = useCallback(async (silent = true) => {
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
  }, [onToast]);

  useEffect(() => {
    loadToolsAndCookies();
    loadTemplatesAndPartitions();
    const timer = window.setInterval(loadToolsAndCookies, 3000);
    return () => window.clearInterval(timer);
  }, [loadToolsAndCookies, loadTemplatesAndPartitions]);

  useEffect(() => {
    if (system?.nonoka_detection?.status === "READY" && !nonokaSettings) {
      loadLiveNonokaSettings(true);
    }
  }, [system?.nonoka_detection?.status, nonokaSettings, loadLiveNonokaSettings]);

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
        const backend = String(s.engine_backend || "nonoka");
        setEngineBackend(backend === "finesub" ? "finesub" : "nonoka");
        const nk = (s.nonoka as Record<string, string>) || {};
        const fs = (s.finesub as Record<string, string>) || {};
        const dl = (s.download as Record<string, unknown>) || {};
        const ai = (s.ai as Record<string, unknown>) || {};
        const rn = (s.render as Record<string, unknown>) || {};
        const st = (s.subtitle_style as Record<string, unknown>) || {};
        const nt = (s.notify as Record<string, string>) || {};

        setNonokaDataDir(nk.data_dir || "");
        setNonokaSourceDir(nk.source_dir || "");
        setNonokaPython(nk.python_path || "");
        setNonokaDesktopExe(nk.desktop_exe || "");
        setFinesubCliPath(fs.cli_path || "");
        setFinesubWorkDir(fs.work_dir || "");
        setFinesubExtraArgs(fs.extra_args || "");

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
        setFinesubLlmModel(String(ai.llm_model || ""));
        setCorrectionMedia(String(ai.correction_media || "audio"));
        setCorrectionDifficulty(String(ai.correction_difficulty || "intermediate"));

        setPreferNvenc(rn.prefer_nvenc !== false);
        setRenderCrf(Number(rn.crf) || 21);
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
        engine_backend: engineBackend,
        nonoka: {
          data_dir: nonokaDataDir.trim(),
          source_dir: nonokaSourceDir.trim(),
          python_path: nonokaPython.trim(),
          desktop_exe: nonokaDesktopExe.trim(),
        },
        finesub: {
          cli_path: finesubCliPath.trim(),
          work_dir: finesubWorkDir.trim(),
          extra_args: finesubExtraArgs.trim(),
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
          // In Nonoka mode keep per-task llm_model blank so it strictly obeys Nonoka's global route!
          llm_model: engineBackend === "finesub" ? finesubLlmModel.trim() : "",
          correction_media: correctionMedia,
          correction_difficulty: correctionDifficulty,
        },
        render: {
          prefer_nvenc: preferNvenc,
          crf: Number(renderCrf) || 21,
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
      onToast("已保存全部环境与处理设置");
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

  const handleSaveTemplate = async () => {
    if (!tplName.trim()) {
      onToast("请填写发布模板名称");
      return;
    }
    const tags = tplTags
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean);
    try {
      if (editingTplId == null) {
        await api.createPublishTemplate({
          name: tplName.trim(),
          title_prefix: tplPrefix.trim(),
          desc_template: tplDesc,
          bili_tid: Number(tplTid) || 21,
          bili_tags: tags,
          publish_mode: tplMode,
          delay_hours: Number(tplDelay) || 8,
          is_default: tplDefault,
        });
        onToast(`已创建发布模板：${tplName}`);
      } else {
        await api.updatePublishTemplate(editingTplId, {
          name: tplName.trim(),
          title_prefix: tplPrefix.trim(),
          desc_template: tplDesc,
          bili_tid: Number(tplTid) || 21,
          bili_tags: tags,
          publish_mode: tplMode,
          delay_hours: Number(tplDelay) || 8,
          is_default: tplDefault,
        });
        onToast(`已更新发布模板：${tplName}`);
      }
      setEditingTplId(null);
      setTplName("");
      await loadTemplatesAndPartitions();
    } catch (err) {
      onToast(`保存模板失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const startEditTemplate = (t: PublishTemplate) => {
    setEditingTplId(t.id);
    setTplName(t.name);
    setTplPrefix(t.title_prefix);
    setTplTid(t.bili_tid);
    setTplTags(t.bili_tags.join(", "));
    setTplMode(t.publish_mode);
    setTplDelay(t.delay_hours);
    setTplDefault(t.is_default);
    setTplDesc(t.desc_template);
  };

  const handleDeleteTemplate = async (id: number) => {
    if (!window.confirm("确定删除该 B 站发布模板吗？")) return;
    await api.deletePublishTemplate(id);
    if (editingTplId === id) {
      setEditingTplId(null);
      setTplName("");
    }
    await loadTemplatesAndPartitions();
    onToast("已删除发布模板");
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
      onToast(`已同步本机 Nonoka ${caps.transcription_engines.length} 个转写引擎`);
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
      onToast(`YouTube Cookies 已保存（有效 ${res.line_count} 条）`);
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
      onToast("B 站 biliup cookies.json 已保存");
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
      onToast(res.delivered.length > 0 ? `已推送至：${res.delivered.join(", ")}` : "尚未配置推送渠道");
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

  const activeDet =
    engineBackend === "finesub"
      ? system?.finesub_detection || system?.nonoka
      : system?.nonoka_detection || system?.nonoka;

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
          <h2 style={{ margin: 0, fontSize: 22 }}>环境依赖、模型同步与发布模板</h2>
          <p className="md-card-subtitle">
            支持自由切换 Nonoka Sub X / FineSub CLI 外部引擎、严格双向同步全局翻译模型、管理 B 站发布模板与软件内 Cookies。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving} onClick={handleSave}>
          {saving ? "保存并探测中..." : "保存全部设置"}
        </button>
      </div>

      {/* 1. External AI Engine Selector: Nonoka Sub X vs FineSub CLI */}
      <div
        className="md-card outlined"
        style={{
          borderWidth: 2,
          borderColor:
            activeDet?.status === "READY"
              ? "var(--md-sys-color-success)"
              : activeDet?.status === "NOT_INSTALLED"
                ? "var(--md-sys-color-error)"
                : "var(--md-sys-color-warning)",
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">1. 外部 AI 字幕引擎依赖选择</h3>
            <p className="md-card-subtitle">{activeDet?.message || "正在探测外部引擎..."}</p>
          </div>
          <div className="md-row" style={{ flexWrap: "wrap" }}>
            {activeDet && <NonokaStatusPill status={activeDet.status} backend={engineBackend} />}
            <div className="md-segmented">
              <button
                type="button"
                className={`md-segmented-item ${engineBackend === "nonoka" ? "active" : ""}`}
                onClick={() => setEngineBackend("nonoka")}
              >
                {engineBackend === "nonoka" && <Icon name="check" size={16} />}
                Nonoka Sub X（推荐）
              </button>
              <button
                type="button"
                className={`md-segmented-item ${engineBackend === "finesub" ? "active" : ""}`}
                onClick={() => setEngineBackend("finesub")}
              >
                {engineBackend === "finesub" && <Icon name="check" size={16} />}
                FineSub CLI（纯命令行）
              </button>
            </div>
          </div>
        </div>

        {/* Clear Side-by-Side Comparison of Nonoka Sub X vs FineSub */}
        <div className="md-grid-2">
          <div
            className="md-card"
            style={{
              padding: 14,
              border: engineBackend === "nonoka" ? "1px solid var(--md-sys-color-primary)" : "1px solid transparent",
            }}
          >
            <div className="md-row-between" style={{ marginBottom: 6 }}>
              <strong>Nonoka Sub X（完整桌面工作站 · 推荐）</strong>
              <a
                href="https://github.com/Ricori/nonoka-sub-x/releases"
                target="_blank"
                rel="noreferrer"
                className="md-btn text sm"
                style={{ textDecoration: "none", height: 26 }}
              >
                官网下载 <Icon name="open" size={13} />
              </a>
            </div>
            <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12.5, color: "var(--md-sys-color-on-surface-variant)" }}>
              <li>内置可视化时间轴编辑器与 JASSUB 像素级预览，<strong>处理完自动同步到 Nonoka 首页媒体库</strong>，审片可一键跳转精修。</li>
              <li>内置模型/CUDA 一键安装、多云端转写（Gemini / MAI2 / Scribe / MOSS）与 <strong>本地 Antigravity / Codex CLI</strong> 翻译路由。</li>
              <li>支持与本软件严格双向同步全局翻译模型、VTB 术语知识库与 WeSpeaker 多人声纹分轨。</li>
            </ul>
          </div>

          <div
            className="md-card"
            style={{
              padding: 14,
              border: engineBackend === "finesub" ? "1px solid var(--md-sys-color-primary)" : "1px solid transparent",
            }}
          >
            <div className="md-row-between" style={{ marginBottom: 6 }}>
              <strong>FineSub CLI（caca2331/finesub 纯命令行）</strong>
              <a
                href="https://github.com/caca2331/finesub"
                target="_blank"
                rel="noreferrer"
                className="md-btn text sm"
                style={{ textDecoration: "none", height: 26 }}
              >
                GitHub 仓库 <Icon name="open" size={13} />
              </a>
            </div>
            <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12.5, color: "var(--md-sys-color-on-surface-variant)" }}>
              <li>Nonoka 底层开源核心的纯 Python CLI 版本，体积极轻，无需安装桌面端。</li>
              <li><strong>无可视化编辑器与媒体库</strong>（不能在审片阶段跳转 Nonoka 编辑），需自行维护外部 `.venv`、CUDA 依赖与环境变量密钥。</li>
              <li>适合只想全自动纯命令行跑 Whisper + 翻译压制、不需要手动精修时间轴的进阶用户。</li>
            </ul>
          </div>
        </div>

        {engineBackend === "nonoka" ? (
          <div className="md-grid-4">
            <label className="md-field">
              <span className="md-field-label">Nonoka 数据目录（留空自动探测）</span>
              <input
                className="md-input"
                value={nonokaDataDir}
                onChange={(e) => setNonokaDataDir(e.target.value)}
                placeholder={system?.nonoka_detection?.data_dir || "%APPDATA%\\Nonoka X"}
              />
            </label>
            <label className="md-field">
              <span className="md-field-label">Nonoka 桌面端 .exe（用于审片一键跳转）</span>
              <input
                className="md-input"
                value={nonokaDesktopExe}
                onChange={(e) => setNonokaDesktopExe(e.target.value)}
                placeholder={system?.nonoka_desktop_exe || "如 E:\\Nonoka-Sub-X\\Nonoka Sub X.exe"}
              />
            </label>
            <label className="md-field">
              <span className="md-field-label">可选：源码检出目录覆盖</span>
              <input
                className="md-input"
                value={nonokaSourceDir}
                onChange={(e) => setNonokaSourceDir(e.target.value)}
                placeholder="官方版留空"
              />
            </label>
            <label className="md-field">
              <span className="md-field-label">可选：Python 3.12 覆盖</span>
              <input
                className="md-input"
                value={nonokaPython}
                onChange={(e) => setNonokaPython(e.target.value)}
                placeholder="留空自动使用 Nonoka 内置环境"
              />
            </label>
          </div>
        ) : (
          <div className="md-grid-3">
            <label className="md-field">
              <span className="md-field-label">FineSub 可执行文件或 Python 路径 *</span>
              <input
                className="md-input"
                value={finesubCliPath}
                onChange={(e) => setFinesubCliPath(e.target.value)}
                placeholder="如 D:\\finesub\\.venv\\Scripts\\finesub.exe 或 python.exe"
              />
            </label>
            <label className="md-field">
              <span className="md-field-label">FineSub 工作目录（含 .env / 知识库）</span>
              <input
                className="md-input"
                value={finesubWorkDir}
                onChange={(e) => setFinesubWorkDir(e.target.value)}
                placeholder="如 D:\\finesub"
              />
            </label>
            <label className="md-field">
              <span className="md-field-label">额外 CLI 参数（选填）</span>
              <input
                className="md-input"
                value={finesubExtraArgs}
                onChange={(e) => setFinesubExtraArgs(e.target.value)}
                placeholder="如 --llm-model gemini-2.5-pro"
              />
            </label>
          </div>
        )}
      </div>

      {/* 2. Strict Bidirectional Nonoka Global Translation Model Sync */}
      {engineBackend === "nonoka" && (
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <div className="md-row-between" style={{ flexWrap: "wrap" }}>
            <div>
              <h3 className="md-card-title">2. 纠错与翻译 · 全局模型（与 Nonoka Sub X 严格双向同步）</h3>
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
            <p className="md-card-subtitle">
              点击右上角「从 Nonoka 刷新」读取你本机 Nonoka Sub X 当前已配置的全局翻译模型。
            </p>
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
                        <div key={tr.id} className="md-card" style={{ padding: 12, display: "flex", flexDirection: "column", gap: 8 }}>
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
      )}

      {/* 3. Video Processing (ASR, Diarization, Rendering, Subtitle Style) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">3. 语音转写、分轨与压制参数</h3>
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
              <option value="text">text（纯文本纠错，更省额度）</option>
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
              <option value="off">off（关闭分轨）</option>
            </select>
          </label>

          <label className="md-field">
            <span className="md-field-label">推理设备与显存档位</span>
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

        <div className="md-grid-4">
          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>人声分离</div>
              <div className="md-card-subtitle">歌回/BGM 降噪</div>
            </div>
            <button
              type="button"
              className={`md-switch ${aiSeparate ? "checked" : ""}`}
              onClick={() => setAiSeparate(!aiSeparate)}
            />
          </div>
          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>NVENC 硬件压制</div>
              <div className="md-card-subtitle">失败自动降级 x264</div>
            </div>
            <button
              type="button"
              className={`md-switch ${preferNvenc ? "checked" : ""}`}
              onClick={() => setPreferNvenc(!preferNvenc)}
            />
          </div>
          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>显示双语原文</div>
              <div className="md-card-subtitle">关闭则仅压中文</div>
            </div>
            <button
              type="button"
              className={`md-switch ${showSourceLane ? "checked" : ""}`}
              onClick={() => setShowSourceLane(!showSourceLane)}
            />
          </div>
          <label className="md-field">
            <span className="md-field-label">字幕配色风格</span>
            <select className="md-select" value={colorMode} onChange={(e) => setColorMode(e.target.value)}>
              <option value="outline">白字 + 应援色描边</option>
              <option value="primary">应援色字 + 黑描边</option>
            </select>
          </label>
        </div>
      </div>

      {/* 4. Bilibili Publish Templates Manager */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div>
          <h3 className="md-card-title">4. B 站发布模板管理</h3>
          <p className="md-card-subtitle">
            预设常用标题前缀、简介模板（支持动态占位符）、B 站分区、标签与缓冲发布模式，供 VTB 档案绑定及审片台一键套用。
          </p>
        </div>

        <div className="md-grid-2">
          {/* Existing Templates List */}
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {templates.map((t) => {
              const part = partitions.find((p) => p.tid === t.bili_tid);
              return (
                <div key={t.id} className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 6 }}>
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
                    前缀：{t.title_prefix || "(无)"} · 分区：{part ? part.name : t.bili_tid} · 模式：
                    {t.publish_mode === "scheduled" ? `定时延迟 ${t.delay_hours}h` : "仅自己可见"}
                  </div>
                  <div className="md-card-subtitle">标签：{t.bili_tags.join("、")}</div>
                </div>
              );
            })}
          </div>

          {/* Template Editor Form */}
          <div className="md-card" style={{ padding: 16, display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="md-row-between">
              <strong>{editingTplId == null ? "新建发布模板" : "编辑发布模板"}</strong>
              {editingTplId != null && (
                <button
                  type="button"
                  className="md-btn text sm"
                  onClick={() => {
                    setEditingTplId(null);
                    setTplName("");
                  }}
                >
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

            <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
              <div className="md-segmented">
                <button
                  type="button"
                  className={`md-segmented-item ${tplMode === "private" ? "active" : ""}`}
                  onClick={() => setTplMode("private")}
                >
                  仅自己可见
                </button>
                <button
                  type="button"
                  className={`md-segmented-item ${tplMode === "scheduled" ? "active" : ""}`}
                  onClick={() => setTplMode("scheduled")}
                >
                  定时延迟
                </button>
              </div>
              {tplMode === "scheduled" && (
                <label className="md-row" style={{ gap: 6 }}>
                  <span className="md-field-label">延迟(h)</span>
                  <input
                    type="number"
                    min={4}
                    max={48}
                    className="md-input tabular-nums"
                    style={{ width: 76, padding: "6px 10px" }}
                    value={tplDelay}
                    onChange={(e) => setTplDelay(Number(e.target.value))}
                  />
                </label>
              )}
              <label className="md-row" style={{ gap: 6, marginLeft: "auto", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={tplDefault}
                  onChange={(e) => setTplDefault(e.target.checked)}
                />
                <span className="md-field-label">设为默认模板</span>
              </label>
            </div>

            <div className="md-field">
              <div className="md-row-between">
                <span className="md-field-label">简介模板（点击标签快速插入占位符）</span>
              </div>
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

            <div style={{ display: "flex", justifyContent: "flex-end" }}>
              <button type="button" className="md-btn filled sm" onClick={handleSaveTemplate}>
                {editingTplId == null ? "创建模板" : "更新模板"}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* 5. Tool Chain One-Click Auto-Download & Official Links */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap" }}>
          <div>
            <h3 className="md-card-title">5. 环境工具链与一键下载</h3>
            <p className="md-card-subtitle">
              自动下载官方 Windows x64 二进制到 `data/tools/`（支持走下方代理），无需手动配置环境变量。
            </p>
          </div>
          <label className="md-row" style={{ gap: 8 }}>
            <span className="md-field-label">全局网络代理：</span>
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
            <div key={tool.id} className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 8 }}>
              <div className="md-row-between">
                <div>
                  <div style={{ fontWeight: 600 }}>{tool.name}</div>
                  <div className="md-card-subtitle">{tool.description}</div>
                </div>
                <span className={`md-status-pill ${tool.installed ? "success" : "warning"}`}>
                  {tool.installed ? "已就绪" : "未安装"}
                </span>
              </div>
              {tool.install_state.running && (
                <div>
                  <div className="md-progress-track">
                    <div className="md-progress-bar" style={{ width: `${Math.max(5, tool.install_state.progress)}%` }} />
                  </div>
                  <div className="md-card-subtitle">{tool.install_state.message}</div>
                </div>
              )}
              {tool.install_state.error && (
                <div style={{ color: "var(--md-sys-color-error)", fontSize: 12 }}>{tool.install_state.error}</div>
              )}
              <div className="md-row" style={{ gap: 8 }}>
                <button
                  type="button"
                  className={`md-btn ${tool.installed ? "tonal" : "filled"} sm`}
                  disabled={tool.install_state.running}
                  onClick={() => handleInstallTool(tool.id, tool.name)}
                >
                  {tool.install_state.running ? "下载中..." : tool.installed ? "重新下载/更新" : "一键下载安装"}
                </button>
                <a
                  href={tool.download_url}
                  target="_blank"
                  rel="noreferrer"
                  className="md-btn text sm"
                  style={{ textDecoration: "none" }}
                >
                  官网下载 <Icon name="open" size={14} />
                </a>
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* 6. In-App Cookies Management + Notifications + Autostart */}
      <div className="md-grid-2">
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between">
            <div>
              <h3 className="md-card-title">YouTube Cookies（软件内输入）</h3>
              <p className="md-card-subtitle">粘贴 Netscape cookies.txt 原文或导入文件，保存后不回显明文。</p>
            </div>
            <span className={`md-status-pill ${cookieStatus?.youtube.configured ? "success" : "neutral"}`}>
              {cookieStatus?.youtube.configured ? `已配置 · ${cookieStatus.youtube.line_count} 条` : "未配置"}
            </span>
          </div>
          <textarea
            className="md-textarea"
            rows={4}
            style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
            value={ytCookieDraft}
            onChange={(e) => setYtCookieDraft(e.target.value)}
            placeholder="# Netscape HTTP Cookie File..."
          />
          <label className="md-field">
            <span className="md-field-label">可选：bgutil PO Token 目录</span>
            <input
              className="md-input"
              value={potServerHome}
              onChange={(e) => setPotServerHome(e.target.value)}
              placeholder="含 build/generate_once.js 的目录"
            />
          </label>
          <div className="md-row" style={{ gap: 8 }}>
            <button
              type="button"
              className="md-btn filled sm"
              disabled={savingCookie || !ytCookieDraft.trim()}
              onClick={handleSaveYoutubeCookies}
            >
              保存 YouTube Cookies
            </button>
            <label className="md-btn tonal sm">
              导入 .txt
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
                清除
              </button>
            )}
          </div>
        </div>

        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="md-row-between">
            <div>
              <h3 className="md-card-title">B 站投稿 Cookies & 通知设置</h3>
              <p className="md-card-subtitle">粘贴或导入 `biliup login` 生成的 `cookies.json`。</p>
            </div>
            <span className={`md-status-pill ${cookieStatus?.bilibili.configured ? "success" : "warning"}`}>
              {cookieStatus?.bilibili.configured ? "已登录就绪" : "未登录"}
            </span>
          </div>
          <textarea
            className="md-textarea"
            rows={4}
            style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
            value={biliCookieDraft}
            onChange={(e) => setBiliCookieDraft(e.target.value)}
            placeholder='{"cookie_info": {"cookies": [...]}, "token_info": {...}}'
          />
          <div className="md-row" style={{ gap: 8 }}>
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
                清除
              </button>
            )}
          </div>

          <hr style={{ border: "none", borderTop: "1px solid var(--md-sys-color-outline-variant)", width: "100%" }} />

          <div className="md-row-between">
            <strong style={{ fontSize: 14 }}>审片推送通知 & 开机自启</strong>
            <button type="button" className="md-btn tonal sm" onClick={handleTestNotify}>
              发送测试推送
            </button>
          </div>
          <div className="md-row">
            <input className="md-input" placeholder="Telegram Bot Token" value={tgToken} onChange={(e) => setTgToken(e.target.value)} />
            <input className="md-input" placeholder="Telegram Chat ID" value={tgChatId} onChange={(e) => setTgChatId(e.target.value)} />
          </div>
          <div className="md-row">
            <input className="md-input" placeholder="Discord Webhook URL" value={discordUrl} onChange={(e) => setDiscordUrl(e.target.value)} />
            <input className="md-input" placeholder="通用 Webhook" value={webhookUrl} onChange={(e) => setWebhookUrl(e.target.value)} />
          </div>

          {autostartSupported && (
            <div className="md-row-between">
              <div>
                <div style={{ fontWeight: 600 }}>Windows 开机自启</div>
                <div className="md-card-subtitle">登录后自动托盘常驻追更</div>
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
