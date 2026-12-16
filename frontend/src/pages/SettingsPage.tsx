import React, { useEffect, useState } from "react";
import { api } from "../api/client";
import type { SystemStatus } from "../api/types";
import { Icon } from "../components/Icon";
import { NonokaStatusPill } from "../components/StatusPill";

interface Props {
  system: SystemStatus | null;
  onRefreshSystem: () => Promise<void>;
  onToast: (msg: string) => void;
}

export const SettingsPage: React.FC<Props> = ({ system, onRefreshSystem, onToast }) => {
  const [nonokaDataDir, setNonokaDataDir] = useState("");
  const [nonokaSourceDir, setNonokaSourceDir] = useState("");
  const [nonokaPython, setNonokaPython] = useState("");
  const [proxy, setProxy] = useState("");
  const [cookiesFile, setCookiesFile] = useState("");
  const [potServerHome, setPotServerHome] = useState("");
  const [biliupBin, setBiliupBin] = useState("biliup");
  const [aiDevice, setAiDevice] = useState("cuda");
  const [aiGpuTier, setAiGpuTier] = useState("auto");
  const [aiDiarization, setAiDiarization] = useState("acoustics");
  const [preferNvenc, setPreferNvenc] = useState(true);
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [discordUrl, setDiscordUrl] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [autostartSupported, setAutostartSupported] = useState(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [saving, setSaving] = useState(false);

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
        const dl = (s.download as Record<string, string>) || {};
        const up = (s.upload as Record<string, string>) || {};
        const ai = (s.ai as Record<string, string>) || {};
        const rn = (s.render as Record<string, unknown>) || {};
        const nt = (s.notify as Record<string, string>) || {};
        setNonokaDataDir(nk.data_dir || "");
        setNonokaSourceDir(nk.source_dir || "");
        setNonokaPython(nk.python_path || "");
        setProxy(String(s.proxy || ""));
        setCookiesFile(dl.cookies_file || "");
        setPotServerHome(dl.pot_server_home || "");
        setBiliupBin(up.biliup_bin || "biliup");
        setAiDevice(ai.device || "cuda");
        setAiGpuTier(ai.gpu_tier || "auto");
        setAiDiarization(ai.diarization || "acoustics");
        setPreferNvenc(rn.prefer_nvenc !== false);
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
          cookies_file: cookiesFile.trim(),
          pot_server_home: potServerHome.trim(),
          pot_plugin_dir: potServerHome.trim(),
        },
        upload: { biliup_bin: biliupBin.trim() || "biliup" },
        ai: {
          device: aiDevice,
          gpu_tier: aiGpuTier,
          diarization: aiDiarization,
        },
        render: { prefer_nvenc: preferNvenc },
        notify: {
          telegram_bot_token: tgToken.trim(),
          telegram_chat_id: tgChatId.trim(),
          discord_webhook_url: discordUrl.trim(),
          generic_webhook_url: webhookUrl.trim(),
        },
      });
      await onRefreshSystem();
      onToast("设置已保存并重新完成外部 Nonoka 探测");
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSaving(false);
    }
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
      const next = !autostartEnabled;
      const res = await api.setAutostart(next);
      setAutostartEnabled(res.enabled);
      onToast(res.enabled ? "已开启 Windows 开机自启" : "已关闭 Windows 开机自启");
    } catch (err) {
      onToast(`开机自启设置失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const nk = system?.nonoka;

  return (
    <div className="md-page-inner">
      <div className="md-row-between">
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>环境依赖与系统设置</h2>
          <p className="md-card-subtitle">
            Auto-Yaki 与 Nonoka Sub X 完全解耦：需独立安装官方 Nonoka Sub X 后方可启用 AI 听译与分轨。
          </p>
        </div>
        <button className="md-btn filled" disabled={saving} onClick={handleSave}>
          {saving ? "保存并探测中..." : "保存并重新探测"}
        </button>
      </div>

      {/* External Nonoka Sub X Gatekeeper Card */}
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
          <div className="md-row">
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
            <span className="md-field-label">可选：源码检出目录覆盖（开发者模式）</span>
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

      {/* Toolchain Status */}
      <div className="md-card">
        <h3 className="md-card-title" style={{ marginBottom: 12 }}>
          本机命令行工具链检测
        </h3>
        <div className="md-row" style={{ flexWrap: "wrap", gap: 10 }}>
          <span className={`md-status-pill ${system?.tools.yt_dlp ? "success" : "error"}`}>
            yt-dlp: {system?.tools.yt_dlp ? "就绪" : "未找到"}
          </span>
          <span className={`md-status-pill ${system?.tools.ffmpeg ? "success" : "error"}`}>
            FFmpeg: {system?.tools.ffmpeg ? "就绪" : "未找到"}
          </span>
          <span className={`md-status-pill ${system?.tools.node ? "success" : "warning"}`}>
            Node.js (PO Token): {system?.tools.node ? "就绪" : "未找到"}
          </span>
          <span className={`md-status-pill ${system?.tools.biliup_available ? "success" : "warning"}`}>
            biliup-rs: {system?.tools.biliup_available ? "已安装" : "未安装"}
          </span>
          <span className={`md-status-pill ${system?.tools.biliup_logged_in ? "success" : "warning"}`}>
            B站登录态: {system?.tools.biliup_logged_in ? "已登录" : "未检测到 cookies.json"}
          </span>
        </div>
      </div>

      <div className="md-grid-2">
        {/* Network & YouTube 4 Gates */}
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <h3 className="md-card-title">网络代理、YouTube 四要素与投稿工具</h3>
          <label className="md-field">
            <span className="md-field-label">代理地址（用于 YouTube 轮询/下载与推送）</span>
            <input
              className="md-input"
              value={proxy}
              onChange={(e) => setProxy(e.target.value)}
              placeholder="http://127.0.0.1:7898"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">YouTube Netscape cookies.txt 路径</span>
            <input
              className="md-input"
              value={cookiesFile}
              onChange={(e) => setCookiesFile(e.target.value)}
              placeholder="E:\\...\\cookies.txt"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">bgutil PO Token 目录（含 build/generate_once.js）</span>
            <input
              className="md-input"
              value={potServerHome}
              onChange={(e) => setPotServerHome(e.target.value)}
              placeholder="选填，四要素齐全时自动抗 SABR"
            />
          </label>
          <label className="md-field">
            <span className="md-field-label">biliup-rs 可执行文件路径</span>
            <input
              className="md-input"
              value={biliupBin}
              onChange={(e) => setBiliupBin(e.target.value)}
            />
          </label>
        </div>

        {/* AI & Render + Notifications */}
        <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <h3 className="md-card-title">AI 推理与压制参数（4GB VRAM 友好）</h3>
          <div className="md-row">
            <label className="md-field" style={{ flex: 1 }}>
              <span className="md-field-label">推理设备</span>
              <select className="md-select" value={aiDevice} onChange={(e) => setAiDevice(e.target.value)}>
                <option value="cuda">CUDA (NVIDIA GPU)</option>
                <option value="cpu">CPU 回退模式</option>
              </select>
            </label>
            <label className="md-field" style={{ flex: 1 }}>
              <span className="md-field-label">显存档位 (gpu_tier)</span>
              <select className="md-select" value={aiGpuTier} onChange={(e) => setAiGpuTier(e.target.value)}>
                <option value="auto">auto (自动检测)</option>
                <option value="entry">entry (4GB 显存推荐)</option>
                <option value="standard">standard (8GB+)</option>
                <option value="cpu">cpu</option>
              </select>
            </label>
          </div>

          <label className="md-field">
            <span className="md-field-label">说话人分轨等级</span>
            <select
              className="md-select"
              value={aiDiarization}
              onChange={(e) => setAiDiarization(e.target.value)}
            >
              <option value="acoustics">acoustics（声学声纹分轨，推荐）</option>
              <option value="judge-text">judge-text（文本辅助校对）</option>
              <option value="off">off（关闭分轨）</option>
            </select>
          </label>

          <div className="md-row-between">
            <div>
              <div style={{ fontWeight: 600 }}>优先使用 NVIDIA NVENC 硬件压制</div>
              <div className="md-card-subtitle">失败时自动无感降级为 CPU libx264</div>
            </div>
            <button
              type="button"
              className={`md-switch ${preferNvenc ? "checked" : ""}`}
              onClick={() => setPreferNvenc(!preferNvenc)}
            />
          </div>

          {autostartSupported && (
            <div className="md-row-between">
              <div>
                <div style={{ fontWeight: 600 }}>Windows 开机自启</div>
                <div className="md-card-subtitle">登录后自动启动托盘常驻服务进行定时追更</div>
              </div>
              <button
                type="button"
                className={`md-switch ${autostartEnabled ? "checked" : ""}`}
                onClick={handleToggleAutostart}
              />
            </div>
          )}

          <hr style={{ border: "none", borderTop: "1px solid var(--md-sys-color-outline-variant)", width: "100%" }} />
          <div className="md-row-between">
            <h3 className="md-card-title" style={{ margin: 0 }}>
              审片通知推送
            </h3>
            <button className="md-btn tonal sm" onClick={handleTestNotify}>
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
          <input
            className="md-input"
            placeholder="Discord Webhook URL"
            value={discordUrl}
            onChange={(e) => setDiscordUrl(e.target.value)}
          />
          <input
            className="md-input"
            placeholder="通用 Webhook（企业微信/Server酱等）"
            value={webhookUrl}
            onChange={(e) => setWebhookUrl(e.target.value)}
          />
        </div>
      </div>
    </div>
  );
};
