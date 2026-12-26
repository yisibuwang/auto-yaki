import React, { Suspense, lazy, startTransition, useCallback, useEffect, useRef, useState } from "react";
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
import { MdLinearProgress } from "./components/MdLinearProgress";
import { OnboardingDepsDialog, buildDependencyChecks } from "./components/OnboardingDepsDialog";
import { NonokaStatusPill } from "./components/StatusPill";
import { DashboardPage } from "./pages/DashboardPage";

function createPreloadablePage<P extends object>(loader: () => Promise<React.ComponentType<P>>) {
  let Resolved: React.ComponentType<P> | null = null;
  let pending: Promise<{ default: React.ComponentType<P> }> | null = null;

  const preload = () => {
    if (!pending) {
      pending = loader()
        .then((Comp) => {
          Resolved = Comp;
          return { default: Comp };
        })
        .catch((err) => {
          pending = null;
          throw err;
        });
    }
    return pending;
  };

  const LazyComp = lazy(preload);

  const Component: React.FC<P> = (props) => {
    if (Resolved) {
      return <Resolved {...props} />;
    }
    return <LazyComp {...props} />;
  };

  return { Component, preload };
}

const aboutPageEntry = createPreloadablePage(() => import("./pages/AboutPage").then((m) => m.AboutPage));
const bilibiliPageEntry = createPreloadablePage(() => import("./pages/BilibiliPage").then((m) => m.BilibiliPage));
const environmentPageEntry = createPreloadablePage(() =>
  import("./pages/EnvironmentPage").then((m) => m.EnvironmentPage)
);
const queuePageEntry = createPreloadablePage(() => import("./pages/QueuePage").then((m) => m.QueuePage));
const reviewPageEntry = createPreloadablePage(() => import("./pages/ReviewPage").then((m) => m.ReviewPage));
const settingsPageEntry = createPreloadablePage(() => import("./pages/SettingsPage").then((m) => m.SettingsPage));
const storagePageEntry = createPreloadablePage(() => import("./pages/StoragePage").then((m) => m.StoragePage));
const subtitleRenderPageEntry = createPreloadablePage(() =>
  import("./pages/SubtitleRenderPage").then((m) => m.SubtitleRenderPage)
);
const vtubersPageEntry = createPreloadablePage(() => import("./pages/VtubersPage").then((m) => m.VtubersPage));

const AboutPage = aboutPageEntry.Component;
const BilibiliPage = bilibiliPageEntry.Component;
const EnvironmentPage = environmentPageEntry.Component;
const QueuePage = queuePageEntry.Component;
const ReviewPage = reviewPageEntry.Component;
const SettingsPage = settingsPageEntry.Component;
const StoragePage = storagePageEntry.Component;
const SubtitleRenderPage = subtitleRenderPageEntry.Component;
const VtubersPage = vtubersPageEntry.Component;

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

const TAB_PRELOADERS: Partial<Record<TabId, () => Promise<unknown>>> = {
  vtubers: vtubersPageEntry.preload,
  queue: queuePageEntry.preload,
  review: reviewPageEntry.preload,
  subtitle: subtitleRenderPageEntry.preload,
  bilibili: bilibiliPageEntry.preload,
  storage: storagePageEntry.preload,
  environment: environmentPageEntry.preload,
  settings: settingsPageEntry.preload,
  about: aboutPageEntry.preload,
};

function preloadTab(tabId: TabId): void {
  const loader = TAB_PRELOADERS[tabId];
  if (!loader) return;
  loader().catch(() => {});
}

const NAV_SECTIONS: Array<{
  title: string;
  items: Array<{ id: TabId; label: string; icon: IconName }>;
}> = [
  {
    title: "核心工作台",
    items: [
      { id: "dashboard", label: "仪表盘", icon: "dashboard" },
      { id: "vtubers", label: "VTB 档案", icon: "groups" },
      { id: "queue", label: "任务队列", icon: "queue" },
      { id: "review", label: "审片台", icon: "review" },
    ],
  },
  {
    title: "压制与发布",
    items: [
      { id: "subtitle", label: "字幕压制", icon: "subtitles" },
      { id: "bilibili", label: "B 站投稿", icon: "tv" },
      { id: "storage", label: "存储清理", icon: "storage" },
    ],
  },
  {
    title: "系统配置",
    items: [
      { id: "environment", label: "环境配置", icon: "build" },
      { id: "settings", label: "模型设置", icon: "settings" },
      { id: "about", label: "关于", icon: "info" },
    ],
  },
];

const NAV_ITEMS = NAV_SECTIONS.flatMap((s) => s.items);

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
  const [toast, setToast] = useState<{ id: number; text: string } | null>(null);
  const [polling, setPolling] = useState(false);
  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const [topBarScrolled, setTopBarScrolled] = useState(false);
  const pageScrollRef = useRef<HTMLElement | null>(null);
  const onboardingCheckedRef = useRef(false);
  const refreshSeqRef = useRef(0);
  const toastSeqRef = useRef(0);
  const unsavedGuardRef = useRef<(() => Promise<boolean>) | null>(null);

  const registerUnsavedGuard = useCallback((guard: (() => Promise<boolean>) | null) => {
    unsavedGuardRef.current = guard;
  }, []);

  const navigateToTab = useCallback(
    async (nextTab: TabId) => {
      if (nextTab === tab) return;
      if (unsavedGuardRef.current) {
        const ok = await unsavedGuardRef.current();
        if (!ok) return;
      }
      startTransition(() => {
        setTab(nextTab);
      });
    },
    [tab]
  );

  useEffect(() => {
    if (pageScrollRef.current) {
      pageScrollRef.current.scrollTop = 0;
    }
    setTopBarScrolled(false);
  }, [tab]);

  const showToast = useCallback((msg: string) => {
    toastSeqRef.current += 1;
    setToast({ id: toastSeqRef.current, text: msg });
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

  // Keep route-level code splitting for fast initial paint, then quietly preload other tab chunks when idle
  useEffect(() => {
    const tabIds = Object.keys(TAB_PRELOADERS) as TabId[];
    const preloadAll = () => {
      for (const id of tabIds) {
        preloadTab(id);
      }
    };
    const win = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (handle: number) => void;
    };
    if (typeof win.requestIdleCallback === "function") {
      const handle = win.requestIdleCallback(preloadAll, { timeout: 1200 });
      return () => {
        if (typeof win.cancelIdleCallback === "function") {
          win.cancelIdleCallback(handle);
        }
      };
    }
    const timer = window.setTimeout(preloadAll, 300);
    return () => window.clearTimeout(timer);
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 3600);
    return () => window.clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    window.localStorage.setItem("ay_theme", theme);
    const syncNativeTitlebar = () => {
      try {
        const pyApi = (window as unknown as { pywebview?: { api?: { set_theme?: (dark: boolean) => void } } })
          .pywebview?.api;
        pyApi?.set_theme?.(theme === "dark");
      } catch {
        // ignore outside desktop WebView2 host
      }
    };
    syncNativeTitlebar();
    window.addEventListener("pywebviewready", syncNativeTitlebar);
    return () => window.removeEventListener("pywebviewready", syncNativeTitlebar);
  }, [theme]);

  const refreshAll = useCallback(async () => {
    const reqSeq = ++refreshSeqRef.current;
    try {
      const [st, vtbs, vids] = await Promise.all([
        api.getSystemStatus(),
        api.listVtubers(),
        api.listVideos(),
      ]);
      if (reqSeq !== refreshSeqRef.current) return;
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
      if (reqSeq !== refreshSeqRef.current) return;
      showToast(`无法连接后台服务：${err instanceof Error ? err.message : String(err)}`);
    }
  }, [showToast]);

  useEffect(() => {
    refreshAll();
    // On-demand fallback polling: pause while minimized/hidden in system tray and refresh immediately on restore
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        refreshAll();
      }
    }, 8000);
    const onVisibilityChange = () => {
      if (!document.hidden) {
        refreshAll();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    let connectedAtMs = Date.now();
    const seenEventKeys = new Set<string>();
    let refreshDebounce: number | undefined;
    const scheduleRefresh = () => {
      if (refreshDebounce !== undefined) return;
      refreshDebounce = window.setTimeout(() => {
        refreshDebounce = undefined;
        refreshAll();
      }, 250);
    };
    const disconnect = connectEventStream(
      (ev) => {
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
        if (isLiveEvent && ev.type === "app.update_status" && ev.payload) {
          const nextSt = ev.payload as unknown as AppUpdateState;
          setUpdateState(nextSt);
          if (nextSt.state !== "idle") {
            setUpdateBannerDismissed(false);
          }
        }
        if (isLiveEvent && ev.type === "task.progress") {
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
          const total = disc
            ? Object.values(disc).reduce((acc, arr) => acc + (Array.isArray(arr) ? arr.length : 0), 0)
            : 0;
          if (total > 0) {
            showToast(`启动自动追更完成：发现 ${total} 条新视频已加入任务队列`);
          }
        }
        if (isLiveEvent && ev.type === "task.paused") {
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
            "task.deferred",
            "task.paused",
            "task.retry_scheduled",
            "task.auto_retried",
            "upload.auto_skipped",
            "worker.state",
            "monitor.polled",
            "storage.cleaned",
            "vtuber.avatar_updated",
            "video.metadata_updated",
            "tools.installed",
            "tools.install_failed",
          ].includes(ev.type)
        ) {
          scheduleRefresh();
        }
      },
      (isReconnect) => {
        connectedAtMs = Date.now();
        if (isReconnect) {
          scheduleRefresh();
        }
      }
    );
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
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

  const pendingReviewCount = videos.filter(
    (v) => v.status === "PENDING_REVIEW" && v.has_video_file !== false
  ).length;
  const activeNav = NAV_ITEMS.find((i) => i.id === tab)!;

  return (
    <div className="md-app-shell">
      {/* MD3 Navigation Rail / Expandable Rail */}
      <aside className={`md-nav-rail ${drawerOpen ? "expanded" : ""}`} aria-label="主导航">
        <div className="md-nav-brand">
          <button
            type="button"
            className="md-icon-btn"
            aria-expanded={drawerOpen}
            aria-label={drawerOpen ? "收起导航栏" : "展开导航栏"}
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
          {NAV_SECTIONS.map((section, sIdx) => (
            <React.Fragment key={section.title}>
              {sIdx > 0 && <div className="md-nav-section-divider" aria-hidden="true" />}
              <div className="md-nav-section-title">{section.title}</div>
              {section.items.map((item) => {
                const active = item.id === tab;
                const hasReviewBadge = item.id === "review" && pendingReviewCount > 0;
                const hasUpdateBadge = item.id === "about" && Boolean(updateInfo?.has_update);
                return (
                  <button
                    key={item.id}
                    type="button"
                    aria-current={active ? "page" : undefined}
                    className={`md-nav-item ${active ? "active" : ""}`}
                    onMouseEnter={() => preloadTab(item.id)}
                    onFocus={() => preloadTab(item.id)}
                    onClick={() => navigateToTab(item.id)}
                  >
                    <span className="md-nav-pill">
                      <Icon name={item.icon} size={22} filled={active} />
                      {!drawerOpen && hasReviewBadge && (
                        <span className="md-nav-pill-badge tabular-nums">
                          {pendingReviewCount > 99 ? "99+" : pendingReviewCount}
                        </span>
                      )}
                      {!drawerOpen && hasUpdateBadge && (
                        <span className="md-nav-pill-badge dot" aria-label="发现新版本" />
                      )}
                    </span>
                    <span className="md-nav-label">{item.label}</span>
                    {drawerOpen && hasReviewBadge && (
                      <span className="md-nav-badge tabular-nums">{pendingReviewCount}</span>
                    )}
                    {drawerOpen && hasUpdateBadge && (
                      <span className="md-nav-badge info">NEW</span>
                    )}
                  </button>
                );
              })}
            </React.Fragment>
          ))}
        </nav>

        <button
          type="button"
          className="md-icon-btn"
          aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
          onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
          title="切换浅色 / 深色主题"
        >
          <Icon name={theme === "dark" ? "sun" : "moon"} />
        </button>
      </aside>

      {/* Main Content Area */}
      <div className="md-main-col">
        <header className={`md-top-bar ${topBarScrolled ? "scrolled" : ""}`}>
          <h1 className="md-top-bar-title">{activeNav.label}</h1>
          <div className="md-top-bar-actions">
            {system && (
              <NonokaStatusPill
                status={system.nonoka.status}
                backend={system.engine_backend || "nonoka"}
                onClick={() => navigateToTab("environment")}
              />
            )}
            <button type="button" className="md-btn tonal sm" disabled={polling} onClick={handlePollNow}>
              <Icon name="refresh" size={16} className={polling ? "md-spin" : undefined} />
              {polling ? "轮询中..." : "立即追更"}
            </button>
          </div>
        </header>

        <main
          ref={pageScrollRef}
          className="md-page-scroll"
          onScroll={(e) => {
            const next = e.currentTarget.scrollTop > 4;
            if (next !== topBarScrolled) setTopBarScrolled(next);
          }}
        >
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
                            `（当前 ${updateInfo?.current_version || system?.app_version || "V1.3"}）${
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
                    <MdLinearProgress
                      value={Math.max(4, Math.min(100, updateState?.progress_pct || 0))}
                      label="应用更新下载进度"
                      onContainer
                    />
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
                <button className="md-btn filled sm" onClick={() => navigateToTab("environment")}>
                  前往环境配置 / 下载引导
                </button>
              </div>
            </div>
          )}

          <div key={tab} className="md-page-stage">
            <Suspense
              fallback={
                <div
                  className="md-page-inner"
                  style={{ alignItems: "center", justifyContent: "center", padding: "64px 0" }}
                >
                  <span className="md-loading-indicator" aria-label="页面加载中" />
                </div>
              }
            >
            {tab === "dashboard" && (
              <DashboardPage
                system={system}
                videos={videos}
                vtubers={vtubers}
                events={events}
                onClearEvents={() => setEvents([])}
                onTogglePause={handleTogglePause}
                onNavigate={(next) => navigateToTab(next)}
                onAddVideoUrl={() => {
                  setOpenQueueUrlForm(true);
                  navigateToTab("queue");
                }}
                onOpenReview={(id) => {
                  setReviewVideoId(id);
                  navigateToTab("review");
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
                  navigateToTab("review");
                }}
              />
            )}

            {tab === "review" && (
              <ReviewPage
                videos={videos}
                vtubers={vtubers}
                system={system}
                selectedVideoId={reviewVideoId}
                onSelectVideo={setReviewVideoId}
                onGoBilibili={() => navigateToTab("bilibili")}
                onRefresh={refreshAll}
                onToast={showToast}
                onRegisterUnsavedGuard={registerUnsavedGuard}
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
                  navigateToTab("review");
                }}
                onGoEnvironment={() => navigateToTab("environment")}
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
                onGoEnvironment={() => navigateToTab("environment")}
                onGoSubtitle={() => navigateToTab("subtitle")}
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
                onGoQueue={() => navigateToTab("queue")}
                onToast={showToast}
              />
            )}
            </Suspense>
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

      {toast && (
        <div className="md-snackbar" role="status" aria-live="polite">
          <span>{toast.text}</span>
          <button
            type="button"
            className="md-snackbar-close"
            aria-label="关闭通知"
            onClick={() => setToast(null)}
          >
            <Icon name="close" size={16} />
          </button>
        </div>
      )}
    </div>
  );
};
