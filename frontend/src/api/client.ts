import type {
  AppUpdateState,
  BiliQrPollResult,
  BiliQrStartResult,
  BilibiliPartition,
  BilibiliSeasonsResponse,
  CookieStatusItem,
  CoverSettings,
  LiveEvent,
  NonokaCapabilities,
  NonokaKnowledgeEntry,
  NonokaSettingsSnapshot,
  NonokaSyncStatus,
  ProxyTestResult,
  PublishMode,
  PublishTemplate,
  RenderEstimateResult,
  ReviewBundle,
  StorageSummary,
  SubtitlePreset,
  SubtitleStyleConfig,
  SystemStatus,
  TimelineChapter,
  TimelineItem,
  TimelineMode,
  TimelinePublishOptions,
  TimelineResponse,
  ToolCatalogItem,
  UpdateCheckResult,
  VideoDetailResponse,
  VideoRecord,
  VideoStatus,
  VoiceprintRecord,
  Vtuber,
} from "./types";

function formatErrorDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const obj = item as { loc?: unknown; msg?: unknown };
          const msg = obj.msg ? String(obj.msg) : JSON.stringify(item);
          const loc = Array.isArray(obj.loc)
            ? obj.loc.filter((p) => p !== "body").map(String).join(".")
            : "";
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join("；");
  }
  if (detail && typeof detail === "object") {
    try {
      return JSON.stringify(detail);
    } catch {
      return String(detail);
    }
  }
  return String(detail);
}

const NO_TIMEOUT_PREFIXES = ["/api/dev/pick-local-file", "/api/dev/import-local-video"];
const LONG_TIMEOUT_PREFIXES = [
  "/api/monitor/poll",
  "/api/videos/enqueue-batch",
  "/api/system/nonoka-capabilities",
  "/api/system/nonoka-settings",
  "/api/system/nonoka-knowledge",
  "/api/system/check-update",
  "/api/tools/check-updates",
  "/api/vtubers/",
];

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const skipTimeout = Boolean(init?.signal) || NO_TIMEOUT_PREFIXES.some((p) => path.startsWith(p));
  const isTimelineGen = path.includes("/timeline/generate");
  const timeoutMs = isTimelineGen
    ? 240000
    : LONG_TIMEOUT_PREFIXES.some((p) => path.startsWith(p))
      ? 120000
      : 45000;
  const controller = skipTimeout ? null : new AbortController();
  const timer = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : undefined;
  let resp: Response;
  try {
    resp = await fetch(path, {
      ...init,
      signal: init?.signal ?? controller?.signal,
      headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    });
  } catch (err) {
    if (controller?.signal.aborted) {
      throw new Error("请求超时，请检查后台服务或网络连接后重试");
    }
    throw err;
  } finally {
    if (timer !== undefined) window.clearTimeout(timer);
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      if (body?.detail != null) detail = formatErrorDetail(body.detail);
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export const api = {
  getSystemStatus: () => req<SystemStatus>("/api/system/status"),
  checkUpdate: (autoDownload = false) =>
    req<UpdateCheckResult>(`/api/system/check-update${autoDownload ? "?auto_download=true" : ""}`),
  getUpdateStatus: () => req<AppUpdateState>("/api/system/update/status"),
  startUpdateDownload: (autoApply?: boolean) =>
    req<AppUpdateState>("/api/system/update/download", {
      method: "POST",
      body: JSON.stringify(autoApply === undefined ? {} : { auto_apply: autoApply }),
    }),
  applyStagedUpdate: (force = false) =>
    req<AppUpdateState>("/api/system/update/apply", {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
  cancelUpdate: () => req<AppUpdateState>("/api/system/update/cancel", { method: "POST" }),
  downloadDiagnosticsBundle: async (): Promise<string> => {
    const res = await fetch("/api/system/diagnostics/export");
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        if (body?.detail != null) detail = formatErrorDetail(body.detail);
      } catch {
        // ignore
      }
      throw new Error(detail);
    }
    const cd = res.headers.get("content-disposition") || "";
    const match = cd.match(/filename="?([^"]+)"?/i);
    const filename = match ? match[1] : "auto-yaki-diagnostics.zip";
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1500);
    return filename;
  },
  getSystemFonts: () => req<string[]>("/api/system/fonts"),

  listSubtitlePresets: () => req<SubtitlePreset[]>("/api/subtitle-presets"),
  createSubtitlePreset: (payload: { name: string; style: SubtitleStyleConfig; is_default?: boolean }) =>
    req<SubtitlePreset>("/api/subtitle-presets", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateSubtitlePreset: (
    id: number,
    payload: { name?: string; style?: SubtitleStyleConfig; is_default?: boolean }
  ) =>
    req<SubtitlePreset>(`/api/subtitle-presets/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteSubtitlePreset: (id: number) =>
    req<{ deleted: boolean }>(`/api/subtitle-presets/${id}`, { method: "DELETE" }),

  listVtubers: () => req<Vtuber[]>("/api/vtubers"),
  createVtuber: (
    payload: Omit<Vtuber, "id" | "created_at" | "updated_at" | "avatar_cached" | "avatar_version">
  ) => req<Vtuber>("/api/vtubers", { method: "POST", body: JSON.stringify(payload) }),
  updateVtuber: (id: number, patch: Partial<Vtuber>) =>
    req<Vtuber>(`/api/vtubers/${id}`, { method: "PATCH", body: JSON.stringify(patch) }),
  deleteVtuber: (id: number) => req<{ deleted: boolean }>(`/api/vtubers/${id}`, { method: "DELETE" }),
  refreshVtuberAvatar: (id: number) =>
    req<{ ok: boolean; avatar_url: string; vtuber: Vtuber | null }>(`/api/vtubers/${id}/avatar/refresh`, {
      method: "POST",
    }),
  pollVtuber: (id: number) =>
    req<{ ok: boolean; discovered: string[]; vtuber: Vtuber | null }>(`/api/vtubers/${id}/poll`, {
      method: "POST",
    }),

  listVideos: (status?: VideoStatus) =>
    req<VideoRecord[]>(status ? `/api/videos?status=${encodeURIComponent(status)}` : "/api/videos"),
  getVideoDetail: (id: number) => req<VideoDetailResponse>(`/api/videos/${id}`),
  setVideoPriority: (id: number, pinned: boolean) =>
    req<VideoRecord>(`/api/videos/${id}/priority`, {
      method: "POST",
      body: JSON.stringify({ pinned }),
    }),
  getReviewBundle: (id: number) => req<ReviewBundle>(`/api/videos/${id}/review`),
  patchVideo: (
    id: number,
    patch: {
      vtuber_id?: number | null;
      collab_vtuber_ids?: number[] | null;
      title_zh?: string;
      desc_zh?: string;
      keep_forever?: boolean;
      publish_template_id?: number | null;
      bili_tid?: number | null;
      bili_tags?: string[] | null;
      bili_season_id?: number | null;
      bili_section_id?: number | null;
      publish_mode?: PublishMode | null;
      delay_hours?: number | null;
    }
  ) => req<VideoRecord>(`/api/videos/${id}`, { method: "PATCH", body: JSON.stringify(patch) }),
  updateVideoCover: (
    id: number,
    payload: {
      mode: "badge" | "frame" | "upload" | "reset";
      badge_text?: string;
      accent_hex?: string;
      position?: "top-left" | "top-right" | "bottom-left" | "bottom-right";
      timestamp_sec?: number;
      frame_source?: "source" | "output";
      image_base64?: string;
    }
  ) =>
    req<{ ok: boolean; cover_settings: CoverSettings; updated_at: string }>(`/api/videos/${id}/cover`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  detectVideoCollab: (id: number, apply = true) =>
    req<{
      collab_vtuber_ids: number[];
      matched_vtubers: Array<{ id: number; name: string; primary_color: string }>;
      applied: boolean;
      video: VideoRecord;
    }>(`/api/videos/${id}/detect-collab`, {
      method: "POST",
      body: JSON.stringify({ apply }),
    }),
  retryVideo: (id: number, targetStatus?: VideoStatus, fresh?: boolean) => {
    const params = new URLSearchParams();
    if (targetStatus) params.set("target_status", targetStatus);
    if (fresh) params.set("fresh", "true");
    const qs = params.toString();
    return req<VideoRecord>(`/api/videos/${id}/retry${qs ? `?${qs}` : ""}`, {
      method: "POST",
    });
  },
  recolorVideo: (id: number, mode: "auto" | "sync_nonoka" | "force_recolor" = "auto") =>
    req<VideoRecord>(`/api/videos/${id}/recolor?mode=${encodeURIComponent(mode)}`, { method: "POST" }),
  getNonokaSyncStatus: (id: number) =>
    req<NonokaSyncStatus>(`/api/videos/${id}/nonoka-sync-status`),
  cancelVideo: (id: number) =>
    req<{ video_id: number; status: string; was_active: boolean }>(`/api/videos/${id}/cancel`, {
      method: "POST",
    }),
  deleteVideo: (id: number, deleteFiles = false) =>
    req<{ deleted: boolean; files_deleted: boolean }>(
      `/api/videos/${id}?delete_files=${deleteFiles ? "true" : "false"}`,
      { method: "DELETE" }
    ),
  batchDeleteVideos: (payload: {
    video_row_ids: number[];
    delete_files?: boolean;
    clean_failed_skipped_files?: boolean;
  }) =>
    req<{
      deleted_ids: number[];
      files_deleted_ids: number[];
      skipped_active_ids: number[];
    }>("/api/videos/batch-delete", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  uploadVideo: (
    id: number,
    payload: {
      publish_mode: PublishMode;
      delay_hours: number;
      tid?: number;
      tags?: string[];
      season_id?: number | null;
      section_id?: number | null;
      publish_template_id?: number | null;
      title_zh?: string;
      desc_zh?: string;
      dry_run?: boolean;
      force_reupload?: boolean;
      line?: string;
    }
  ) =>
    req<{
      bvid: string;
      stdout_tail: string;
      command: string[];
      dry_run: boolean;
      async_started?: boolean;
      status?: string;
    }>(`/api/videos/${id}/upload`, { method: "POST", body: JSON.stringify(payload) }),
  attachVideoToSeason: (
    id: number,
    payload: { season_id: number; section_id?: number | null; title?: string }
  ) =>
    req<{
      ok: boolean;
      already_bound?: boolean;
      season_id: number;
      section_id: number | null;
      message: string;
    }>(`/api/videos/${id}/season`, { method: "POST", body: JSON.stringify(payload) }),
  getVideoTimeline: (id: number) => req<TimelineResponse>(`/api/videos/${id}/timeline`),
  generateVideoTimeline: (
    id: number,
    payload?: { mode?: TimelineMode; custom_prompt?: string; enable_chapters?: boolean }
  ) =>
    req<TimelineResponse>(`/api/videos/${id}/timeline/generate`, {
      method: "POST",
      body: JSON.stringify(payload || {}),
    }),
  updateVideoTimeline: (
    id: number,
    payload: {
      items?: TimelineItem[];
      chapters?: TimelineChapter[];
      publish_options?: TimelinePublishOptions;
      renormalize_chapters?: boolean;
    }
  ) =>
    req<TimelineResponse>(`/api/videos/${id}/timeline`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  publishVideoTimelineComment: (id: number) =>
    req<{ ok: boolean; result: Record<string, unknown>; timeline: TimelineResponse }>(
      `/api/videos/${id}/timeline/publish-comment`,
      { method: "POST" }
    ),
  publishVideoTimelineChapters: (id: number) =>
    req<{ ok: boolean; result: Record<string, unknown>; timeline: TimelineResponse }>(
      `/api/videos/${id}/timeline/publish-chapters`,
      { method: "POST" }
    ),
  testTimelineCustomLlm: (payload: {
    base_url?: string;
    api_key?: string;
    model?: string;
    timeout_sec?: number;
  }) =>
    req<{ ok: boolean; model: string; latency_ms: number; reply: string }>(
      "/api/settings/timeline/test-llm",
      { method: "POST", body: JSON.stringify(payload) }
    ),
  estimateRenderSize: (payload: {
    duration_sec?: number;
    video_row_id?: number | null;
    source_height?: number;
    scale_height?: number;
    fps?: number;
    crf?: number;
    prefer_nvenc?: boolean;
    preset?: string;
    audio_bitrate?: string;
    max_bitrate_kbps?: number;
    complexity?: "low" | "medium" | "high";
    source_size_bytes?: number;
  }) =>
    req<RenderEstimateResult>("/api/render/estimate", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  openVideoInNonoka: (id: number, restartIfRunning = false) =>
    req<{
      registered: boolean;
      nonoka_media_id: string;
      launched: boolean;
      was_running?: boolean;
      restarted?: boolean;
      desktop_exe: string;
      message: string;
    }>(`/api/videos/${id}/open-in-nonoka`, {
      method: "POST",
      body: JSON.stringify({ restart_if_running: restartIfRunning }),
    }),
  openVideoFolder: (id: number) =>
    req<{ opened: boolean; path: string }>(`/api/videos/${id}/open-folder`, {
      method: "POST",
    }),

  resolveYoutubeChannel: (input: string) =>
    req<{ channel_id: string; channel_url: string; name: string; avatar_url?: string }>(
      "/api/youtube/resolve-channel",
      {
        method: "POST",
        body: JSON.stringify({ input }),
      }
    ),

  getBilibiliPartitions: () => req<BilibiliPartition[]>("/api/bilibili/partitions"),
  getBilibiliSeasons: () => req<BilibiliSeasonsResponse>("/api/bilibili/seasons"),
  listPublishTemplates: () => req<PublishTemplate[]>("/api/publish-templates"),
  createPublishTemplate: (payload: Omit<PublishTemplate, "id" | "created_at" | "updated_at">) =>
    req<PublishTemplate>("/api/publish-templates", { method: "POST", body: JSON.stringify(payload) }),
  updatePublishTemplate: (id: number, patch: Partial<PublishTemplate>) =>
    req<PublishTemplate>(`/api/publish-templates/${id}`, { method: "PATCH", body: JSON.stringify(patch) }),
  deletePublishTemplate: (id: number) =>
    req<{ deleted: boolean }>(`/api/publish-templates/${id}`, { method: "DELETE" }),

  pauseQueue: () => req("/api/queue/pause", { method: "POST" }),
  resumeQueue: () => req("/api/queue/resume", { method: "POST" }),
  pollNow: () => req<{ discovered: Record<string, string[]> }>("/api/monitor/poll", { method: "POST" }),
  enqueueVideoUrl: (payload: {
    url: string;
    vtuber_id?: number | null;
    title?: string;
    force_requeue?: boolean;
    allow_live_wait?: boolean;
    collab_vtuber_ids?: number[] | null;
  }) =>
    req<{
      video: VideoRecord;
      requeued: boolean;
      matched_vtuber: string;
      waiting_live?: boolean;
      collab_vtuber_ids?: number[] | null;
    }>("/api/videos/enqueue-url", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  enqueueVideoBatch: (payload: {
    urls: string[];
    vtuber_id?: number | null;
    force_requeue?: boolean;
    allow_live_wait?: boolean;
    collab_vtuber_ids?: number[] | null;
  }) =>
    req<{
      added: VideoRecord[];
      requeued: VideoRecord[];
      waiting_live: VideoRecord[];
      failed: Array<{ url: string; error: string }>;
      expanded_from_playlists: number;
      truncated_count?: number;
      total_submitted: number;
    }>("/api/videos/enqueue-batch", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getStorage: () => req<StorageSummary>("/api/storage"),
  runCleanup: (
    videoRowIds?: number[],
    options?: { delete_media?: boolean; delete_archives?: boolean; force?: boolean }
  ) =>
    req<{ cleaned_video_ids: number[]; freed_bytes: number; remaining_bytes: number }>(
      "/api/storage/cleanup",
      {
        method: "POST",
        body: JSON.stringify(
          videoRowIds
            ? {
                video_row_ids: videoRowIds,
                force: options?.force ?? true,
                delete_media: options?.delete_media ?? true,
                delete_archives: options?.delete_archives ?? false,
              }
            : {}
        ),
      }
    ),

  getSettings: () => req<Record<string, unknown>>("/api/settings"),
  saveSettings: (values: Record<string, unknown>) =>
    req<Record<string, unknown>>("/api/settings", {
      method: "PUT",
      body: JSON.stringify({ values }),
    }),
  testNotify: (payload?: {
    telegram_bot_token?: string;
    telegram_chat_id?: string;
    discord_webhook_url?: string;
    generic_webhook_url?: string;
  }) =>
    req<{ delivered: string[] }>("/api/settings/test-notify", {
      method: "POST",
      body: payload ? JSON.stringify(payload) : undefined,
    }),

  listVoiceprints: (vtuberId: number) =>
    req<VoiceprintRecord[]>(`/api/vtubers/${vtuberId}/voiceprints`),
  enrollVoiceprint: (vtuberId: number, payload: { filename: string; content_base64: string }) =>
    req<VoiceprintRecord>(`/api/vtubers/${vtuberId}/voiceprints`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteVoiceprint: (id: number) =>
    req<{ deleted: boolean }>(`/api/voiceprints/${id}`, { method: "DELETE" }),

  getAutostart: () => req<{ supported: boolean; enabled: boolean }>("/api/system/autostart"),
  setAutostart: (enabled: boolean) =>
    req<{ supported: boolean; enabled: boolean }>("/api/system/autostart", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),

  getNonokaCapabilities: () => req<NonokaCapabilities>("/api/system/nonoka-capabilities"),
  getNonokaKnowledge: () => req<{ entries: NonokaKnowledgeEntry[] }>("/api/system/nonoka-knowledge"),
  getNonokaSettings: () => req<NonokaSettingsSnapshot>("/api/system/nonoka-settings"),
  updateNonokaSettings: (keys: Record<string, string | null>) =>
    req<NonokaSettingsSnapshot>("/api/system/nonoka-settings", {
      method: "PUT",
      body: JSON.stringify({ keys }),
    }),

  testProxy: (payload?: { proxy_mode?: "system" | "custom" | "none"; proxy?: string }) =>
    req<ProxyTestResult>("/api/system/test-proxy", {
      method: "POST",
      body: JSON.stringify(payload || {}),
    }),
  getToolsCatalog: () => req<ToolCatalogItem[]>("/api/tools/catalog"),
  checkToolsUpdates: () =>
    req<{ latest: Record<string, string>; catalog: ToolCatalogItem[] }>("/api/tools/check-updates", {
      method: "POST",
    }),
  installTool: (toolId: string) =>
    req<{ tool_id: string; status: string }>("/api/tools/install", {
      method: "POST",
      body: JSON.stringify({ tool_id: toolId }),
    }),

  getCookiesStatus: () =>
    req<{ youtube: CookieStatusItem; bilibili: CookieStatusItem }>("/api/settings/cookies/status"),
  saveYoutubeCookies: (content: string) =>
    req<CookieStatusItem>("/api/settings/cookies/youtube", {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),
  clearYoutubeCookies: () =>
    req<CookieStatusItem>("/api/settings/cookies/youtube", { method: "DELETE" }),
  saveBilibiliCookies: (content: string) =>
    req<CookieStatusItem>("/api/settings/cookies/bilibili", {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),
  clearBilibiliCookies: () =>
    req<CookieStatusItem>("/api/settings/cookies/bilibili", { method: "DELETE" }),
  startBiliQrLogin: () =>
    req<BiliQrStartResult>("/api/bilibili/qr/start", { method: "POST" }),
  pollBiliQrLogin: (auth_code: string) =>
    req<BiliQrPollResult>("/api/bilibili/qr/poll", {
      method: "POST",
      body: JSON.stringify({ auth_code }),
    }),

  devPickLocalFile: (kind: "video" | "image" = "video") =>
    req<{ path: string }>("/api/dev/pick-local-file", {
      method: "POST",
      body: JSON.stringify({ kind }),
    }),
  devImportLocalVideo: (payload: {
    video_path: string;
    title?: string;
    vtuber_id?: number | null;
    thumbnail_path?: string;
    source_url?: string;
  }) =>
    req<VideoRecord>("/api/dev/import-local-video", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};

export function connectEventStream(
  onEvent: (ev: LiveEvent) => void,
  onOpen?: (isReconnect: boolean) => void
): () => void {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  const url = `${proto}://${window.location.host}/ws/events`;
  let closed = false;
  let hasOpenedOnce = false;
  let ws: WebSocket | null = null;
  let retryTimer: number | undefined;
  let backoffMs = 1000;

  const open = () => {
    if (closed) return;
    ws = new WebSocket(url);
    ws.onopen = () => {
      if (closed) return;
      backoffMs = 1000;
      const isReconnect = hasOpenedOnce;
      hasOpenedOnce = true;
      onOpen?.(isReconnect);
    };
    ws.onmessage = (msg) => {
      if (closed) return;
      try {
        onEvent(JSON.parse(msg.data) as LiveEvent);
      } catch {
        // ignore malformed frames
      }
    };
    ws.onclose = () => {
      if (!closed) {
        const delay = backoffMs;
        backoffMs = Math.min(15000, Math.round(backoffMs * 1.6));
        retryTimer = window.setTimeout(open, delay);
      }
    };
  };

  open();
  return () => {
    closed = true;
    if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    ws?.close();
  };
}
