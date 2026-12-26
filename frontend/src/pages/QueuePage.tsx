import React, { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api/client";
import type { TaskRunRecord, VideoDetailResponse, VideoRecord, VideoStatus, Vtuber } from "../api/types";
import { useDialog } from "../components/ConfirmDialog";
import { DevImportCard } from "../components/DevImportCard";
import { Icon } from "../components/Icon";
import { MdSwitch } from "../components/MdSwitch";
import { VideoStatusPill } from "../components/StatusPill";
import { VtuberAvatar } from "../components/VtuberAvatar";
import { formatDuration } from "../theme/color";

const STAGE_LABEL_MAP: Record<string, string> = {
  download: "1. 下载原片",
  ai: "2. AI 听译与分轨",
  colorize: "3. 应援色分轨",
  render: "4. FFmpeg 硬压制",
  post_process: "5. 文案与封面",
  upload: "6. B 站投稿",
};

const RUN_STATUS_META: Record<string, { label: string; tone: "primary" | "success" | "warning" | "error" | "neutral" }> = {
  running: { label: "运行中", tone: "primary" },
  completed: { label: "已完成", tone: "success" },
  failed: { label: "失败", tone: "error" },
  cancelled: { label: "已取消", tone: "neutral" },
  interrupted: { label: "重启中断", tone: "warning" },
};

function formatElapsedBetween(startIso?: string, endIso?: string): string {
  if (!startIso) return "-";
  const s = Date.parse(startIso);
  if (Number.isNaN(s)) return "-";
  const e = endIso ? Date.parse(endIso) : Date.now();
  if (Number.isNaN(e) || e < s) return "-";
  const sec = Math.max(0, Math.round((e - s) / 1000));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const rem = sec % 60;
  if (m < 60) return `${m}m ${rem}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

type QueueSortBy =
  | "created_at"
  | "updated_at"
  | "published_at"
  | "status_priority"
  | "duration_sec"
  | "title";
type QueueSortDir = "desc" | "asc";

const STATUS_PRIORITY_RANK: Record<VideoStatus, number> = {
  UPLOADING: 1,
  DOWNLOADING: 2,
  PROCESSING_AI: 3,
  COLORING_ASS: 4,
  RENDERING: 5,
  POST_PROCESSING: 6,
  PENDING_REVIEW: 7,
  QUEUED_AI: 8,
  QUEUED_DOWNLOAD: 9,
  WAITING_COOLDOWN: 10,
  DISCOVERED: 11,
  FAILED: 12,
  UPLOADED: 13,
  SKIPPED: 14,
  CLEANED: 15,
};

function parseTimestampMs(raw?: string): number {
  if (!raw) return 0;
  const trimmed = raw.trim();
  if (!trimmed) return 0;
  // Normalize YYYY-MM-DD (no time) safely as UTC start-of-day
  const normalized = /^\d{4}-\d{2}-\d{2}$/.test(trimmed) ? `${trimmed}T00:00:00Z` : trimmed;
  const ms = Date.parse(normalized);
  return Number.isNaN(ms) ? 0 : ms;
}

function formatShortTime(raw?: string, dateOnly = false): string {
  const ms = parseTimestampMs(raw);
  if (!ms) return "-";
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  const mm = pad(d.getMonth() + 1);
  const dd = pad(d.getDate());
  if (dateOnly) {
    return `${d.getFullYear()}-${mm}-${dd}`;
  }
  const nowYear = new Date().getFullYear();
  const datePart = d.getFullYear() === nowYear ? `${mm}-${dd}` : `${d.getFullYear()}-${mm}-${dd}`;
  return `${datePart} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

interface Props {
  videos: VideoRecord[];
  vtubers: Vtuber[];
  developerMode?: boolean;
  autoOpenUrlForm?: boolean;
  onConsumeAutoOpen?: () => void;
  onRefresh: () => Promise<void>;
  onOpenReview: (videoId: number) => void;
  onToast: (msg: string) => void;
}

const FILTERS: Array<{ id: string; label: string; statuses?: VideoStatus[] }> = [
  { id: "all", label: "全部" },
  {
    id: "active",
    label: "处理中",
    statuses: [
      "WAITING_COOLDOWN",
      "QUEUED_DOWNLOAD",
      "DOWNLOADING",
      "QUEUED_AI",
      "PROCESSING_AI",
      "COLORING_ASS",
      "RENDERING",
      "POST_PROCESSING",
      "UPLOADING",
    ],
  },
  { id: "review", label: "待审片", statuses: ["PENDING_REVIEW"] },
  { id: "done", label: "已投稿", statuses: ["UPLOADED", "CLEANED"] },
  { id: "failed", label: "失败 / 跳过", statuses: ["FAILED", "SKIPPED"] },
];

export const QueuePage: React.FC<Props> = ({
  videos,
  vtubers,
  developerMode = false,
  autoOpenUrlForm = false,
  onConsumeAutoOpen,
  onRefresh,
  onOpenReview,
  onToast,
}) => {
  const dialog = useDialog();
  const [filter, setFilter] = useState("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [vtuberFilter, setVtuberFilter] = useState<string>("all");
  const [sortBy, setSortBy] = useState<QueueSortBy>(() => {
    const saved = window.localStorage.getItem("ay_queue_sort_by");
    if (
      saved === "created_at" ||
      saved === "updated_at" ||
      saved === "published_at" ||
      saved === "status_priority" ||
      saved === "duration_sec" ||
      saved === "title"
    ) {
      return saved;
    }
    return "created_at";
  });
  const [sortDir, setSortDir] = useState<QueueSortDir>(() => {
    const saved = window.localStorage.getItem("ay_queue_sort_dir");
    return saved === "asc" ? "asc" : "desc";
  });
  const [showUrlForm, setShowUrlForm] = useState(false);
  const [urlInput, setUrlInput] = useState("");
  const [urlVtuberId, setUrlVtuberId] = useState("");
  const [urlCollabIds, setUrlCollabIds] = useState<number[]>([]);
  const [urlAllowLiveWait, setUrlAllowLiveWait] = useState(false);
  const [urlTitle, setUrlTitle] = useState("");
  const [submittingUrl, setSubmittingUrl] = useState(false);
  const [showDevImport, setShowDevImport] = useState(false);
  const [expandedErrId, setExpandedErrId] = useState<number | null>(null);
  const [exportingDiag, setExportingDiag] = useState(false);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [busyVideoIds, setBusyVideoIds] = useState<Set<number>>(() => new Set());
  const [batchDeleting, setBatchDeleting] = useState(false);

  const runRowAction = async (videoId: number, action: () => Promise<void>) => {
    if (busyVideoIds.has(videoId)) return;
    setBusyVideoIds((prev) => {
      const next = new Set(prev);
      next.add(videoId);
      return next;
    });
    try {
      await action();
    } finally {
      setBusyVideoIds((prev) => {
        if (!prev.has(videoId)) return prev;
        const next = new Set(prev);
        next.delete(videoId);
        return next;
      });
    }
  };
  const [batchFailedItems, setBatchFailedItems] = useState<Array<{ url: string; error: string }>>([]);
  const [detailVideoId, setDetailVideoId] = useState<number | null>(null);
  const [detailData, setDetailData] = useState<VideoDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [expandedRunLogId, setExpandedRunLogId] = useState<number | null>(null);
  const detailReqSeqRef = useRef(0);
  const detailVideoIdRef = useRef<number | null>(null);
  detailVideoIdRef.current = detailVideoId;
  const urlInputRef = useRef<HTMLTextAreaElement | null>(null);

  const handleExportDiagnostics = async () => {
    setExportingDiag(true);
    try {
      const filename = await api.downloadDiagnosticsBundle();
      onToast(`已导出脱敏诊断日志包：${filename}`);
    } catch (err) {
      onToast(`导出诊断包失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setExportingDiag(false);
    }
  };
  const vtbMap = useMemo(() => new Map(vtubers.map((v) => [v.id, v])), [vtubers]);

  useEffect(() => {
    window.localStorage.setItem("ay_queue_sort_by", sortBy);
  }, [sortBy]);

  useEffect(() => {
    window.localStorage.setItem("ay_queue_sort_dir", sortDir);
  }, [sortDir]);
  const ACTIVE_STATUSES = new Set<VideoStatus>([
    "WAITING_COOLDOWN",
    "QUEUED_DOWNLOAD",
    "DOWNLOADING",
    "QUEUED_AI",
    "PROCESSING_AI",
    "COLORING_ASS",
    "RENDERING",
    "POST_PROCESSING",
    "UPLOADING",
  ]);

  useEffect(() => {
    if (autoOpenUrlForm) {
      setShowUrlForm(true);
      onConsumeAutoOpen?.();
      window.setTimeout(() => urlInputRef.current?.focus(), 80);
    }
  }, [autoOpenUrlForm, onConsumeAutoOpen]);

  const parsedInputUrls = useMemo(
    () =>
      urlInput
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean),
    [urlInput]
  );
  const isBatchOrPlaylistInput = useMemo(
    () =>
      parsedInputUrls.length > 1 ||
      parsedInputUrls.some(
        (u) =>
          (u.toLowerCase().includes("youtube.com/") || u.toLowerCase().includes("youtu.be/")) &&
          u.toLowerCase().includes("/playlist?")
      ),
    [parsedInputUrls]
  );

  const handleEnqueueUrl = async (forceAllowLiveWait?: boolean) => {
    if (parsedInputUrls.length === 0) {
      onToast("请粘贴要处理的视频链接（支持单条、多行批量或播放列表链接）");
      return;
    }
    const allowLive = forceAllowLiveWait ?? urlAllowLiveWait;
    setSubmittingUrl(true);
    setBatchFailedItems([]);
    try {
      if (isBatchOrPlaylistInput) {
        const res = await api.enqueueVideoBatch({
          urls: parsedInputUrls,
          vtuber_id: urlVtuberId ? Number(urlVtuberId) : null,
          allow_live_wait: allowLive,
          collab_vtuber_ids: urlCollabIds.length > 0 ? urlCollabIds : undefined,
        });
        await onRefresh();
        const okCount = res.added.length + res.requeued.length + res.waiting_live.length;
        const parts: string[] = [];
        if (res.added.length > 0) parts.push(`新增 ${res.added.length} 条`);
        if (res.requeued.length > 0) parts.push(`重入队 ${res.requeued.length} 条`);
        if (res.waiting_live.length > 0) parts.push(`托管等待 ${res.waiting_live.length} 条`);
        if (res.failed.length > 0) parts.push(`失败 ${res.failed.length} 条`);
        if (res.expanded_from_playlists > 0) {
          parts.push(`含播放列表展开 ${res.expanded_from_playlists} 条`);
        }
        if (res.truncated_count && res.truncated_count > 0) {
          parts.push(`超出上限未提交 ${res.truncated_count} 条`);
        }
        onToast(
          okCount > 0
            ? `批量入队完成：${parts.join("，")}`
            : `批量入队未成功：${res.failed[0]?.error || "请检查链接格式"}`
        );
        if (res.failed.length > 0) {
          setBatchFailedItems(res.failed);
        } else {
          setUrlInput("");
          setUrlTitle("");
          setUrlCollabIds([]);
          setShowUrlForm(false);
        }
        return;
      }

      const trimmed = parsedInputUrls[0];
      const res = await api.enqueueVideoUrl({
        url: trimmed,
        vtuber_id: urlVtuberId ? Number(urlVtuberId) : null,
        title: urlTitle.trim(),
        allow_live_wait: allowLive,
        collab_vtuber_ids: urlCollabIds.length > 0 ? urlCollabIds : undefined,
      });
      setUrlInput("");
      setUrlTitle("");
      setUrlCollabIds([]);
      setShowUrlForm(false);
      await onRefresh();
      const matchHint = res.matched_vtuber ? `（已绑定 VTB：${res.matched_vtuber}）` : "";
      const collabHint =
        res.collab_vtuber_ids && res.collab_vtuber_ids.length >= 2
          ? `（已识别 ${res.collab_vtuber_ids.length} 位联动 VTB）`
          : "";
      if (res.waiting_live) {
        onToast(
          `已托管等待下播：${res.video.title_orig || res.video.video_id}${matchHint}${collabHint}（下播生成回放后将自动下载烤肉）`
        );
      } else {
        onToast(
          res.requeued
            ? `已重新入队并开始全自动流程：${res.video.title_orig || res.video.video_id}${matchHint}${collabHint}`
            : `已加入全自动流程：${res.video.title_orig || res.video.video_id}${matchHint}${collabHint}`
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      const isLiveErr =
        !allowLive &&
        (msg.includes("尚未开播") ||
          msg.includes("正在直播") ||
          msg.includes("刚结束转码") ||
          msg.includes("等待回放"));
      if (isLiveErr) {
        setSubmittingUrl(false);
        const ok = await dialog.confirm({
          title: "检测到未开播 / 直播中视频",
          message: "该链接当前尚未开播、正在直播或刚结束转码，是否将其加入自动托管等待队列？",
          details: [
            "系统将每隔数分钟自动检测一次直播状态",
            "待直播结束并生成回放后，自动触发下载、听译、分色压制全流程",
          ],
          confirmLabel: "一键托管等待下播",
          cancelLabel: "暂不添加",
          icon: "refresh",
        });
        if (ok) {
          await handleEnqueueUrl(true);
        }
        return;
      }
      onToast(`添加失败：${msg}`);
    } finally {
      setSubmittingUrl(false);
    }
  };

  const statusCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const f of FILTERS) {
      counts[f.id] = f.statuses
        ? videos.filter((v) => f.statuses!.includes(v.status)).length
        : videos.length;
    }
    return counts;
  }, [videos]);

  const currentFilter = FILTERS.find((f) => f.id === filter);
  const filtered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = videos.filter((v) => {
      if (currentFilter?.statuses && !currentFilter.statuses.includes(v.status)) {
        return false;
      }
      if (vtuberFilter === "none") {
        if (v.vtuber_id != null) return false;
      } else if (vtuberFilter !== "all") {
        if (v.vtuber_id !== Number(vtuberFilter)) return false;
      }
      if (q) {
        const vtbName = (v.vtuber_id != null ? vtbMap.get(v.vtuber_id)?.name : "") || "";
        const hay = `${v.title_zh} ${v.title_orig} ${v.video_id} ${v.bvid} ${vtbName} ${v.error_msg}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const dir = sortDir === "asc" ? 1 : -1;
    return [...list].sort((a, b) => {
      let cmp = 0;
      if (sortBy === "status_priority") {
        const ra = STATUS_PRIORITY_RANK[a.status] ?? 99;
        const rb = STATUS_PRIORITY_RANK[b.status] ?? 99;
        // For status priority, "desc" means highest priority first (rank 1 -> 15)
        cmp = sortDir === "desc" ? ra - rb : rb - ra;
        if (cmp === 0) {
          cmp = (b.priority || 0) - (a.priority || 0);
        }
        if (cmp === 0) {
          cmp = parseTimestampMs(b.updated_at) - parseTimestampMs(a.updated_at);
        }
        return cmp !== 0 ? cmp : b.id - a.id;
      }
      if (sortBy === "created_at") {
        cmp = (parseTimestampMs(a.created_at) - parseTimestampMs(b.created_at)) * dir;
      } else if (sortBy === "updated_at") {
        cmp = (parseTimestampMs(a.updated_at) - parseTimestampMs(b.updated_at)) * dir;
      } else if (sortBy === "published_at") {
        const ta = parseTimestampMs(a.published_at) || parseTimestampMs(a.created_at);
        const tb = parseTimestampMs(b.published_at) || parseTimestampMs(b.created_at);
        cmp = (ta - tb) * dir;
      } else if (sortBy === "duration_sec") {
        cmp = ((a.duration_sec || 0) - (b.duration_sec || 0)) * dir;
      } else if (sortBy === "title") {
        const ta = (a.title_zh || a.title_orig || a.video_id).toLowerCase();
        const tb = (b.title_zh || b.title_orig || b.video_id).toLowerCase();
        cmp = ta.localeCompare(tb, "zh-CN") * dir;
      }
      return cmp !== 0 ? cmp : (a.id - b.id) * dir;
    });
  }, [videos, currentFilter, vtuberFilter, searchQuery, sortBy, sortDir, vtbMap]);

  const hasActiveFilters = filter !== "all" || vtuberFilter !== "all" || searchQuery.trim() !== "";

  useEffect(() => {
    const validIds = new Set(videos.filter((v) => !ACTIVE_STATUSES.has(v.status)).map((v) => v.id));
    setSelectedIds((prev) => {
      const next = prev.filter((id) => validIds.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [videos]);

  const selectableFilteredIds = useMemo(
    () => filtered.filter((v) => !ACTIVE_STATUSES.has(v.status)).map((v) => v.id),
    [filtered]
  );
  const selectableFilteredSet = useMemo(() => new Set(selectableFilteredIds), [selectableFilteredIds]);
  const visibleSelectedIds = useMemo(
    () => selectedIds.filter((id) => selectableFilteredSet.has(id)),
    [selectedIds, selectableFilteredSet]
  );
  const allSelected =
    selectableFilteredIds.length > 0 &&
    selectableFilteredIds.every((id) => visibleSelectedIds.includes(id));
  const someSelected = visibleSelectedIds.length > 0 && !allSelected;

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const toggleSelectAll = () => {
    if (allSelected) {
      setSelectedIds((prev) => prev.filter((id) => !selectableFilteredSet.has(id)));
    } else {
      setSelectedIds((prev) => Array.from(new Set([...prev, ...selectableFilteredIds])));
    }
  };

  const handleOpenFolder = async (v: VideoRecord) => {
    try {
      await api.openVideoFolder(v.id);
    } catch (err) {
      onToast(`打开目录失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleTogglePriority = async (v: VideoRecord) => {
    const nextPinned = !(v.priority && v.priority > 0);
    try {
      await api.setVideoPriority(v.id, nextPinned);
      onToast(
        nextPinned
          ? `已置顶优先处理：${v.title_zh || v.title_orig || v.video_id}`
          : `已取消置顶：${v.title_zh || v.title_orig || v.video_id}`
      );
      await onRefresh();
    } catch (err) {
      onToast(`调整优先级失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const loadVideoDetail = async (id: number) => {
    const seq = ++detailReqSeqRef.current;
    setDetailLoading(true);
    try {
      const res = await api.getVideoDetail(id);
      if (detailReqSeqRef.current !== seq || detailVideoIdRef.current !== id) return;
      setDetailData(res);
    } catch (err) {
      if (detailReqSeqRef.current !== seq || detailVideoIdRef.current !== id) return;
      onToast(`读取任务详情失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      if (detailReqSeqRef.current === seq) {
        setDetailLoading(false);
      }
    }
  };

  const closeVideoDetail = () => {
    detailReqSeqRef.current += 1;
    setDetailVideoId(null);
  };

  const openVideoDetail = (id: number) => {
    detailVideoIdRef.current = id;
    setDetailVideoId(id);
    setDetailData(null);
    setExpandedRunLogId(null);
    loadVideoDetail(id);
  };

  useEffect(() => {
    if (detailVideoId == null) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        closeVideoDetail();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [detailVideoId]);

  const handleBatchDelete = async () => {
    if (visibleSelectedIds.length === 0 || batchDeleting) return;
    const selectedVideos = filtered.filter((v) => visibleSelectedIds.includes(v.id));
    const hasLocalFiles = selectedVideos.some(
      (v) => v.has_local_dir === true || (v.has_local_dir === undefined && Boolean(v.work_dir))
    );
    const hasFinishedOrPinned = selectedVideos.some(
      (v) => (v.status !== "FAILED" && v.status !== "SKIPPED") || v.keep_forever
    );

    let deleteFiles = false;
    if (!hasLocalFiles) {
      const ok = await dialog.confirm({
        title: "批量移除任务记录",
        message: `确定从任务队列移除已勾选的 ${selectedVideos.length} 条任务记录吗？`,
        confirmLabel: "确认删除",
        tone: "danger",
        icon: "delete",
      });
      if (!ok) return;
    } else {
      const choice = await dialog.choose({
        title: "批量删除任务",
        message: hasFinishedOrPinned
          ? `已勾选 ${selectedVideos.length} 条任务（包含已投稿、待审片或永久锁定记录），请选择删除方式：`
          : `已勾选 ${selectedVideos.length} 条失败/跳过任务，请选择删除方式：`,
        details: hasFinishedOrPinned
          ? [
              "「仅移除记录」仅从队列删除记录，保留本地视频与字幕目录",
              "「删除记录并清理本地文件」会一并删除这些任务的本地目录（不可撤销）",
            ]
          : [
              "「删除并清理缓存」会同时移除所选任务的本地缓存文件夹（不可撤销）",
              "「仅移除记录」仅删除队列记录，保留本地缓存文件",
            ],
        tone: "danger",
        icon: "delete",
        actions: [
          { id: "cancel", label: "取消", variant: "text" },
          { id: "records_only", label: "仅移除记录", variant: "outlined" },
          {
            id: "with_files",
            label: hasFinishedOrPinned ? "删除记录并清理本地文件" : "删除并清理缓存",
            variant: "danger",
          },
        ],
      });
      if (!choice || choice === "cancel") return;
      deleteFiles = choice === "with_files";
    }

    setBatchDeleting(true);
    try {
      const res = await api.batchDeleteVideos({
        video_row_ids: visibleSelectedIds,
        delete_files: deleteFiles,
      });
      const deletedSet = new Set(res.deleted_ids);
      setSelectedIds((prev) => prev.filter((id) => !deletedSet.has(id)));
      const filesHint =
        res.files_deleted_ids.length > 0 ? `（其中 ${res.files_deleted_ids.length} 条已清理本地文件夹）` : "";
      const skippedHint =
        res.skipped_active_ids.length > 0 ? `，跳过 ${res.skipped_active_ids.length} 条正在执行的任务` : "";
      onToast(`已批量删除 ${res.deleted_ids.length} 条任务${filesHint}${skippedHint}`);
      await onRefresh();
    } catch (err) {
      onToast(`批量删除失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBatchDeleting(false);
    }
  };

  const handleSortHeaderClick = (col: QueueSortBy) => {
    if (sortBy === col) {
      setSortDir((d) => (d === "desc" ? "asc" : "desc"));
    } else {
      setSortBy(col);
      setSortDir(col === "title" ? "asc" : "desc");
    }
  };

  const sortIndicator = (col: QueueSortBy) =>
    sortBy === col ? (sortDir === "desc" ? " ↓" : " ↑") : "";

  const handleRetry = async (v: VideoRecord, fresh = false) => {
    await runRowAction(v.id, async () => {
      try {
        await api.retryVideo(v.id, undefined, fresh);
        onToast(
          fresh
            ? `已清除旧任务缓存并全新重跑：${v.video_id}`
            : `已断点续跑（保留已下载原片与 Nonoka 缓存）：${v.video_id}`
        );
        await onRefresh();
      } catch (err) {
        onToast(`重试失败：${err instanceof Error ? err.message : String(err)}`);
      }
    });
  };

  const handleRecolor = async (v: VideoRecord) => {
    await runRowAction(v.id, async () => {
      try {
        await api.recolorVideo(v.id);
        onToast(`已加入重配色压制队列：${v.video_id}`);
        await onRefresh();
      } catch (err) {
        onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
      }
    });
  };

  const handleRepairAi = async (v: VideoRecord) => {
    const ok = await dialog.confirm({
      title: "质检并补跑缺失字幕",
      message: `确定对「${v.title_zh || v.title_orig || v.video_id}」执行 AI 分片质检与补跑吗？`,
      details: [
        "已完整转写的分片会直接命中缓存跳过（不重复消耗额度）",
        "若发现某分片字幕大段缺失，将自动跳过卡死毒点并切短补跑，随后重新分色压制",
      ],
      confirmLabel: "开始补跑",
      icon: "refresh",
    });
    if (!ok) return;
    await runRowAction(v.id, async () => {
      try {
        await api.retryVideo(v.id, "QUEUED_AI", false);
        onToast(`已加入分片质检补跑队列（复用健康分片缓存）：${v.video_id}`);
        await onRefresh();
      } catch (err) {
        onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
      }
    });
  };

  const handleCancel = async (v: VideoRecord) => {
    const ok = await dialog.confirm({
      title: "取消当前任务",
      message: `确定取消任务「${v.title_zh || v.title_orig || v.video_id}」吗？`,
      details: ["已完成的 AI 阶段缓存仍会保留，后续可随时断点续跑"],
      confirmLabel: "取消任务",
      cancelLabel: "继续执行",
      tone: "warning",
      icon: "warning",
    });
    if (!ok) return;
    await runRowAction(v.id, async () => {
      try {
        const res = await api.cancelVideo(v.id);
        onToast(
          res.was_active
            ? `已向引擎发送取消指令，任务正在安全停止：${v.video_id}`
            : `已取消排队任务：${v.video_id}`
        );
        await onRefresh();
      } catch (err) {
        onToast(`取消失败：${err instanceof Error ? err.message : String(err)}`);
      }
    });
  };

  const handleDelete = async (v: VideoRecord) => {
    const cleanFiles = (v.status === "FAILED" || v.status === "SKIPPED") && !v.keep_forever;
    const ok = await dialog.confirm({
      title: cleanFiles ? "删除任务并清理缓存" : "移除任务记录",
      message: cleanFiles
        ? `确定删除任务「${v.title_zh || v.title_orig || v.video_id}」并清理其本地缓存文件吗？`
        : `确定从队列移除记录「${v.title_zh || v.title_orig || v.video_id}」吗？`,
      details: cleanFiles ? ["本地缓存目录将被删除，此操作不可撤销"] : ["不会删除已成品目录"],
      confirmLabel: cleanFiles ? "删除并清理" : "移除记录",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    await runRowAction(v.id, async () => {
      try {
        const res = await api.deleteVideo(v.id, cleanFiles);
        onToast(res.files_deleted ? `已删除任务并清理缓存：${v.video_id}` : `已移除任务记录：${v.video_id}`);
        await onRefresh();
      } catch (err) {
        onToast(`删除失败：${err instanceof Error ? err.message : String(err)}`);
      }
    });
  };

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>任务队列</h2>
          <p className="md-card-subtitle">按顺序逐个处理任务，支持断点续跑、改色重压与跳转审片台。</p>
        </div>
        <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
          <button
            type="button"
            className={`md-btn ${showUrlForm ? "tonal" : "filled"} sm`}
            onClick={() => {
              const next = !showUrlForm;
              setShowUrlForm(next);
              if (next) window.setTimeout(() => urlInputRef.current?.focus(), 80);
            }}
          >
            <Icon name={showUrlForm ? "close" : "add"} size={16} />
            {showUrlForm ? "收起链接添加" : "添加视频链接"}
          </button>
          <button
            type="button"
            className="md-btn outlined sm"
            disabled={exportingDiag}
            onClick={handleExportDiagnostics}
            title="导出脱敏诊断日志包（不含 Cookies 与 API Key）"
          >
            <Icon name="storage" size={15} />
            {exportingDiag ? "打包中..." : "导出诊断包"}
          </button>
          {developerMode && (
            <button
              type="button"
              className={`md-btn ${showDevImport ? "filled" : "tonal"} sm`}
              onClick={() => setShowDevImport((v) => !v)}
            >
              <Icon name="code" size={16} />
              {showDevImport ? "收起本地导入" : "导入本地视频（开发者）"}
            </button>
          )}
          {FILTERS.map((f) => (
            <button
              key={f.id}
              type="button"
              aria-pressed={filter === f.id}
              className={`md-chip ${filter === f.id ? "selected" : ""}`}
              onClick={() => setFilter(f.id)}
            >
              {filter === f.id && <Icon name="check" size={14} />}
              {f.label}
              <span className="tabular-nums" style={{ opacity: 0.72, fontSize: 11.5 }}>
                {statusCounts[f.id] ?? 0}
              </span>
            </button>
          ))}
        </div>
      </div>

      {/* Search, VTuber Filter & Multi-mode Sorting Bar */}
      <div
        className="md-card outlined md-row-between"
        style={{ padding: "12px 14px", gap: 10, flexWrap: "wrap", alignItems: "center" }}
      >
        <div className="md-row" style={{ flex: 1, minWidth: 240, gap: 8, flexWrap: "wrap" }}>
          <div style={{ position: "relative", flex: 1, minWidth: 210 }}>
            <input
              className="md-input"
              style={{ width: "100%", paddingRight: searchQuery ? 30 : 12 }}
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="搜索标题 / 视频 ID / BVID / VTB / 备注..."
            />
            {searchQuery && (
              <button
                type="button"
                className="md-icon-btn"
                style={{
                  position: "absolute",
                  right: 4,
                  top: "50%",
                  transform: "translateY(-50%)",
                  width: 24,
                  height: 24,
                }}
                onClick={() => setSearchQuery("")}
                title="清空搜索"
              >
                <Icon name="close" size={14} />
              </button>
            )}
          </div>

          <select
            className="md-select"
            style={{ width: 175 }}
            value={vtuberFilter}
            onChange={(e) => setVtuberFilter(e.target.value)}
            title="按 VTB 档案筛选"
          >
            <option value="all">全部 VTB 档案</option>
            <option value="none">未绑定 VTB</option>
            {vtubers.map((v) => (
              <option key={v.id} value={String(v.id)}>
                {v.name}
              </option>
            ))}
          </select>
        </div>

        <div className="md-row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <select
            className="md-select"
            style={{ width: 175 }}
            value={sortBy}
            onChange={(e) => {
              const next = e.target.value as QueueSortBy;
              setSortBy(next);
              setSortDir(next === "title" ? "asc" : "desc");
            }}
            title="任务列表排序方式"
          >
            <option value="created_at">按入队时间排序</option>
            <option value="updated_at">按最近更新排序</option>
            <option value="status_priority">按任务状态优先级</option>
            <option value="published_at">按原视频发布时间</option>
            <option value="duration_sec">按视频时长排序</option>
            <option value="title">按标题名称排序</option>
          </select>

          <button
            type="button"
            className="md-btn outlined sm"
            onClick={() => setSortDir((d) => (d === "desc" ? "asc" : "desc"))}
            title="切换升序 / 降序"
          >
            {sortBy === "status_priority"
              ? sortDir === "desc"
                ? "紧急优先 ↓"
                : "已完成优先 ↑"
              : sortBy === "title"
                ? sortDir === "asc"
                  ? "A→Z ↑"
                  : "Z→A ↓"
                : sortDir === "desc"
                  ? "降序 ↓"
                  : "升序 ↑"}
          </button>

          <span className="md-card-subtitle tabular-nums" style={{ whiteSpace: "nowrap" }}>
            {filtered.length} / {videos.length} 条
          </span>

          {hasActiveFilters && (
            <button
              type="button"
              className="md-btn text sm"
              onClick={() => {
                setFilter("all");
                setVtuberFilter("all");
                setSearchQuery("");
              }}
            >
              重置筛选
            </button>
          )}
        </div>
      </div>

      {showUrlForm && (
        <div
          className="md-card outlined md-card-reveal"
          style={{
            borderWidth: 2,
            borderColor: "var(--md-sys-color-primary)",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <div className="md-row-between" style={{ flexWrap: "wrap" }}>
            <div>
              <h3 className="md-card-title" style={{ margin: 0 }}>
                输入视频链接加入全自动流程
              </h3>
              <p className="md-card-subtitle">
                自动探测标题、时长与频道归属（支持未开播/直播中一键托管等待下播，及自动识别联动参与 VTB），随即按序执行下载 → AI 听译 → 分色硬压 → 审片。
              </p>
            </div>
          </div>

          <div className="md-grid-3">
            <label className="md-field md-col-span-2">
              <span className="md-field-label">
                视频链接 *（支持单条、多行批量粘贴或 YouTube 播放列表链接）
                {isBatchOrPlaylistInput && (
                  <span
                    className="md-status-pill primary"
                    style={{ height: 20, fontSize: 11, padding: "0 8px", marginLeft: 8 }}
                  >
                    批量模式 · {parsedInputUrls.length} 行
                  </span>
                )}
              </span>
              <textarea
                ref={urlInputRef}
                className="md-textarea"
                rows={isBatchOrPlaylistInput ? 4 : 2}
                style={{ minHeight: 62 }}
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key === "Enter" &&
                    (e.ctrlKey || (!e.shiftKey && !isBatchOrPlaylistInput)) &&
                    !e.nativeEvent.isComposing &&
                    !submittingUrl
                  ) {
                    e.preventDefault();
                    handleEnqueueUrl();
                  }
                }}
                placeholder={"例如：https://www.youtube.com/watch?v=...\n可每行粘贴一条视频链接，或直接粘贴播放列表链接批量导入"}
              />
            </label>

            <label className="md-field">
              <span className="md-field-label">绑定 VTB 档案（可选，默认自动匹配）</span>
              <select
                className="md-select"
                value={urlVtuberId}
                onChange={(e) => setUrlVtuberId(e.target.value)}
              >
                <option value="">自动按频道匹配 / 默认配置</option>
                {vtubers.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.name} ({v.primary_color})
                  </option>
                ))}
              </select>
            </label>
          </div>

          {vtubers.length > 1 && (
            <div className="md-field">
              <span className="md-field-label">
                联动参与 VTB（可选；留空则自动根据标题 / 简介 / 别名识别）
              </span>
              <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                {vtubers.map((v) => {
                  const selected = urlCollabIds.includes(v.id);
                  return (
                    <button
                      key={v.id}
                      type="button"
                      aria-pressed={selected}
                      className={`md-chip ${selected ? "selected" : ""}`}
                      style={{ height: 28, fontSize: 12 }}
                      onClick={() =>
                        setUrlCollabIds((prev) =>
                          prev.includes(v.id) ? prev.filter((id) => id !== v.id) : [...prev, v.id]
                        )
                      }
                    >
                      <span
                        style={{
                          width: 8,
                          height: 8,
                          borderRadius: "50%",
                          background: v.primary_color,
                          display: "inline-block",
                        }}
                      />
                      {v.name}
                    </button>
                  );
                })}
                {urlCollabIds.length > 0 && (
                  <button
                    type="button"
                    className="md-btn text sm"
                    onClick={() => setUrlCollabIds([])}
                  >
                    恢复自动识别
                  </button>
                )}
              </div>
            </div>
          )}

          <div className="md-row-between" style={{ flexWrap: "wrap", gap: 10 }}>
            {!isBatchOrPlaylistInput && (
              <input
                className="md-input"
                style={{ flex: 1, minWidth: 240 }}
                value={urlTitle}
                onChange={(e) => setUrlTitle(e.target.value)}
                placeholder="可选：自定义原标题（留空自动通过 yt-dlp 获取原视频标题）"
              />
            )}
            <div
              className="md-row"
              style={{ gap: 8, fontSize: 12.5, userSelect: "none" }}
              title="开启后若链接处于未开播/直播中/转码期，将直接加入等待队列并在下播后自动下载"
            >
              <MdSwitch
                checked={urlAllowLiveWait}
                label="未开播/直播中直接托管等待"
                onChange={() => setUrlAllowLiveWait((v) => !v)}
              />
              <span>未开播/直播中直接托管等待</span>
            </div>
            <button
              type="button"
              className="md-btn filled"
              disabled={submittingUrl || parsedInputUrls.length === 0}
              onClick={() => handleEnqueueUrl()}
            >
              <Icon
                name={submittingUrl ? "refresh" : "play"}
                size={18}
                className={submittingUrl ? "md-spin" : undefined}
              />
              {submittingUrl
                ? "解析并入队中..."
                : isBatchOrPlaylistInput
                  ? `批量加入队列 (${parsedInputUrls.length} 行)`
                  : "加入全自动烤肉队列"}
            </button>
          </div>

          {batchFailedItems.length > 0 && (
            <div
              className="md-card"
              style={{
                padding: "10px 12px",
                background: "var(--md-sys-color-error-container)",
                color: "var(--md-sys-color-on-error-container)",
                fontSize: 12,
                display: "flex",
                flexDirection: "column",
                gap: 6,
              }}
            >
              <div className="md-row-between">
                <strong>以下 {batchFailedItems.length} 条链接未能入队：</strong>
                <button
                  type="button"
                  className="md-btn text sm"
                  style={{ color: "inherit", height: 24 }}
                  onClick={() => setBatchFailedItems([])}
                >
                  关闭提示
                </button>
              </div>
              {batchFailedItems.slice(0, 8).map((item, idx) => (
                <div key={idx} style={{ wordBreak: "break-all" }}>
                  • <code>{item.url}</code>：{item.error}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {developerMode && showDevImport && (
        <DevImportCard
          vtubers={vtubers}
          onImported={async () => {
            setShowDevImport(false);
            await onRefresh();
          }}
          onToast={onToast}
        />
      )}

      <div className="md-card outlined" style={{ padding: 0, overflow: "hidden" }}>
        {filtered.length > 0 && (
          <div
            className="md-row-between"
            style={{
              padding: "12px 16px",
              borderBottom: "1px solid var(--md-sys-color-outline-variant)",
              gap: 10,
              flexWrap: "wrap",
            }}
          >
            <div className="md-row" style={{ gap: 10, flexWrap: "wrap" }}>
              <span className="md-card-subtitle tabular-nums" style={{ fontSize: 13 }}>
                {visibleSelectedIds.length > 0
                  ? `已勾选 ${visibleSelectedIds.length} / ${selectableFilteredIds.length} 条可删除任务`
                  : `共 ${filtered.length} 条任务（勾选复选框可批量删除）`}
              </span>
              {visibleSelectedIds.length > 0 && (
                <button
                  type="button"
                  className="md-btn text sm"
                  onClick={() => setSelectedIds((prev) => prev.filter((id) => !selectableFilteredSet.has(id)))}
                >
                  取消勾选
                </button>
              )}
            </div>
            <button
              type="button"
              className="md-btn danger sm"
              disabled={batchDeleting || visibleSelectedIds.length === 0}
              onClick={handleBatchDelete}
            >
              <Icon name="delete" size={16} />
              {batchDeleting ? "删除中..." : `批量删除 (${visibleSelectedIds.length})`}
            </button>
          </div>
        )}
        {filtered.length === 0 ? (
          <div style={{ padding: 40, textAlign: "center" }} className="md-card-subtitle">
            当前筛选条件下暂无任务记录。
          </div>
        ) : (
          <div style={{ overflowX: "auto" }}>
          <table className="md-table compact" style={{ tableLayout: "fixed", minWidth: 960 }}>
            <colgroup>
              <col style={{ width: 38 }} />
              <col />
              <col style={{ width: 152 }} />
              <col style={{ width: 64 }} />
              <col style={{ width: 112 }} />
              <col style={{ width: 88 }} />
              <col style={{ width: 132 }} />
              <col style={{ width: 204 }} />
            </colgroup>
            <thead>
              <tr>
                <th style={{ textAlign: "center" }}>
                  <input
                    type="checkbox"
                    className="md-checkbox"
                    aria-label="全选当前列表可删除任务"
                    title={
                      selectableFilteredIds.length > 0
                        ? "全选 / 取消全选当前列表可删除任务"
                        : "当前列表暂无可删除任务"
                    }
                    disabled={selectableFilteredIds.length === 0}
                    checked={allSelected}
                    ref={(el) => {
                      if (el) el.indeterminate = someSelected;
                    }}
                    onChange={toggleSelectAll}
                  />
                </th>
                <th
                  style={{ cursor: "pointer", userSelect: "none" }}
                  onClick={() => handleSortHeaderClick("title")}
                  title="点击按标题排序"
                >
                  视频标题 / ID{sortIndicator("title")}
                </th>
                <th>VTB</th>
                <th
                  style={{ cursor: "pointer", userSelect: "none" }}
                  onClick={() => handleSortHeaderClick("duration_sec")}
                  title="点击按时长排序"
                >
                  时长{sortIndicator("duration_sec")}
                </th>
                <th
                  style={{ cursor: "pointer", userSelect: "none" }}
                  onClick={() => handleSortHeaderClick("status_priority")}
                  title="点击按任务状态优先级排序"
                >
                  状态{sortIndicator("status_priority")}
                </th>
                <th
                  style={{ cursor: "pointer", userSelect: "none", whiteSpace: "nowrap" }}
                  onClick={() =>
                    handleSortHeaderClick(
                      sortBy === "updated_at" || sortBy === "published_at" ? sortBy : "created_at"
                    )
                  }
                  title="点击按时间排序"
                >
                  {sortBy === "published_at"
                    ? `发布时间${sortIndicator("published_at")}`
                    : sortBy === "updated_at"
                      ? `更新时间${sortIndicator("updated_at")}`
                      : `入队时间${sortIndicator("created_at")}`}
                </th>
                <th>BVID / 备注</th>
                <th style={{ textAlign: "right" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((v) => {
                const vtb = v.vtuber_id != null ? vtbMap.get(v.vtuber_id) : undefined;
                const canDelete = !ACTIVE_STATUSES.has(v.status);
                const isChecked = canDelete && visibleSelectedIds.includes(v.id);
                const hasFolder =
                  v.has_local_dir === true || (v.has_local_dir === undefined && Boolean(v.work_dir));
                const displayTitle = v.title_zh || v.title_orig || v.video_id;
                return (
                  <tr key={v.id} className={isChecked ? "selected" : undefined}>
                    <td style={{ textAlign: "center" }}>
                      <input
                        type="checkbox"
                        className="md-checkbox"
                        aria-label={`选择删除 ${displayTitle}`}
                        disabled={!canDelete}
                        title={
                          canDelete ? "勾选用于批量删除" : "运行中或排队中的任务请先取消后再删除"
                        }
                        checked={isChecked}
                        onChange={() => toggleSelect(v.id)}
                      />
                    </td>
                    <td style={{ overflow: "hidden" }}>
                      <button
                        type="button"
                        onClick={() => openVideoDetail(v.id)}
                        style={{
                          background: "transparent",
                          border: "none",
                          padding: 0,
                          margin: 0,
                          color: "inherit",
                          fontFamily: "inherit",
                          fontSize: "inherit",
                          fontWeight: 600,
                          lineHeight: 1.4,
                          textAlign: "left",
                          cursor: "pointer",
                          display: "-webkit-box",
                          WebkitLineClamp: 2,
                          WebkitBoxOrient: "vertical",
                          overflow: "hidden",
                          wordBreak: "break-word",
                          maxWidth: "100%",
                        }}
                        title={`${displayTitle}\n（点击查看各阶段执行日志与任务详情）`}
                      >
                        {displayTitle}
                      </button>
                      {v.source_url.startsWith("http") ? (
                        <a
                          href={v.source_url}
                          target="_blank"
                          rel="noreferrer"
                          className="md-card-subtitle"
                          style={{
                            textDecoration: "none",
                            display: "inline-block",
                            whiteSpace: "nowrap",
                            marginTop: 2,
                          }}
                        >
                          {v.video_id} ↗
                        </a>
                      ) : (
                        <span
                          className="md-card-subtitle"
                          style={{ display: "inline-block", whiteSpace: "nowrap", marginTop: 2 }}
                        >
                          本地测试 · {v.video_id}
                        </span>
                      )}
                    </td>
                    <td style={{ overflow: "hidden" }}>
                      {(() => {
                        const guests = (v.collab_vtuber_ids || [])
                          .filter((cid) => cid !== v.vtuber_id)
                          .map((cid) => vtbMap.get(cid))
                          .filter((x): x is Vtuber => Boolean(x));
                        const guestNames = guests.map((g) => g.name).join("、");
                        return (
                          <div style={{ display: "flex", flexDirection: "column", gap: 4, minWidth: 0 }}>
                            {vtb ? (
                              <div
                                className="md-row"
                                style={{ gap: 6, minWidth: 0 }}
                                title={vtb.name}
                              >
                                {vtb.avatar_cached ? (
                                  <VtuberAvatar vtuber={vtb} size={22} />
                                ) : (
                                  <span
                                    style={{
                                      width: 9,
                                      height: 9,
                                      borderRadius: "50%",
                                      background: vtb.primary_color,
                                      display: "inline-block",
                                      flexShrink: 0,
                                    }}
                                  />
                                )}
                                <span
                                  style={{
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                    whiteSpace: "nowrap",
                                    minWidth: 0,
                                    flex: 1,
                                    fontSize: 13,
                                  }}
                                >
                                  {vtb.name}
                                </span>
                              </div>
                            ) : (
                              <span className="md-card-subtitle">-</span>
                            )}
                            {guests.length > 0 && (
                              <span
                                className="md-status-pill primary"
                                style={{
                                  fontSize: 11,
                                  height: 22,
                                  padding: "0 7px",
                                  maxWidth: "100%",
                                  width: "fit-content",
                                  minWidth: 0,
                                }}
                                title={`联动参与：${guestNames}`}
                              >
                                <span
                                  style={{
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                    whiteSpace: "nowrap",
                                    minWidth: 0,
                                  }}
                                >
                                  +{guests.length} 联动 · {guestNames}
                                </span>
                              </span>
                            )}
                          </div>
                        );
                      })()}
                    </td>
                    <td className="tabular-nums" style={{ whiteSpace: "nowrap", fontSize: 13 }}>
                      {formatDuration(v.duration_sec)}
                    </td>
                    <td style={{ overflow: "hidden" }}>
                      <div style={{ display: "flex", flexDirection: "column", gap: 4, alignItems: "flex-start" }}>
                        <div className="md-row" style={{ gap: 4, flexWrap: "wrap" }}>
                          <VideoStatusPill status={v.status} liveStatus={v.live_status} />
                          {(v.priority || 0) > 0 &&
                            ["QUEUED_DOWNLOAD", "QUEUED_AI", "WAITING_COOLDOWN", "COLORING_ASS", "RENDERING"].includes(
                              v.status
                            ) && (
                              <span
                                className="md-status-pill primary"
                                style={{ fontSize: 10.5, height: 20, padding: "0 6px" }}
                                title="已置顶插队，将优先处理"
                              >
                                高优
                              </span>
                            )}
                        </div>
                        {v.status === "WAITING_COOLDOWN" && v.cooldown_until && (
                          <span
                            className="md-status-pill neutral tabular-nums"
                            style={{ fontSize: 11, height: 22, padding: "0 7px", maxWidth: "100%" }}
                            title={`下次自动检测/下载时间：${v.cooldown_until}`}
                          >
                            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                              下次 · {new Date(v.cooldown_until).toLocaleTimeString()}
                            </span>
                          </span>
                        )}
                        {v.status === "FAILED" && v.next_retry_at && (
                          <span
                            className="md-status-pill primary tabular-nums"
                            style={{ fontSize: 11, height: 22, padding: "0 7px", maxWidth: "100%" }}
                            title={`自动指数退避重试排程时间：${v.next_retry_at}`}
                          >
                            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                              重试 #{v.retry_count || 1} · {new Date(v.next_retry_at).toLocaleTimeString()}
                            </span>
                          </span>
                        )}
                      </div>
                    </td>
                    <td
                      className="tabular-nums"
                      style={{ whiteSpace: "nowrap", fontSize: 12 }}
                      title={`入队：${v.created_at || "-"}\n更新：${v.updated_at || "-"}\n原视频发布：${v.published_at || "-"}`}
                    >
                      <div>
                        {sortBy === "published_at"
                          ? formatShortTime(v.published_at, true)
                          : sortBy === "updated_at"
                            ? formatShortTime(v.updated_at)
                            : formatShortTime(v.created_at)}
                      </div>
                      {sortBy !== "published_at" && v.published_at && (
                        <div className="md-card-subtitle" style={{ fontSize: 11 }}>
                          发布 {formatShortTime(v.published_at, true)}
                        </div>
                      )}
                    </td>
                    <td style={{ overflow: "hidden" }}>
                      {v.bvid ? (
                        <span
                          className="md-status-pill success tabular-nums"
                          style={{ maxWidth: "100%", fontSize: 11.5, padding: "0 8px" }}
                          title={v.bvid}
                        >
                          <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                            {v.bvid}
                          </span>
                        </span>
                      ) : v.error_msg ? (
                        <button
                          type="button"
                          onClick={() => setExpandedErrId(expandedErrId === v.id ? null : v.id)}
                          style={{
                            color: "var(--md-sys-color-error)",
                            fontSize: 12,
                            display: "block",
                            textAlign: "left",
                            background: "transparent",
                            border: "none",
                            padding: 0,
                            cursor: "pointer",
                            width: "100%",
                            maxWidth: "100%",
                            overflow: expandedErrId === v.id ? "visible" : "hidden",
                            textOverflow: expandedErrId === v.id ? "clip" : "ellipsis",
                            whiteSpace: expandedErrId === v.id ? "pre-wrap" : "nowrap",
                            wordBreak: "break-word",
                          }}
                          title={`${v.error_msg}（点击展开/收起）`}
                        >
                          {v.error_msg}
                        </button>
                      ) : (
                        <span className="md-card-subtitle">-</span>
                      )}
                    </td>
                    <td style={{ textAlign: "right" }}>
                      <div className="md-row" style={{ justifyContent: "flex-end", gap: 4, flexWrap: "wrap" }}>
                        {["QUEUED_DOWNLOAD", "QUEUED_AI", "WAITING_COOLDOWN"].includes(v.status) && (
                          <button
                            type="button"
                            className={`md-btn ${(v.priority || 0) > 0 ? "tonal" : "text"} sm`}
                            disabled={busyVideoIds.has(v.id)}
                            onClick={() => runRowAction(v.id, () => handleTogglePriority(v))}
                            title={
                              (v.priority || 0) > 0
                                ? "取消该任务的置顶插队优先级"
                                : "置顶插队：优先于队列中其他等待任务执行"
                            }
                          >
                            {(v.priority || 0) > 0 ? "取消置顶" : "置顶"}
                          </button>
                        )}
                        {v.status === "PENDING_REVIEW" && v.has_video_file !== false && (
                          <button className="md-btn filled sm" onClick={() => onOpenReview(v.id)}>
                            审片
                          </button>
                        )}
                        {(ACTIVE_STATUSES.has(v.status) || (v.status === "FAILED" && Boolean(v.next_retry_at))) && (
                          <button
                            className="md-btn outlined sm"
                            disabled={busyVideoIds.has(v.id)}
                            onClick={() => handleCancel(v)}
                            title={
                              v.status === "FAILED"
                                ? "停止本次自动重试排程"
                                : "安全中止排队或运行中的任务"
                            }
                          >
                            {v.status === "FAILED" ? "停止重试" : "取消"}
                          </button>
                        )}
                        {["PENDING_REVIEW", "UPLOADED"].includes(v.status) && v.work_dir && v.has_video_file !== false && (
                          <button
                            className="md-btn outlined sm"
                            disabled={busyVideoIds.has(v.id)}
                            onClick={() => handleRepairAi(v)}
                            title="复用完整分片缓存，仅自动检测并补跑缺失分片后重新分色压制"
                          >
                            补跑缺段
                          </button>
                        )}
                        {((["PENDING_REVIEW", "UPLOADED"].includes(v.status) && v.has_video_file !== false) ||
                          (["FAILED", "SKIPPED"].includes(v.status) &&
                            v.has_video_file !== false &&
                            Boolean(v.nonoka_video_id || v.nonoka_task_id))) &&
                          v.work_dir && (
                            <button
                              className="md-btn tonal sm"
                              disabled={busyVideoIds.has(v.id)}
                              onClick={() => handleRecolor(v)}
                              title="读取 Nonoka 精修字幕并重新配色压制"
                            >
                              重配色压制
                            </button>
                          )}
                        {(v.status === "FAILED" || v.status === "SKIPPED") && (
                          <>
                            <button
                              className="md-btn outlined sm"
                              disabled={busyVideoIds.has(v.id)}
                              onClick={() => handleRetry(v, false)}
                              title="原地断点续跑：保留已下载原片与 Nonoka 云端转写/翻译缓存，避免重复扣费"
                            >
                              {v.nonoka_task_id ? "续跑重试" : "重试"}
                            </button>
                            {v.nonoka_task_id && (
                              <button
                                className="md-btn text sm"
                                disabled={busyVideoIds.has(v.id)}
                                onClick={() => handleRetry(v, true)}
                                title="忽略上次任务缓存，新建 Nonoka 任务从头重跑"
                              >
                                全新重跑
                              </button>
                            )}
                          </>
                        )}
                        <button
                          type="button"
                          className="md-icon-btn sm"
                          disabled={!hasFolder}
                          onClick={() => handleOpenFolder(v)}
                          title={hasFolder ? "打开当前任务所在文件夹" : "本地任务文件夹尚未创建或已被清理"}
                          aria-label="打开当前任务所在文件夹"
                        >
                          <Icon name="folder" size={16} />
                        </button>
                        {!ACTIVE_STATUSES.has(v.status) && v.status !== "UPLOADING" && (
                          <button
                            type="button"
                            className="md-icon-btn sm"
                            disabled={busyVideoIds.has(v.id)}
                            onClick={() => handleDelete(v)}
                            title="删除任务记录"
                            aria-label="删除任务记录"
                          >
                            <Icon name="delete" size={16} />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          </div>
        )}
      </div>

      {/* Single-Task Execution Detail & Stage Runs Side Sheet */}
      {detailVideoId != null &&
        createPortal(
          <div className="md-scrim" onClick={closeVideoDetail}>
            <div
              className="md-side-sheet"
              role="dialog"
              aria-modal="true"
              aria-label="任务执行详情与阶段日志"
              style={{ width: "min(560px, 95vw)" }}
              onClick={(e) => e.stopPropagation()}
            >
              <div className="md-side-sheet-header">
                <div>
                  <h3 style={{ margin: 0, fontSize: 18 }}>任务执行详情</h3>
                  <div className="md-card-subtitle tabular-nums">
                    任务 #{detailVideoId}
                    {detailData?.video.video_id ? ` · ${detailData.video.video_id}` : ""}
                  </div>
                </div>
                <div className="md-row" style={{ gap: 4 }}>
                  <button
                    type="button"
                    className="md-icon-btn sm"
                    disabled={detailLoading}
                    onClick={() => loadVideoDetail(detailVideoId)}
                    title="刷新任务详情"
                  >
                    <Icon name="refresh" size={18} className={detailLoading ? "md-spin" : undefined} />
                  </button>
                  <button
                    type="button"
                    className="md-icon-btn sm"
                    onClick={closeVideoDetail}
                    title="关闭 (Esc)"
                  >
                    <Icon name="close" />
                  </button>
                </div>
              </div>

              <div className="md-side-sheet-body">
                {detailLoading && !detailData ? (
                  <div className="md-card" style={{ padding: 24, textAlign: "center" }}>
                    正在加载任务详情与阶段日志...
                  </div>
                ) : detailData ? (
                  <>
                    <div
                      className="md-card outlined"
                      style={{ padding: 14, display: "flex", flexDirection: "column", gap: 8 }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 15, wordBreak: "break-word" }}>
                        {detailData.video.title_zh || detailData.video.title_orig || detailData.video.video_id}
                      </div>
                      {detailData.video.title_orig &&
                        detailData.video.title_zh &&
                        detailData.video.title_orig !== detailData.video.title_zh && (
                          <div className="md-card-subtitle" style={{ wordBreak: "break-word" }}>
                            原标题：{detailData.video.title_orig}
                          </div>
                        )}
                      <div className="md-row" style={{ gap: 8, flexWrap: "wrap" }}>
                        <VideoStatusPill
                          status={detailData.video.status}
                          liveStatus={detailData.video.live_status}
                        />
                        <span className="md-card-subtitle tabular-nums">
                          时长 {formatDuration(detailData.video.duration_sec)}
                        </span>
                        {detailData.video.bvid && (
                          <a
                            href={`https://www.bilibili.com/video/${detailData.video.bvid}`}
                            target="_blank"
                            rel="noreferrer"
                            className="md-status-pill success tabular-nums"
                            style={{ textDecoration: "none", height: 24, fontSize: 12 }}
                          >
                            {detailData.video.bvid} ↗
                          </a>
                        )}
                        {(detailData.video.retry_count || 0) > 0 && (
                          <span className="md-card-subtitle tabular-nums">
                            已重试 {detailData.video.retry_count} 次
                          </span>
                        )}
                      </div>
                      {detailData.video.source_url.startsWith("http") && (
                        <a
                          href={detailData.video.source_url}
                          target="_blank"
                          rel="noreferrer"
                          className="md-card-subtitle"
                          style={{ wordBreak: "break-all" }}
                        >
                          原链接：{detailData.video.source_url}
                        </a>
                      )}
                      {detailData.video.work_dir && (
                        <div
                          className="md-card-subtitle"
                          style={{ fontFamily: "var(--md-sys-font-mono)", fontSize: 11.5, wordBreak: "break-all" }}
                        >
                          目录：{detailData.video.work_dir}
                        </div>
                      )}
                      {detailData.video.error_msg && (
                        <div
                          style={{
                            padding: "8px 10px",
                            borderRadius: 10,
                            background: "var(--md-sys-color-error-container)",
                            color: "var(--md-sys-color-on-error-container)",
                            fontSize: 12.5,
                            whiteSpace: "pre-wrap",
                            wordBreak: "break-word",
                          }}
                        >
                          {detailData.video.error_msg}
                        </div>
                      )}
                      <div className="md-row" style={{ gap: 8, flexWrap: "wrap", marginTop: 4 }}>
                        {detailData.video.has_local_dir && (
                          <button
                            type="button"
                            className="md-btn outlined sm"
                            onClick={() => handleOpenFolder(detailData.video)}
                          >
                            <Icon name="folder" size={15} />
                            打开目录
                          </button>
                        )}
                        {detailData.video.status === "PENDING_REVIEW" &&
                          detailData.video.has_video_file !== false && (
                            <button
                              type="button"
                              className="md-btn filled sm"
                              onClick={() => {
                                const id = detailData.video.id;
                                setDetailVideoId(null);
                                onOpenReview(id);
                              }}
                            >
                              前往审片台
                            </button>
                          )}
                        {(detailData.video.status === "FAILED" || detailData.video.status === "SKIPPED") && (
                          <button
                            type="button"
                            className="md-btn tonal sm"
                            onClick={async () => {
                              await handleRetry(detailData.video, false);
                              loadVideoDetail(detailData.video.id);
                            }}
                          >
                            断点续跑重试
                          </button>
                        )}
                      </div>
                    </div>

                    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                      <div className="md-row-between">
                        <strong style={{ fontSize: 14 }}>阶段运行记录 ({detailData.runs.length})</strong>
                      </div>
                      {detailData.runs.length === 0 ? (
                        <div className="md-card" style={{ padding: 20, textAlign: "center" }}>
                          <span className="md-card-subtitle">该任务尚未进入执行阶段，暂无阶段耗时记录。</span>
                        </div>
                      ) : (
                        detailData.runs.map((run: TaskRunRecord) => {
                          const meta = RUN_STATUS_META[run.status] || { label: run.status, tone: "neutral" as const };
                          const logOpen = expandedRunLogId === run.id;
                          return (
                            <div
                              key={run.id}
                              className="md-card"
                              style={{
                                padding: 12,
                                display: "flex",
                                flexDirection: "column",
                                gap: 6,
                                border: "1px solid var(--md-sys-color-outline-variant)",
                              }}
                            >
                              <div className="md-row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                                <div className="md-row" style={{ gap: 8 }}>
                                  <strong style={{ fontSize: 13.5 }}>
                                    {STAGE_LABEL_MAP[run.stage] || run.stage}
                                  </strong>
                                  <span
                                    className={`md-status-pill ${meta.tone}`}
                                    style={{ height: 22, fontSize: 11, padding: "0 8px" }}
                                  >
                                    {meta.label}
                                  </span>
                                </div>
                                <span className="md-card-subtitle tabular-nums" style={{ fontSize: 12 }}>
                                  耗时 {formatElapsedBetween(run.started_at, run.finished_at)} ·{" "}
                                  {Math.round(run.progress_pct || 0)}%
                                </span>
                              </div>
                              <div className="md-card-subtitle tabular-nums" style={{ fontSize: 11.5 }}>
                                开始 {formatShortTime(run.started_at)}
                                {run.finished_at ? ` → 结束 ${formatShortTime(run.finished_at)}` : " · 执行中"}
                              </div>
                              {run.error_detail && (
                                <div
                                  style={{
                                    color: "var(--md-sys-color-error)",
                                    fontSize: 12,
                                    whiteSpace: "pre-wrap",
                                    wordBreak: "break-word",
                                  }}
                                >
                                  {run.error_detail}
                                </div>
                              )}
                              {run.log_tail && (
                                <div>
                                  <button
                                    type="button"
                                    className="md-btn text sm"
                                    style={{ height: 26, padding: "0 6px" }}
                                    onClick={() => setExpandedRunLogId(logOpen ? null : run.id)}
                                  >
                                    {logOpen ? "收起阶段日志" : "查看阶段日志"}
                                  </button>
                                  {logOpen && (
                                    <pre
                                      className="md-log-box"
                                      style={{
                                        margin: "6px 0 0",
                                        maxHeight: 200,
                                        whiteSpace: "pre-wrap",
                                        wordBreak: "break-word",
                                      }}
                                    >
                                      {run.log_tail}
                                    </pre>
                                  )}
                                </div>
                              )}
                            </div>
                          );
                        })
                      )}
                    </div>
                  </>
                ) : null}
              </div>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
