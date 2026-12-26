import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type {
  CookieStatusItem,
  EngineBackend,
  ProxyTestResult,
  SystemStatus,
  ToolCatalogItem,
} from "../api/types";
import { Icon } from "../components/Icon";
import { MdLinearProgress } from "../components/MdLinearProgress";
import { NonokaStatusPill } from "../components/StatusPill";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onToast: (msg: string) => void;
}

export const EnvironmentPage: React.FC<Props> = ({ system, onRefreshSystem, onToast }) => {
  // 1. External AI engine dependency selector
  const [engineBackend, setEngineBackend] = useState<EngineBackend>("nonoka");
  const [nonokaDataDir, setNonokaDataDir] = useState("");
  const [nonokaSourceDir, setNonokaSourceDir] = useState("");
  const [nonokaPython, setNonokaPython] = useState("");
  const [nonokaDesktopExe, setNonokaDesktopExe] = useState("");
  const [finesubCliPath, setFinesubCliPath] = useState("");
  const [finesubWorkDir, setFinesubWorkDir] = useState("");
  const [finesubExtraArgs, setFinesubExtraArgs] = useState("");

  // 2. Network proxy mode (system / custom / none) & tool chain one-click downloader
  const [proxyMode, setProxyMode] = useState<"system" | "custom" | "none">("system");
  const [proxy, setProxy] = useState("");
  const [testingProxy, setTestingProxy] = useState(false);
  const [proxyTestResult, setProxyTestResult] = useState<ProxyTestResult | null>(null);
  const [tools, setTools] = useState<ToolCatalogItem[]>([]);
  const [checkingToolUpdates, setCheckingToolUpdates] = useState(false);

  // 3. YouTube download cookies & PO Token
  const [potServerHome, setPotServerHome] = useState("");
  const [ytCookieStatus, setYtCookieStatus] = useState<CookieStatusItem | null>(null);
  const [ytCookieDraft, setYtCookieDraft] = useState("");
  const [savingCookie, setSavingCookie] = useState(false);
  const ytCookieFileRef = useRef<HTMLInputElement | null>(null);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  const loadToolsAndCookies = useCallback(async () => {
    try {
      const [catalog, ck] = await Promise.all([api.getToolsCatalog(), api.getCookiesStatus()]);
      setTools(catalog);
      setYtCookieStatus(ck.youtube);
    } catch {
      // ignore transient errors
    }
  }, []);

  const anyToolInstalling = tools.some((t) => t.install_state.running);
  const wasToolInstallingRef = useRef(false);

  // Load once on mount; poll only while an installation is actively running (on-demand polling)
  useEffect(() => {
    loadToolsAndCookies();
  }, [loadToolsAndCookies]);

  useEffect(() => {
    if (wasToolInstallingRef.current && !anyToolInstalling) {
      onRefreshSystem().catch(() => {});
    }
    wasToolInstallingRef.current = anyToolInstalling;
    if (!anyToolInstalling) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        loadToolsAndCookies();
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [anyToolInstalling, loadToolsAndCookies, onRefreshSystem]);

  useEffect(() => {
    api
      .getSettings()
      .then((s) => {
        const backend = String(s.engine_backend || "nonoka");
        setEngineBackend(backend === "finesub" ? "finesub" : "nonoka");
        const nk = (s.nonoka as Record<string, string>) || {};
        const fs = (s.finesub as Record<string, string>) || {};
        const dl = (s.download as Record<string, unknown>) || {};

        setNonokaDataDir(nk.data_dir || "");
        setNonokaSourceDir(nk.source_dir || "");
        setNonokaPython(nk.python_path || "");
        setNonokaDesktopExe(nk.desktop_exe || "");
        setFinesubCliPath(fs.cli_path || "");
        setFinesubWorkDir(fs.work_dir || "");
        setFinesubExtraArgs(fs.extra_args || "");

        const savedProxy = String(s.proxy || "");
        const savedMode = String(s.proxy_mode || "").toLowerCase();
        setProxy(savedProxy);
        if (savedMode === "system" || savedMode === "custom" || savedMode === "none") {
          setProxyMode(savedMode);
        } else {
          setProxyMode(savedProxy ? "custom" : "system");
        }
        setPotServerHome(String(dl.pot_server_home || ""));
        setSettingsLoaded(true);
      })
      .catch(() => {
        onToast("读取环境配置失败，请稍后刷新页面重试");
      });
  }, []);

  const handleSave = async () => {
    setSaving(true);
    try {
      // Merge existing `download` keys so max_height from SettingsPage is preserved
      const latest = await api.getSettings();
      const prevDl = (latest.download as Record<string, unknown>) || {};
      const nextPotHome = potServerHome.trim();
      const prevPotHome = String(prevDl.pot_server_home || "").trim();
      const prevPotPlugin = String(prevDl.pot_plugin_dir || "").trim();
      const nextPotPlugin = !prevPotPlugin || prevPotPlugin === prevPotHome ? nextPotHome : prevPotPlugin;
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
        proxy_mode: proxyMode,
        proxy: proxy.trim(),
        download: {
          ...prevDl,
          pot_server_home: nextPotHome,
          pot_plugin_dir: nextPotPlugin,
        },
      });
      await onRefreshSystem();
      onToast("已保存环境配置并重新探测依赖状态");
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

  const handleCheckToolUpdates = async () => {
    setCheckingToolUpdates(true);
    try {
      const res = await api.checkToolsUpdates();
      setTools(res.catalog);
      const updatable = res.catalog.filter((t) => t.has_update);
      if (updatable.length > 0) {
        onToast(`检测到 ${updatable.length} 个工具可更新：${updatable.map((t) => t.name).join("、")}`);
      } else if (Object.keys(res.latest || {}).length > 0) {
        onToast("检查完成：已安装工具均为最新版本");
      } else {
        onToast("未能连接上游版本源，请检查网络代理设置");
      }
    } catch (err) {
      onToast(`检查工具更新失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setCheckingToolUpdates(false);
    }
  };

  const handleTestProxy = async () => {
    setTestingProxy(true);
    setProxyTestResult(null);
    try {
      const res = await api.testProxy({
        proxy_mode: proxyMode,
        proxy: proxy.trim(),
      });
      setProxyTestResult(res);
      if (res.youtube.ok && res.bilibili.ok) {
        onToast(
          `连通性正常：YouTube ${res.youtube.latency_ms}ms · B 站 ${res.bilibili.latency_ms}ms`
        );
      } else if (!res.youtube.ok) {
        onToast(`YouTube 连通失败：${res.youtube.error || "请检查代理设置"}`);
      } else {
        onToast(`B 站连通异常：${res.bilibili.error || "请检查网络"}`);
      }
    } catch (err) {
      onToast(`代理测试失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setTestingProxy(false);
    }
  };

  const handleSaveYoutubeCookies = async () => {
    setSavingCookie(true);
    try {
      const res = await api.saveYoutubeCookies(ytCookieDraft);
      setYtCookieDraft("");
      setYtCookieStatus(res);
      await onRefreshSystem();
      onToast(`YouTube Cookies 已保存（有效 ${res.line_count} 条）`);
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingCookie(false);
    }
  };

  const handleClearYoutubeCookies = async () => {
    try {
      const res = await api.clearYoutubeCookies();
      setYtCookieStatus(res);
      await onRefreshSystem();
      onToast("已清除 YouTube Cookies");
    } catch (err) {
      onToast(`清除失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const readFileInto = (file: File, setter: (text: string) => void) => {
    const reader = new FileReader();
    reader.onload = () => setter(String(reader.result || ""));
    reader.readAsText(file, "utf-8");
  };

  const activeDet =
    engineBackend === "finesub"
      ? system?.finesub_detection || system?.nonoka
      : system?.nonoka_detection || system?.nonoka;

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>环境配置与依赖管理</h2>
          <p className="md-card-subtitle">
            集中选择外部 AI 字幕引擎（Nonoka Sub X / FineSub CLI）、一键下载必备工具链与配置网络代理和 YouTube 下载鉴权。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving || !settingsLoaded} onClick={handleSave}>
          {saving ? "保存并探测中..." : "保存环境配置"}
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
            <div className="md-btn-group" role="group" aria-label="AI 字幕引擎选择">
              <button
                type="button"
                aria-pressed={engineBackend === "nonoka"}
                className={`md-btn-group-item ${engineBackend === "nonoka" ? "active" : ""}`}
                onClick={() => setEngineBackend("nonoka")}
              >
                {engineBackend === "nonoka" && <Icon name="check" size={16} />}
                Nonoka Sub X（桌面工作站）
              </button>
              <button
                type="button"
                aria-pressed={engineBackend === "finesub"}
                className={`md-btn-group-item ${engineBackend === "finesub" ? "active" : ""}`}
                onClick={() => setEngineBackend("finesub")}
              >
                {engineBackend === "finesub" && <Icon name="check" size={16} />}
                FineSub CLI（纯命令行）
              </button>
            </div>
          </div>
        </div>

        {/* Side-by-side comparison */}
        <div className="md-grid-2">
          <div
            className="md-card"
            style={{
              padding: 14,
              border: engineBackend === "nonoka" ? "1px solid var(--md-sys-color-primary)" : "1px solid transparent",
            }}
          >
            <div className="md-row-between" style={{ marginBottom: 6 }}>
              <strong>Nonoka Sub X（完整桌面工作站）</strong>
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
              <li><strong>无可视化编辑器与媒体库</strong>（不能在审片阶段跳转 Nonoka 编辑），需自行维护外部 <code>.venv</code>、CUDA 依赖与环境变量密钥。</li>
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
                placeholder={system?.nonoka_desktop_exe || "如 C:\\Program Files\\Nonoka Sub X\\Nonoka Sub X.exe"}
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

      {/* 2. Network Proxy Mode (System / Custom / Direct) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
          <div>
            <h3 className="md-card-title">2. 网络代理</h3>
            <p className="md-card-subtitle">
              统一作用于 YouTube 追更/下载、一键下载工具链、GitHub 更新检查与通知推送（保存环境配置后生效）。
            </p>
          </div>
          <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
            <span
              className={`md-status-pill ${
                system?.proxy?.effective_proxy ? "primary" : "neutral"
              }`}
            >
              {system?.proxy?.mode === "none"
                ? "当前：直连（不使用代理）"
                : system?.proxy?.effective_proxy
                  ? `当前：${system.proxy.effective_proxy}（${
                      system.proxy.mode === "custom" ? "自定义代理" : "系统代理"
                    }）`
                  : "当前：未开启系统代理（直连）"}
            </span>
            <div className="md-btn-group" role="group" aria-label="网络代理模式">
              <button
                type="button"
                aria-pressed={proxyMode === "system"}
                className={`md-btn-group-item ${proxyMode === "system" ? "active" : ""}`}
                onClick={() => setProxyMode("system")}
              >
                {proxyMode === "system" && <Icon name="check" size={15} />}
                跟随系统代理
              </button>
              <button
                type="button"
                aria-pressed={proxyMode === "custom"}
                className={`md-btn-group-item ${proxyMode === "custom" ? "active" : ""}`}
                onClick={() => setProxyMode("custom")}
              >
                {proxyMode === "custom" && <Icon name="check" size={15} />}
                自定义代理
              </button>
              <button
                type="button"
                aria-pressed={proxyMode === "none"}
                className={`md-btn-group-item ${proxyMode === "none" ? "active" : ""}`}
                onClick={() => setProxyMode("none")}
              >
                {proxyMode === "none" && <Icon name="check" size={15} />}
                不使用代理
              </button>
            </div>
          </div>
        </div>

        {proxyMode === "system" && (
          <div className="md-card" style={{ padding: "10px 14px" }}>
            <div className="md-card-subtitle">
              {system?.proxy?.system_proxy ? (
                <>
                  已自动检测到 Windows 系统代理：
                  <strong style={{ color: "var(--md-sys-color-on-surface)", marginLeft: 4 }}>
                    {system.proxy.system_proxy}
                  </strong>
                  （系统代理开关变动时自动跟随）
                </>
              ) : (
                "当前未检测到已开启的 Windows 系统代理，将默认直连网络；开启系统代理后会自动生效。"
              )}
            </div>
          </div>
        )}

        {proxyMode === "custom" && (
          <label className="md-field">
            <span className="md-field-label">自定义代理地址（支持 http:// / https:// / socks5://）</span>
            <input
              className="md-input"
              value={proxy}
              onChange={(e) => setProxy(e.target.value)}
              placeholder="例如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080"
            />
          </label>
        )}

        {proxyMode === "none" && (
          <div className="md-card" style={{ padding: "10px 14px" }}>
            <div className="md-card-subtitle">
              已强制直连网络，即使系统开启了全局代理也会忽略。
            </div>
          </div>
        )}

        <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
          <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
            <button
              type="button"
              className="md-btn tonal sm"
              disabled={testingProxy}
              onClick={handleTestProxy}
            >
              <Icon name="refresh" size={15} className={testingProxy ? "md-spin" : undefined} />
              {testingProxy ? "测速中..." : "测试代理连通性"}
            </button>
            {proxyTestResult && (
              <>
                <span
                  className={`md-status-pill ${proxyTestResult.youtube.ok ? "success" : "error"} tabular-nums`}
                  title={proxyTestResult.youtube.error || `HTTP ${proxyTestResult.youtube.status_code}`}
                >
                  YouTube：
                  {proxyTestResult.youtube.ok
                    ? `连通 ${proxyTestResult.youtube.latency_ms}ms`
                    : `不可达 (${proxyTestResult.youtube.error || "超时"})`}
                </span>
                <span
                  className={`md-status-pill ${proxyTestResult.bilibili.ok ? "success" : "warning"} tabular-nums`}
                  title={proxyTestResult.bilibili.error || `HTTP ${proxyTestResult.bilibili.status_code}`}
                >
                  B 站：
                  {proxyTestResult.bilibili.ok
                    ? `连通 ${proxyTestResult.bilibili.latency_ms}ms`
                    : `异常 (${proxyTestResult.bilibili.error || "超时"})`}
                </span>
              </>
            )}
          </div>
          {proxyTestResult && (
            <span className="md-card-subtitle">
              测试路径：{proxyTestResult.effective_proxy || "直连"}
            </span>
          )}
        </div>
      </div>

      {/* 3. Tool Chain One-Click Auto-Download */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
          <div>
            <h3 className="md-card-title">3. 环境工具链与一键下载</h3>
            <p className="md-card-subtitle">
              自动下载官方 Windows x64 二进制到 <code>data/tools/</code>（自动沿用上方网络代理设置），无需手动配置系统环境变量。
            </p>
          </div>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={checkingToolUpdates}
            onClick={handleCheckToolUpdates}
          >
            <Icon name="refresh" size={15} className={checkingToolUpdates ? "md-spin" : undefined} />
            {checkingToolUpdates ? "检查中..." : "检查工具更新"}
          </button>
        </div>

        <div className="md-grid-2">
          {tools.map((tool) => (
            <div key={tool.id} className="md-card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 8 }}>
              <div className="md-row-between" style={{ alignItems: "flex-start", gap: 8 }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <span style={{ fontWeight: 600 }}>{tool.name}</span>
                    {tool.version && (
                      <span
                        className="md-status-pill neutral tabular-nums"
                        style={{ height: 22, fontSize: 11, padding: "0 8px" }}
                        title={`当前版本：${tool.version}`}
                      >
                        {tool.version}
                      </span>
                    )}
                    {tool.has_update && tool.latest_version && (
                      <span
                        className="md-status-pill primary tabular-nums"
                        style={{ height: 22, fontSize: 11, padding: "0 8px" }}
                      >
                        可升级 {tool.latest_version}
                      </span>
                    )}
                  </div>
                  <div className="md-card-subtitle" style={{ marginTop: 2 }}>{tool.description}</div>
                </div>
                <span className={`md-status-pill ${tool.installed ? "success" : "warning"}`}>
                  {tool.installed ? "已就绪" : "未安装"}
                </span>
              </div>
              {tool.installed && tool.resolved_path && (
                <div
                  className="md-card-subtitle"
                  style={{
                    fontFamily: "var(--md-sys-font-mono)",
                    fontSize: 11.5,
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
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  <MdLinearProgress
                    value={Math.max(5, tool.install_state.progress)}
                    label={`${tool.name} 下载进度`}
                  />
                  <div className="md-card-subtitle">{tool.install_state.message}</div>
                </div>
              )}
              {tool.install_state.error && (
                <div style={{ color: "var(--md-sys-color-error)", fontSize: 12 }}>{tool.install_state.error}</div>
              )}
              <div className="md-row" style={{ gap: 8 }}>
                <button
                  type="button"
                  className={`md-btn ${!tool.installed || tool.has_update ? "filled" : "tonal"} sm`}
                  disabled={tool.install_state.running}
                  onClick={() => handleInstallTool(tool.id, tool.name)}
                >
                  {tool.install_state.running
                    ? "下载中..."
                    : tool.has_update && tool.latest_version
                      ? `升级至 ${tool.latest_version}`
                      : tool.installed
                        ? "重新下载/更新"
                        : "一键下载安装"}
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

      {/* 4. YouTube Download Auth (Cookies & PO Token) */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
          <div>
            <h3 className="md-card-title">4. YouTube 下载鉴权（Cookies 与 PO Token）</h3>
            <p className="md-card-subtitle">
              用于绕过 YouTube 下载风控与 403 限流；支持直接粘贴 Netscape <code>cookies.txt</code> 原文或导入文件，保存后不回显明文。
            </p>
          </div>
          <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
            <span className={`md-status-pill ${ytCookieStatus?.configured ? "success" : "neutral"}`}>
              {ytCookieStatus?.configured ? `已配置 · ${ytCookieStatus.line_count} 条` : "未配置"}
            </span>
            {ytCookieStatus?.configured && ytCookieStatus.expired && (
              <span className="md-status-pill error" title={ytCookieStatus.warning || "部分关键 Cookie 已过期"}>
                <Icon name="error" size={13} /> 已过期
              </span>
            )}
            {ytCookieStatus?.configured && !ytCookieStatus.expired && ytCookieStatus.expiring_soon && (
              <span className="md-status-pill warning" title={ytCookieStatus.warning || ""}>
                <Icon name="warning" size={13} /> 即将过期 ({ytCookieStatus.expires_at?.slice(0, 10)})
              </span>
            )}
            {ytCookieStatus?.configured &&
              !ytCookieStatus.expired &&
              !ytCookieStatus.expiring_soon &&
              ytCookieStatus.expires_at && (
                <span className="md-status-pill neutral tabular-nums">
                  有效期至 {ytCookieStatus.expires_at.slice(0, 10)}
                </span>
              )}
          </div>
        </div>

        {ytCookieStatus?.warning && (
          <div
            className={`md-banner ${ytCookieStatus.expired ? "error" : "warning"}`}
            style={{ padding: "8px 12px", borderRadius: 10, fontSize: 12.5 }}
          >
            <div className="md-row" style={{ gap: 8 }}>
              <Icon name={ytCookieStatus.expired ? "error" : "warning"} size={16} />
              <span>{ytCookieStatus.warning}</span>
            </div>
          </div>
        )}

        <div className="md-grid-2">
          <textarea
            className="md-textarea"
            rows={4}
            style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 12 }}
            value={ytCookieDraft}
            onChange={(e) => setYtCookieDraft(e.target.value)}
            placeholder="# Netscape HTTP Cookie File..."
          />
          <div style={{ display: "flex", flexDirection: "column", gap: 12, justifyContent: "space-between" }}>
            <label className="md-field">
              <span className="md-field-label">可选：bgutil PO Token 生成目录</span>
              <input
                className="md-input"
                value={potServerHome}
                onChange={(e) => setPotServerHome(e.target.value)}
                placeholder="含 build/generate_once.js 的目录（保存环境配置时生效）"
              />
            </label>
            <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
              <button
                type="button"
                className="md-btn filled sm"
                disabled={savingCookie || !ytCookieDraft.trim()}
                onClick={handleSaveYoutubeCookies}
              >
                保存 YouTube Cookies
              </button>
              <button
                type="button"
                className="md-btn tonal sm"
                onClick={() => ytCookieFileRef.current?.click()}
              >
                导入 .txt
              </button>
              <input
                ref={ytCookieFileRef}
                type="file"
                accept=".txt"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) readFileInto(f, setYtCookieDraft);
                  e.target.value = "";
                }}
              />
              {ytCookieStatus?.configured && (
                <button type="button" className="md-btn text sm" onClick={handleClearYoutubeCookies}>
                  清除 Cookies
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
