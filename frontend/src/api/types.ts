export type NonokaStatus =
  | "READY"
  | "NOT_INSTALLED"
  | "RUNTIME_INCOMPLETE"
  | "CONFLICT_DESKTOP_RUNNING";

export type VideoStatus =
  | "DISCOVERED"
  | "SKIPPED"
  | "WAITING_COOLDOWN"
  | "QUEUED_DOWNLOAD"
  | "DOWNLOADING"
  | "QUEUED_AI"
  | "PROCESSING_AI"
  | "COLORING_ASS"
  | "RENDERING"
  | "POST_PROCESSING"
  | "PENDING_REVIEW"
  | "UPLOADING"
  | "UPLOADED"
  | "CLEANED"
  | "FAILED";

export type CleanupMode = "keep_forever" | "max_size_gb" | "max_age_days" | "hybrid";
export type PublishMode = "private" | "scheduled" | "public";
export type EngineBackend = "nonoka" | "finesub";

export interface BilibiliPartition {
  tid: number;
  name: string;
}

export interface BilibiliSeasonSection {
  id: number;
  title: string;
  ep_count: number;
}

export interface BilibiliSeason {
  id: number;
  title: string;
  desc: string;
  cover: string;
  ep_count: number;
  sections: BilibiliSeasonSection[];
  default_section_id: number | null;
}

export interface BilibiliSeasonsResponse {
  configured: boolean;
  seasons: BilibiliSeason[];
  error: string;
}

export type TimelineMode = "auto" | "qa_list" | "highlights";
export type TimelineLlmProviderMode = "nonoka_first" | "custom_openai" | "nonoka_only";
export type TimelineOverflowPolicy = "split_reply" | "compact";

export interface TimelineConfig {
  enabled: boolean;
  auto_generate_on_post_process: boolean;
  default_mode: TimelineMode;
  min_duration_sec: number;
  lead_in_sec: number;
  use_youtube_chapters: boolean;
  llm_role: "general_capable" | "lightweight";
  llm_provider_mode: TimelineLlmProviderMode;
  custom_llm_base_url: string;
  custom_llm_api_key: string;
  custom_llm_model: string;
  custom_llm_timeout_sec: number;
  auto_post_comment: boolean;
  auto_pin_comment: boolean;
  comment_overflow_policy: TimelineOverflowPolicy;
  comment_header: string;
  comment_max_wait_hours: number;
  enable_chapters: boolean;
  auto_submit_chapters: boolean;
  chapters_max_count: number;
  chapters_min_gap_sec: number;
  chapters_max_title_len: number;
  chapters_merge_qa: boolean;
  include_in_desc: boolean;
}

export interface TimelineOverride {
  enabled?: boolean;
  auto_generate_on_post_process?: boolean;
  default_mode?: TimelineMode;
  min_duration_sec?: number;
  auto_post_comment?: boolean;
  auto_pin_comment?: boolean;
  enable_chapters?: boolean;
  auto_submit_chapters?: boolean;
  include_in_desc?: boolean;
}

export interface TimelineSystemSummary {
  enabled: boolean;
  enable_chapters: boolean;
  auto_post_comment: boolean;
  auto_submit_chapters: boolean;
  llm_provider_mode: TimelineLlmProviderMode;
  custom_llm_configured: boolean;
}

export interface TimelineItem {
  id: string;
  seg_id?: number | null;
  start_sec: number;
  end_sec?: number | null;
  label: string;
  detail: string;
  importance: number;
  selected: boolean;
}

export interface TimelineChapter {
  id: string;
  from_sec: number;
  to_sec: number;
  title: string;
  selected: boolean;
}

export interface TimelinePublishOptions {
  auto_post_comment: boolean;
  auto_pin_comment: boolean;
  enable_chapters: boolean;
  auto_submit_chapters: boolean;
  comment_header: string;
  comment_overflow_policy: TimelineOverflowPolicy;
}

export interface TimelineSummaryDocument {
  schema_version: number;
  mode: TimelineMode;
  resolved_mode: "qa_list" | "highlights";
  detected_type: string;
  custom_prompt: string;
  model_used: string;
  provider_used: string;
  doc_hash: string;
  video_edit_hash: string;
  effective_duration_sec: number;
  used_youtube_chapters: boolean;
  warnings: string[];
  items: TimelineItem[];
  chapters: TimelineChapter[];
  publish_options: TimelinePublishOptions;
  generated_at: string;
  updated_at: string;
}

export interface TimelinePublishState {
  comment_status: string;
  comment_rpid: string;
  comment_reply_rpid: string;
  comment_error: string;
  chapters_status: string;
  chapters_error: string;
  queued_at: string;
}

export interface TimelineResponse {
  exists: boolean;
  has_subtitles: boolean;
  stale: boolean;
  stale_reason: string;
  summary: TimelineSummaryDocument | null;
  comment_parts: string[];
  comment_total_chars: number;
  chapters_copy_text: string;
  desc_outline: string;
  config_effective: {
    enabled: boolean;
    default_mode: TimelineMode;
    auto_post_comment: boolean;
    auto_pin_comment: boolean;
    enable_chapters: boolean;
    auto_submit_chapters: boolean;
    chapters_max_count: number;
    chapters_min_gap_sec: number;
    chapters_max_title_len: number;
    include_in_desc: boolean;
    llm_provider_mode: TimelineLlmProviderMode;
    custom_llm_configured: boolean;
  };
  publish_state: TimelinePublishState;
}

export interface PublishTemplate {
  id: number;
  name: string;
  title_prefix: string;
  title_template: string;
  desc_template: string;
  bili_tid: number;
  bili_tags: string[];
  bili_season_id?: number | null;
  bili_section_id?: number | null;
  publish_mode: PublishMode;
  delay_hours: number;
  is_default: boolean;
  timeline_override?: TimelineOverride | null;
  created_at: string;
  updated_at: string;
}

export interface SubtitleLaneStyle {
  visible: boolean;
  font: string;
  fontsize: number;
  spacing: number;
  bold: boolean;
  italic: boolean;
  underline: boolean;
  strikeout: boolean;
  alignment: number; // ASS numpad 1..9
  margin_v: number;
  margin_lr: number;
  text_color_mode: "fixed" | "oshi";
  text_color: string;
  outline_color_mode: "oshi" | "fixed";
  outline_color: string;
  outline: number;
  shadow: number;
  shadow_alpha: number;
  back_color: string;
}

export interface SubtitleStyleConfig {
  zh: SubtitleLaneStyle;
  ja: SubtitleLaneStyle;
  show_source_lane?: boolean;
  color_mode?: string;
  active_preset_id?: number | null;
}

export interface RenderEstimateResult {
  duration_sec: number;
  effective_height: number;
  encoder: string;
  video_kbps: number;
  audio_kbps: number;
  total_kbps: number;
  estimated_bytes: number;
  min_bytes: number;
  max_bytes: number;
  upload_minutes_5mbs: number;
  upload_minutes_10mbs: number;
  source_size_bytes: number;
  warning: string;
}

export interface SubtitlePreset {
  id: number;
  name: string;
  style: SubtitleStyleConfig;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

export interface NonokaModelOption {
  id: string;
  label: string;
  capability?: string;
}

export interface NonokaModelProvider {
  id: string;
  kind: "cloud" | "api" | "local";
  label: string;
  mode: "select" | "input";
  models: NonokaModelOption[];
  defaultModel: string;
  requiresKey: boolean;
  available: boolean;
  keyName: string;
  baseUrlName: string;
  customEndpoint: boolean;
  keyConfigured: boolean;
  groupId?: string;
  groupLabel?: string;
  tierLabel?: string;
  note?: string;
}

export interface NonokaSettingsSnapshot {
  schema: number;
  llmReady: boolean;
  llmKeyConfigured: boolean;
  retrievalKeyConfigured: boolean;
  modelRouting: {
    providers: NonokaModelProvider[];
    defaultRoute: { provider: string; model: string };
    taskRoutes: Array<{
      id: string;
      label: string;
      route: { provider: string; model: string };
    }>;
  };
  keys: Array<{ name: string; label: string; configured: boolean; count: number }>;
  baseUrls: Array<{ name: string; label: string; value: string; defaultValue: string }>;
}

export interface CleanupPolicy {
  mode: CleanupMode;
  max_size_gb: number;
  target_watermark_ratio: number;
  max_age_days: number;
  delete_archives?: boolean;
}

export interface NonokaDetection {
  status: NonokaStatus;
  message: string;
  data_dir: string;
  install_dir: string;
  python_path: string;
  sidecar_script: string;
  engines_dir: string;
  desktop_running: boolean;
  details: Record<string, unknown>;
}

export interface ActiveUploadInfo {
  video_id: number;
  progress_pct: number;
  line: string;
  file_size_bytes: number;
  started_at: string;
}

export interface WorkerSnapshot {
  running: boolean;
  paused: boolean;
  concurrency: number;
  active_video_id: number | null;
  active_stage: string;
  active_progress?: number;
  active_line?: string;
  active_upload?: ActiveUploadInfo | null;
}

export interface CookieStatusItem {
  configured: boolean;
  line_count: number;
  path: string;
  updated_at: string;
  mid?: number;
  expires_at?: string;
  expired?: boolean;
  expiring_soon?: boolean;
  warning?: string;
}

export interface ProxyProbeItem {
  ok: boolean;
  status_code: number;
  latency_ms: number;
  error: string;
}

export interface ProxyTestResult {
  effective_proxy: string;
  youtube: ProxyProbeItem;
  bilibili: ProxyProbeItem;
}

export interface BiliQrStartResult {
  auth_code: string;
  qr_url: string;
  qr_image_data_url: string;
}

export interface BiliQrPollResult {
  status: "waiting" | "scanned" | "confirmed" | "expired" | "error";
  code: number;
  mid: number;
  message: string;
  cookie_status?: CookieStatusItem;
}

export interface ToolCatalogItem {
  id: string;
  name: string;
  description: string;
  exe: string;
  download_url: string;
  auto_install: boolean;
  installed: boolean;
  resolved_path: string;
  version?: string;
  latest_version?: string;
  has_update?: boolean;
  install_state: {
    running: boolean;
    progress: number;
    message: string;
    error: string;
  };
}

export interface NonokaKnowledgeEntry {
  id: string;
  name: string;
  category?: string;
  aliases?: string;
  description?: string;
}

export interface NonokaCapabilities {
  transcription_engines: Array<{
    id: string;
    label?: string;
    kind?: string;
    readiness?: { ready: boolean; issues?: Array<{ code: string; message: string }> };
  }>;
  correction_engines: Array<Record<string, unknown>>;
  devices: Array<{ id?: string; label?: string } | string>;
  settings: Record<string, unknown>;
}

export interface AutoUpdateConfig {
  enabled: boolean;
  auto_apply_when_idle: boolean;
}

export interface AppUpdateState {
  state:
    | "idle"
    | "downloading"
    | "extracting"
    | "ready_to_apply"
    | "waiting_for_idle"
    | "countdown"
    | "applying"
    | "error";
  version: string;
  asset_name: string;
  asset_url: string;
  progress_pct: number;
  downloaded_bytes: number;
  total_bytes: number;
  countdown_sec: number;
  message: string;
  error: string;
  self_update_supported: boolean;
  auto_apply: boolean;
  worker_busy?: boolean;
}

export interface UpdateCheckResult {
  status: "up_to_date" | "update_available" | "error";
  current_version: string;
  latest_version: string;
  has_update: boolean;
  release_name: string;
  release_notes: string;
  release_url: string;
  published_at: string;
  message: string;
  asset_name?: string;
  asset_url?: string;
  asset_size?: number;
  asset_sha256?: string;
  self_update_supported?: boolean;
  can_auto_update?: boolean;
  update_state?: AppUpdateState;
}

export interface SystemStatus {
  app_version?: string;
  developer_mode?: boolean;
  engine_backend?: EngineBackend;
  nonoka: NonokaDetection;
  nonoka_detection?: NonokaDetection;
  finesub_detection?: NonokaDetection;
  nonoka_desktop_exe?: string;
  nonoka_desktop_running?: boolean;
  onboarding?: {
    dep_check_dismissed: boolean;
  };
  can_run_ai: boolean;
  worker: WorkerSnapshot;
  tools: {
    yt_dlp: string;
    ffmpeg: string;
    node: string;
    biliup?: string;
    biliup_available: boolean;
    biliup_logged_in: boolean;
  };
  cookies?: {
    youtube: CookieStatusItem;
    bilibili: CookieStatusItem;
  };
  cleanup_policy: CleanupPolicy;
  monitor?: {
    poll_interval_minutes: number;
    post_stream_cooldown_minutes: number;
  };
  proxy?: {
    mode: "system" | "custom" | "none";
    custom_proxy: string;
    system_proxy: string;
    effective_proxy: string;
  };
  timeouts?: TimeoutSettings;
  retry?: RetrySettings;
  auto_upload_all?: boolean;
  timeline?: TimelineSystemSummary;
  auto_update?: AutoUpdateConfig;
  update_state?: AppUpdateState;
  ai_engine_profiles?: Record<string, AiEngineProfile>;
  data_dir: string;
}

export interface AiEngineProfile {
  label: string;
  recommended_chunk_minutes: number;
  paid_cloud: boolean;
  risk_note: string;
}

export interface TimeoutSettings {
  download_stall_minutes: number;
  download_max_minutes: number;
  ai_stall_minutes?: number;
  ai_max_minutes?: number;
  render_stall_minutes: number;
  render_max_minutes: number;
  upload_max_minutes: number;
}

export interface RetrySettings {
  enabled: boolean;
  max_attempts: number;
  base_delay_sec: number;
  max_delay_sec: number;
}

export interface Vtuber {
  id: number;
  name: string;
  aliases?: string;
  channel_id: string;
  channel_url: string;
  platform: string;
  primary_color: string;
  secondary_color: string;
  knowledge_subject: string;
  badge_text: string;
  bili_tid: number;
  bili_tags: string[];
  bili_season_id?: number | null;
  bili_section_id?: number | null;
  max_auto_duration_sec: number;
  min_auto_duration_sec?: number;
  skip_shorts?: boolean;
  title_include_keywords?: string;
  title_exclude_keywords?: string;
  long_video_policy: "subtitle_only" | "skip" | "full";
  allow_repost_confirmed: boolean;
  keep_forever: boolean;
  enabled: boolean;
  publish_template_id?: number | null;
  avatar_url?: string;
  avatar_cached?: boolean;
  avatar_version?: number;
  auto_upload?: boolean;
  last_poll_at?: string;
  last_poll_status?: string;
  last_poll_error?: string;
  created_at: string;
  updated_at: string;
}

export interface VideoRecord {
  id: number;
  platform: string;
  video_id: string;
  vtuber_id: number | null;
  collab_vtuber_ids?: number[] | null;
  title_orig: string;
  title_zh: string;
  title_zh_raw?: string;
  desc_orig: string;
  desc_zh: string;
  summary_zh_raw?: string;
  publish_template_id?: number | null;
  bili_tid?: number | null;
  bili_tags?: string[] | null;
  bili_season_id?: number | null;
  bili_section_id?: number | null;
  publish_mode?: PublishMode | null;
  delay_hours?: number | null;
  source_url: string;
  published_at: string;
  duration_sec: number;
  live_status: string;
  status: VideoStatus;
  work_dir: string;
  nonoka_video_id: string;
  nonoka_task_id?: string;
  nonoka_task_sig?: string;
  bvid: string;
  keep_forever: boolean;
  priority?: number;
  cooldown_until: string;
  retry_count?: number;
  next_retry_at?: string;
  error_msg: string;
  timeline_comment_status?: string;
  timeline_comment_rpid?: string;
  timeline_comment_reply_rpid?: string;
  timeline_comment_error?: string;
  timeline_chapters_status?: string;
  timeline_chapters_error?: string;
  timeline_queued_at?: string;
  has_local_dir?: boolean;
  has_video_file?: boolean;
  created_at: string;
  updated_at: string;
}

export interface NonokaSyncStatus {
  available: boolean;
  has_changes: boolean;
  subtitle_changed: boolean;
  video_edit_changed: boolean;
  doc_rev: number | null;
  rendered_doc_rev: number | null;
  video_edit_pieces: Array<{ t0: number; t1: number }>;
  video_edit_summary: string;
  effective_duration_sec: number;
  rendered_duration_sec: number;
  message: string;
}

export interface CoverSettings {
  badge_text: string;
  accent_hex: string;
  position: "top-left" | "top-right" | "bottom-left" | "bottom-right";
  has_custom_base: boolean;
}

export interface ReviewBundle {
  video: VideoRecord;
  vtuber: Vtuber | null;
  samples: Array<{ time: string; ja: string; zh: string }>;
  files: {
    "cover_marked.jpg": boolean;
    "source.jpg": boolean;
    "output.mp4": boolean;
    "final.ass": boolean;
    "final.srt": boolean;
  };
  output_mtime?: number;
  nonoka_sync?: NonokaSyncStatus;
  cover_settings?: CoverSettings;
}

export interface StorageSummary {
  total_bytes: number;
  raw_media_bytes: number;
  rendered_bytes: number;
  archive_bytes: number;
  reclaimable_bytes: number;
  policy: CleanupPolicy;
  items: Array<{
    video_row_id: number;
    video_id: string;
    title: string;
    status: VideoStatus;
    keep_forever: boolean;
    vtuber_keep_forever: boolean;
    reclaimable_bytes: number;
    archive_bytes: number;
    has_local_dir?: boolean;
    updated_at: string;
  }>;
}

export interface LiveEvent {
  type: string;
  timestamp: string;
  payload: Record<string, unknown>;
}

export interface TaskRunRecord {
  id: number;
  video_row_id: number;
  stage: string;
  status: string;
  progress_pct: number;
  nonoka_task_id: string;
  started_at: string;
  finished_at: string;
  log_path: string;
  error_detail: string;
  log_tail?: string;
}

export interface VideoDetailResponse {
  video: VideoRecord;
  runs: TaskRunRecord[];
}

export interface VoiceprintRecord {
  id: number;
  vtuber_id: number;
  sample_path: string;
  model_version: string;
  dim: number;
  created_at: string;
}

