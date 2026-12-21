import React, { useCallback, useEffect, useRef, useState } from "react";
import { api, connectEventStream } from "./api/client";
import type {
  AppUpdateState,
  LiveEvent,
  SystemStatus,
  UpdateCheckResult,
  VideoRecord,
  Vtuber,
} from "./api/types";
import { Icon, type IconName } from "./components/Icon";
import { OnboardingDepsDialog, buildDependencyChecks } from "./components/OnboardingDepsDialog";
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
  const [updateState, setUpdateState] = useState<AppUpdateState | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updateBannerDismissed, setUpdateBannerDismissed] = useState(false);
  const [toast, setToast] = useState<string>("");
  const [polling, setPolling] = useState(false);
  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const onboardingCheckedRef = useRef(false);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  const handleCheckUpdate = useCallback(
    async (silent = false) => {
      setCheckingUpdate(true);
      try {
        const res = await api.checkUpdate(true);
        setUpdateInfo(res);
        if (res.update_state) {
          setUpdateState(res.update_state);
        }
        if (res.has_update) {
          setUpdateBannerDismissed(false);
          const st = res.update_state?.state;
          if (!silent) {
            if (st === "downloading" || st === "extracting") {
              showToast(`发现新版本 ${res.latest_version}，已自动开始下载更新`);
            } else {
              showToast(res.message);
            }
          }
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

  const handleStartUpdateDownload = useCallback(
    async (autoApply?: boolean) => {
      try {
        setUpdateBannerDismissed(false);
        const st = await api.startUpdateDownload(autoApply);
        setUpdateState(st);
        showToast(st.message || "已开始下载新版本更新包...");
      } catch (err) {
        showToast(`启动更新下载失败：${err instanceof Error ? err.message : String(err)}`);
      }
    },
    [showToast]
  );

  const handleApplyUpdate = useCallback(
    async (force = false) => {
      try {
        const st = await api.applyStagedUpdate(force);
        setUpdateState(st);
        showToast(st.message || "正在安全退出并自动替换更新...");
      } catch (err) {
        showToast(`应用更新失败：${err instanceof Error ? err.message : String(err)}`);
      }
    },
    [showToast]
  );

  const handleCancelUpdate = useCallback(async () => {
    try {
      const st = await api.cancelUpdate();
      setUpdateState(st);
      showToast(st.message || "已取消自动更新");
    } catch (err) {
      showToast(`取消失败：${err instanceof Error ? err.message : String(err)}`);
    }
  }, [showToast]);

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
      if (st.update_state) {
        setUpdateState(st.update_state);
      }
      if (!onboardingCheckedRef.current) {
        onboardingCheckedRef.current = true;
        if (!st.onboarding?.dep_check_dismissed) {
          const checks = buildDependencyChecks(st);
          const hasMissing = checks.some((item) => !item.ready);
          if (hasMissing) {
            setOnboardingOpen(true);
          } else {
            api.saveSettings({ onboarding: { dep_check_dismissed: true } }).catch(() => {});
          }
        }
      }
      setVtubers(vtbs);
      setVideos(vids);
    } catch (err) {
      showToast(`无法连接后台服务：${err instanceof Error ? err.message : String(err)}`);
    }
  }, [showToast]);

  useEffect(() => {
    refreshAll();
    const timer = window.setInterval(refreshAll, 8000);
    const connectedAtMs = Date.now();
    const seenEventKeys = new Set<string>();
    let refreshDebounce: number | undefined;
    const scheduleRefresh = () => {
      if (refreshDebounce !== undefined) return;
      refreshDebounce = window.setTimeout(() => {
        refreshDebounce = undefined;
        refreshAll();
      }, 250);
    };
    const disconnect = connectEventStream((ev) => {
      const evKey = `${ev.timestamp}|${ev.type}|${JSON.stringify(ev.payload || {})}`;
      if (seenEventKeys.has(evKey)) return;
      seenEventKeys.add(evKey);
      if (seenEventKeys.size > 400) {
        const first = seenEventKeys.values().next().value;
        if (first !== undefined) seenEventKeys.delete(first);
      }
      const evMs = Date.parse(ev.timestamp || "");
      const isLiveEvent = Number.isNaN(evMs) || evMs >= connectedAtMs - 1500;
      setEvents((prev) => [...prev.slice(-120), ev]);
      if (ev.type === "app.update_status" && ev.payload) {
        const nextSt = ev.payload as unknown as AppUpdateState;
        setUpdateState(nextSt);
        if (isLiveEvent && nextSt.state !== "idle") {
          setUpdateBannerDismissed(false);
        }
      }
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
          if (!prev.worker.active_video_id || prev.worker.active_video_id === vid) {
            nextWorker.active_video_id = vid ?? prev.worker.active_video_id;
            nextWorker.active_stage = substage ? `${stage}:${substage}` : stage || prev.worker.active_stage;
            if (pct !== undefined) nextWorker.active_progress = pct;
            if (line) nextWorker.active_line = line;
          }
          return { ...prev, worker: nextWorker };
        });
      }
      if (isLiveEvent && ev.type === "monitor.polled" && ev.payload?.source === "startup") {
        const disc = ev.payload?.discovered as Record<string, string[]> | undefined;
        const total = disc ? Object.values(disc).reduce((acc, arr) => acc + (Array.isArray(arr) ? arr.length : 0), 0) : 0;
        if (total > 0) {
          showToast(`启动自动追更完成：发现 ${total} 条新视频已加入任务队列`);
        }
      }
      if (ev.type === "task.paused") {
        const vid = typeof ev.payload?.video_id === "number" ? ev.payload.video_id : null;
        setSystem((prev) => {
          if (!prev) return prev;
          if (vid != null && prev.worker.active_video_id !== vid) return prev;
          return {
            ...prev,
            worker: {
              ...prev.worker,
              active_video_id: null,
              active_stage: "",
              active_progress: 0,
              active_line: "",
            },
          };
        });
      }
      if (
        isLiveEvent &&
        [
          "task.started",
          "task.completed",
          "task.failed",
          "task.cancelled",
          "task.paused",
          "task.retry_scheduled",
          "task.auto_retried",
          "upload.auto_skipped",
          "worker.state",
          "monitor.polled",
          "storage.cleaned",
          "vtuber.avatar_updated",
        ].includes(ev.type)
      ) {
        scheduleRefresh();
      }
    });
    return () => {
      window.clearInterval(timer);
      if (refreshDebounce !== undefined) window.clearTimeout(refreshDebounce);
      disconnect();
    };
  }, [refreshAll, showToast]);

  const handleTogglePause = async () => {
    if (!system) return;
    try {
      if (system.worker.paused) {
        await api.resumeQueue();
        showToast("已恢复任务队列");
      } else {
        const activeStage = (system.worker.active_stage || "").split(":")[0];
        await api.pauseQueue();
        if (activeStage === "download") {
          showToast("已暂停任务队列并停止当前下载（恢复后自动断点续下）");
        } else if (activeStage) {
          showToast("已暂停任务队列（当前阶段完成后停止）");
        } else {
          showToast("已暂停任务队列");
        }
      }
      await refreshAll();
    } catch (err) {
      showToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    }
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
          {(updateInfo?.has_update || (updateState && updateState.state !== "idle")) && !updateBannerDismissed && (() => {
            const uState = updateState?.state || "idle";
            const isBusyUpdating = ["downloading", "extracting", "applying"].includes(uState);
            const showProgress = ["downloading", "extracting"].includes(uState);
            const latestVer = updateState?.version || updateInfo?.latest_version || "";
            const canDownload = Boolean(updateInfo?.asset_url || updateState?.asset_url);
            const canSelfReplace = Boolean(
              updateState?.self_update_supported ?? updateInfo?.self_update_supported
            );
            return (
              <div style={{ maxWidth: 1360, margin: "0 auto 14px" }}>
                <div
                  className="md-banner"
                  style={{
                    background:
                      uState === "error"
                        ? "var(--md-sys-color-error-container)"
                        : "var(--md-sys-color-primary-container)",
                    color:
                      uState === "error"
                        ? "var(--md-sys-color-on-error-container)"
                        : "var(--md-sys-color-on-primary-container)",
                    flexDirection: "column",
                    alignItems: "stretch",
                    gap: 10,
                  }}
                >
                  <div className="md-row-between" style={{ gap: 12, flexWrap: "wrap" }}>
                    <div className="md-row" style={{ gap: 10 }}>
                      <Icon
                        name={isBusyUpdating ? "refresh" : uState === "error" ? "error" : "info"}
                        size={20}
                        className={isBusyUpdating ? "md-spin" : undefined}
                      />
                      <div>
                        <strong>
                          {uState === "applying"
                            ? `正在替换更新至 ${latestVer}...`
                            : uState === "countdown"
                              ? `即将自动重启更新至 ${latestVer}（${updateState?.countdown_sec || 0}s）`
                              : uState === "waiting_for_idle"
                                ? `新版本 ${latestVer} 已就绪（等待当前任务完成）`
                                : uState === "ready_to_apply"
                                  ? `新版本 ${latestVer} 已下载就绪`
                                  : uState === "downloading"
                                    ? `正在下载新版本 ${latestVer}（${(updateState?.progress_pct || 0).toFixed(0)}%）`
                                    : uState === "extracting"
                                      ? `正在解压校验 ${latestVer}...`
                                      : uState === "error"
                                        ? `自动更新失败`
                                        : `发现新版本 ${latestVer}`}
                        </strong>
                        <span style={{ marginLeft: 8, fontSize: 13, opacity: 0.92 }}>
                          {updateState?.message ||
                            `（当前 ${updateInfo?.current_version || system?.app_version || "V1.1"}）${
                              updateInfo?.release_name ? `· ${updateInfo.release_name}` : ""
                            }`}
                        </span>
                      </div>
                    </div>
                    <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
                      {(uState === "ready_to_apply" || uState === "countdown" || uState === "waiting_for_idle") &&
                        canSelfReplace && (
                          <button
                            type="button"
                            className="md-btn filled sm"
                            onClick={() => handleApplyUpdate(false)}
                          >
                            立即重启更新
                          </button>
                        )}
                      {(uState === "idle" || uState === "error") && canDownload && (
                        <button
                          type="button"
                          className="md-btn filled sm"
                          onClick={() => handleStartUpdateDownload(true)}
                        >
                          {uState === "error" ? "重试下载更新" : canSelfReplace ? "自动下载并替换" : "下载校验更新包"}
                        </button>
                      )}
                      {["downloading", "extracting", "countdown", "waiting_for_idle"].includes(uState) && (
                        <button type="button" className="md-btn outlined sm" onClick={handleCancelUpdate}>
                          {uState === "countdown" ? "取消自动重启" : "取消"}
                        </button>
                      )}
                      {updateInfo?.release_url && (
                        <a
                          href={updateInfo.release_url}
                          target="_blank"
                          rel="noreferrer"
                          className="md-btn tonal sm"
                          style={{ textDecoration: "none" }}
                        >
                          GitHub <Icon name="open" size={14} />
                        </a>
                      )}
                      {uState !== "applying" && (
                        <button
                          type="button"
                          className="md-icon-btn"
                          title="暂不提醒"
                          onClick={() => setUpdateBannerDismissed(true)}
                        >
                          <Icon name="close" size={16} />
                        </button>
                      )}
                    </div>
                  </div>
                  {showProgress && (
                    <div className="md-progress-track">
                      <div
                        className="md-progress-bar"
                        style={{ width: `${Math.max(4, Math.min(100, updateState?.progress_pct || 0))}%` }}
                      />
                    </div>
                  )}
                </div>
              </div>
            );
          })()}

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
                updateState={updateState}
                checkingUpdate={checkingUpdate}
                onCheckUpdate={() => handleCheckUpdate(false)}
                onStartUpdateDownload={handleStartUpdateDownload}
                onApplyUpdate={handleApplyUpdate}
                onCancelUpdate={handleCancelUpdate}
                onRefreshSystem={refreshAll}
                onGoQueue={() => setTab("queue")}
                onToast={showToast}
              />
            )}
          </div>
        </main>
      </div>

      {onboardingOpen && system && (
        <OnboardingDepsDialog
          system={system}
          onGoEnvironment={() => {
            setOnboardingOpen(false);
            api.saveSettings({ onboarding: { dep_check_dismissed: true } }).catch(() => {});
            setTab("environment");
          }}
          onDismiss={() => {
            setOnboardingOpen(false);
            api.saveSettings({ onboarding: { dep_check_dismissed: true } }).catch(() => {});
          }}
        />
      )}

      {toast && <div className="md-snackbar">{toast}</div>}
    </div>
  );
};
