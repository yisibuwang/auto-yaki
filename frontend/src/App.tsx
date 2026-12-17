import React, { useCallback, useEffect, useState } from "react";
import { api, connectEventStream } from "./api/client";
import type { LiveEvent, SystemStatus, UpdateCheckResult, VideoRecord, Vtuber } from "./api/types";
import { Icon, type IconName } from "./components/Icon";
import { NonokaStatusPill } from "./components/StatusPill";
import { AboutPage } from "./pages/AboutPage";
import { BilibiliPage } from "./pages/BilibiliPage";
import { DashboardPage } from "./pages/DashboardPage";
import { EnvironmentPage } from "./pages/EnvironmentPage";
import { QueuePage } from "./pages/QueuePage";
import { ReviewPage } from "./pages/ReviewPage";
import { SettingsPage } from "./pages/SettingsPage";
import { StoragePage } from "./pages/StoragePage";
import { SubtitleRenderPage } from "./pages/SubtitleRenderPage";
import { VtubersPage } from "./pages/VtubersPage";

type TabId =
  | "dashboard"
  | "vtubers"
  | "queue"
  | "review"
  | "subtitle"
  | "bilibili"
  | "storage"
  | "environment"
  | "settings"
  | "about";

const NAV_ITEMS: Array<{ id: TabId; label: string; icon: IconName }> = [
  { id: "dashboard", label: "仪表盘", icon: "dashboard" },
  { id: "vtubers", label: "VTB 档案", icon: "groups" },
  { id: "queue", label: "任务队列", icon: "queue" },
  { id: "review", label: "审片台", icon: "review" },
  { id: "subtitle", label: "字幕压制", icon: "subtitles" },
  { id: "bilibili", label: "B 站投稿", icon: "tv" },
  { id: "storage", label: "存储清理", icon: "storage" },
  { id: "environment", label: "环境配置", icon: "build" },
  { id: "settings", label: "模型设置", icon: "settings" },
  { id: "about", label: "关于", icon: "info" },
];

export const App: React.FC = () => {
  const [tab, setTab] = useState<TabId>("dashboard");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [theme, setTheme] = useState<"light" | "dark">(() => {
    const saved = window.localStorage.getItem("ay_theme");
    if (saved === "light" || saved === "dark") return saved;
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  });

  const [system, setSystem] = useState<SystemStatus | null>(null);
  const [vtubers, setVtubers] = useState<Vtuber[]>([]);
  const [videos, setVideos] = useState<VideoRecord[]>([]);
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [reviewVideoId, setReviewVideoId] = useState<number | null>(null);
  const [openQueueUrlForm, setOpenQueueUrlForm] = useState(false);
  const [updateInfo, setUpdateInfo] = useState<UpdateCheckResult | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updateBannerDismissed, setUpdateBannerDismissed] = useState(false);
  const [toast, setToast] = useState<string>("");
  const [polling, setPolling] = useState(false);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  const handleCheckUpdate = useCallback(
    async (silent = false) => {
      setCheckingUpdate(true);
      try {
        const res = await api.checkUpdate();
        setUpdateInfo(res);
        if (res.has_update) {
          setUpdateBannerDismissed(false);
          if (!silent) showToast(`发现新版本 ${res.latest_version}，可前往 GitHub 下载`);
        } else if (!silent) {
          showToast(res.message);
        }
      } catch (err) {
        if (!silent) showToast(`检查更新失败：${err instanceof Error ? err.message : String(err)}`);
      } finally {
        setCheckingUpdate(false);
      }
    },
    [showToast]
  );

  // Automatically check GitHub Releases once on every app startup
  useEffect(() => {
    handleCheckUpdate(true);
  }, [handleCheckUpdate]);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(""), 3600);
    return () => window.clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    window.localStorage.setItem("ay_theme", theme);
  }, [theme]);

  const refreshAll = useCallback(async () => {
    try {
      const [st, vtbs, vids] = await Promise.all([
        api.getSystemStatus(),
        api.listVtubers(),
        api.listVideos(),
      ]);
      setSystem(st);
      setVtubers(vtbs);
      setVideos(vids);
    } catch (err) {
      showToast(`无法连接后台服务：${err instanceof Error ? err.message : String(err)}`);
    }
  }, [showToast]);

  useEffect(() => {
    refreshAll();
    const timer = window.setInterval(refreshAll, 8000);
    const disconnect = connectEventStream((ev) => {
      setEvents((prev) => [...prev.slice(-120), ev]);
      if (ev.type === "task.progress") {
        const p = ev.payload || {};
        const vid = typeof p.video_id === "number" ? p.video_id : null;
        const stage = String(p.stage || "");
        const substage = String(p.substage || "");
        const pct = typeof p.progress_pct === "number" ? p.progress_pct : undefined;
        const line = String(p.line || "");
        setSystem((prev) => {
          if (!prev) return prev;
          const nextWorker = { ...prev.worker };
          if (stage === "upload" && vid != null) {
            nextWorker.active_upload = {
              video_id: vid,
              progress_pct: pct ?? prev.worker.active_upload?.progress_pct ?? 0,
              line: line || prev.worker.active_upload?.line || "",
              file_size_bytes: prev.worker.active_upload?.file_size_bytes || 0,
              started_at: prev.worker.active_upload?.started_at || "",
            };
          }
          if (stage === "upload" || !prev.worker.active_video_id || prev.worker.active_video_id === vid) {
            nextWorker.active_video_id = vid ?? prev.worker.active_video_id;
            nextWorker.active_stage = substage ? `${stage}:${substage}` : stage || prev.worker.active_stage;
            if (pct !== undefined) nextWorker.active_progress = pct;
            if (line) nextWorker.active_line = line;
          }
          return { ...prev, worker: nextWorker };
        });
      }
      if (
        [
          "task.started",
          "task.completed",
          "task.failed",
          "task.cancelled",
          "task.retry_scheduled",
          "task.auto_retried",
          "upload.auto_skipped",
          "worker.state",
          "monitor.polled",
          "storage.cleaned",
          "vtuber.avatar_updated",
        ].includes(ev.type)
      ) {
        refreshAll();
      }
    });
    return () => {
      window.clearInterval(timer);
      disconnect();
    };
  }, [refreshAll]);

  const handleTogglePause = async () => {
    if (!system) return;
    if (system.worker.paused) {
      await api.resumeQueue();
      showToast("已恢复串行队列");
    } else {
      await api.pauseQueue();
      showToast("已暂停串行队列");
    }
    await refreshAll();
  };

  const handlePollNow = async () => {
    setPolling(true);
    try {
      const res = await api.pollNow();
      const count = Object.values(res.discovered).reduce((acc, arr) => acc + arr.length, 0);
      showToast(count > 0 ? `轮询完成：发现 ${count} 条新视频` : "轮询完成：暂无新更新");
      await refreshAll();
    } catch (err) {
      showToast(`轮询失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPolling(false);
    }
  };

  const pendingReviewCount = videos.filter((v) => v.status === "PENDING_REVIEW").length;
  const activeNav = NAV_ITEMS.find((i) => i.id === tab)!;

  return (
    <div className="md-app-shell">
      {/* MD3 Navigation Rail / Expandable Drawer */}
      <aside className={`md-nav-rail ${drawerOpen ? "expanded" : ""}`}>
        <div className="md-nav-brand">
          <button
            className="md-icon-btn"
            onClick={() => setDrawerOpen((v) => !v)}
            title="展开/收起导航栏"
          >
            <Icon name="menu" />
          </button>
          {drawerOpen && (
            <div className="md-row" style={{ gap: 8 }}>
              <img src="/mascot.png" alt="Auto-Yaki" className="md-brand-avatar" />
              <strong style={{ fontSize: 16 }}>Auto-Yaki</strong>
            </div>
          )}
        </div>

        <nav className="md-nav-items">
          {NAV_ITEMS.map((item) => {
            const active = item.id === tab;
            return (
              <button
                key={item.id}
                type="button"
                className={`md-nav-item ${active ? "active" : ""}`}
                onClick={() => setTab(item.id)}
              >
                <span className="md-nav-pill">
                  <Icon name={item.icon} size={22} />
                </span>
                <span className="md-nav-label">{item.label}</span>
                {drawerOpen && item.id === "review" && pendingReviewCount > 0 && (
                  <span className="md-nav-badge tabular-nums">{pendingReviewCount}</span>
                )}
                {drawerOpen && item.id === "about" && updateInfo?.has_update && (
                  <span className="md-nav-badge">NEW</span>
                )}
              </button>
            );
          })}
        </nav>

        <button
          className="md-icon-btn"
          onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
          title="切换浅色 / 深色主题"
        >
          <Icon name={theme === "dark" ? "sun" : "moon"} />
        </button>
      </aside>

      {/* Main Content Area */}
      <div className="md-main-col">
        <header className="md-top-bar">
          <h1 className="md-top-bar-title">{activeNav.label}</h1>
          <div className="md-top-bar-actions">
            {system && (
              <NonokaStatusPill
                status={system.nonoka.status}
                backend={system.engine_backend || "nonoka"}
                onClick={() => setTab("environment")}
              />
            )}
            <button className="md-btn tonal sm" disabled={polling} onClick={handlePollNow}>
              <Icon name="refresh" size={16} className={polling ? "md-spin" : undefined} />
              {polling ? "轮询中..." : "立即追更"}
            </button>
          </div>
        </header>

        <main className="md-page-scroll">
          {/* Auto-Detected GitHub Release Update Banner */}
          {updateInfo?.has_update && !updateBannerDismissed && (
            <div style={{ maxWidth: 1360, margin: "0 auto 14px" }}>
              <div
                className="md-banner"
                style={{
                  background: "var(--md-sys-color-primary-container)",
                  color: "var(--md-sys-color-on-primary-container)",
                }}
              >
                <div className="md-row">
                  <Icon name="info" size={20} />
                  <div>
                    <strong>发现新版本 {updateInfo.latest_version}</strong>
                    <span style={{ marginLeft: 8, fontSize: 13, opacity: 0.9 }}>
                      （当前 {updateInfo.current_version}）{updateInfo.release_name ? `· ${updateInfo.release_name}` : ""}
                    </span>
                  </div>
                </div>
                <div className="md-row" style={{ gap: 8 }}>
                  <a
                    href={updateInfo.release_url}
                    target="_blank"
                    rel="noreferrer"
                    className="md-btn filled sm"
                    style={{ textDecoration: "none" }}
                  >
                    前往下载 <Icon name="open" size={14} />
                  </a>
                  <button
                    type="button"
                    className="md-icon-btn"
                    title="暂不提醒"
                    onClick={() => setUpdateBannerDismissed(true)}
                  >
                    <Icon name="close" size={16} />
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Global Decoupled Nonoka Sub X Gatekeeper Banner */}
          {system && !system.can_run_ai && (
            <div style={{ maxWidth: 1360, margin: "0 auto 18px" }}>
              <div
                className={`md-banner ${
                  system.nonoka.status === "NOT_INSTALLED" ? "error" : "warning"
                }`}
              >
                <div className="md-row">
                  <Icon
                    name={system.nonoka.status === "NOT_INSTALLED" ? "error" : "warning"}
                    size={22}
                  />
                  <div>
                    <div style={{ fontWeight: 700 }}>
                      {system.nonoka.status === "NOT_INSTALLED"
                        ? `未检测到外部依赖 ${
                            system.engine_backend === "finesub" ? "FineSub CLI" : "Nonoka Sub X"
                          } —— AI 听译与分轨已锁定`
                        : `${system.engine_backend === "finesub" ? "FineSub CLI" : "Nonoka Sub X"} 暂不可用`}
                    </div>
                    <div style={{ fontSize: 13, opacity: 0.92 }}>{system.nonoka.message}</div>
                  </div>
                </div>
                <button className="md-btn filled sm" onClick={() => setTab("environment")}>
                  前往环境配置 / 下载引导
                </button>
              </div>
            </div>
          )}

          <div key={tab} className="md-page-stage">
            {tab === "dashboard" && (
              <DashboardPage
                system={system}
                videos={videos}
                vtubers={vtubers}
                events={events}
                onTogglePause={handleTogglePause}
                onNavigate={(next) => setTab(next)}
                onAddVideoUrl={() => {
                  setOpenQueueUrlForm(true);
                  setTab("queue");
                }}
                onOpenReview={(id) => {
                  setReviewVideoId(id);
                  setTab("review");
                }}
              />
            )}

            {tab === "vtubers" && (
              <VtubersPage vtubers={vtubers} onRefresh={refreshAll} onToast={showToast} />
            )}

            {tab === "queue" && (
              <QueuePage
                videos={videos}
                vtubers={vtubers}
                developerMode={Boolean(system?.developer_mode)}
                autoOpenUrlForm={openQueueUrlForm}
                onConsumeAutoOpen={() => setOpenQueueUrlForm(false)}
                onRefresh={refreshAll}
                onToast={showToast}
                onOpenReview={(id) => {
                  setReviewVideoId(id);
                  setTab("review");
                }}
              />
            )}

            {tab === "review" && (
              <ReviewPage
                videos={videos}
                system={system}
                selectedVideoId={reviewVideoId}
                onSelectVideo={setReviewVideoId}
                onGoBilibili={() => setTab("bilibili")}
                onRefresh={refreshAll}
                onToast={showToast}
              />
            )}

            {tab === "subtitle" && (
              <SubtitleRenderPage videos={videos} onRefreshSystem={refreshAll} onToast={showToast} />
            )}

            {tab === "bilibili" && (
              <BilibiliPage
                system={system}
                videos={videos}
                onRefreshSystem={refreshAll}
                onOpenReview={(id) => {
                  setReviewVideoId(id);
                  setTab("review");
                }}
                onGoEnvironment={() => setTab("environment")}
                onToast={showToast}
              />
            )}

            {tab === "storage" && (
              <StoragePage onRefreshGlobal={refreshAll} onToast={showToast} />
            )}

            {tab === "environment" && (
              <EnvironmentPage system={system} onRefreshSystem={refreshAll} onToast={showToast} />
            )}

            {tab === "settings" && (
              <SettingsPage
                system={system}
                onRefreshSystem={refreshAll}
                onGoEnvironment={() => setTab("environment")}
                onGoSubtitle={() => setTab("subtitle")}
                onToast={showToast}
              />
            )}

            {tab === "about" && (
              <AboutPage
                system={system}
                vtubers={vtubers}
                updateInfo={updateInfo}
                checkingUpdate={checkingUpdate}
                onCheckUpdate={() => handleCheckUpdate(false)}
                onRefreshSystem={refreshAll}
                onGoQueue={() => setTab("queue")}
                onToast={showToast}
              />
            )}
          </div>
        </main>
      </div>

      {toast && <div className="md-snackbar">{toast}</div>}
    </div>
  );
};
