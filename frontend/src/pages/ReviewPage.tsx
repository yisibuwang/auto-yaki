import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type {
  BilibiliPartition,
  BilibiliSeason,
  CoverSettings,
  NonokaSyncStatus,
  PublishMode,
  PublishTemplate,
  ReviewBundle,
  SystemStatus,
  VideoRecord,
  Vtuber,
} from "../api/types";
import { BilibiliSeasonField } from "../components/BilibiliSeasonField";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";
import { MdLinearProgress } from "../components/MdLinearProgress";
import { MdSwitch } from "../components/MdSwitch";
import { ReviewVideoPicker } from "../components/ReviewVideoPicker";
import { TimelineSummaryPanel } from "../components/TimelineSummaryPanel";

interface Props {
  videos: VideoRecord[];
  vtubers: Vtuber[];
  system: SystemStatus | null;
  selectedVideoId: number | null;
  onSelectVideo: (id: number) => void;
  onGoBilibili: () => void;
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
  onRegisterUnsavedGuard?: (guard: (() => Promise<boolean>) | null) => void;
}

function parseSubtitleTimestampSec(raw: string): number | null {
  const s = (raw || "").trim().replace(",", ".");
  if (!s) return null;
  const parts = s.split(":");
  if (parts.length === 3) {
    const h = Number(parts[0]);
    const m = Number(parts[1]);
    const sec = Number(parts[2]);
    if (Number.isFinite(h) && Number.isFinite(m) && Number.isFinite(sec)) {
      return Math.max(0, h * 3600 + m * 60 + sec);
    }
  } else if (parts.length === 2) {
    const m = Number(parts[0]);
    const sec = Number(parts[1]);
    if (Number.isFinite(m) && Number.isFinite(sec)) {
      return Math.max(0, m * 60 + sec);
    }
  }
  return null;
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function extractCleanBaseTitle(
  currentTitle: string,
  video: VideoRecord,
  vtbNames: string[],
  templates: PublishTemplate[],
  useRawIfPresent: boolean
): string {
  if (useRawIfPresent && video.title_zh_raw && video.title_zh_raw.trim()) {
    return video.title_zh_raw.trim();
  }
  let s = (currentTitle || "").trim();
  const prefixes = Array.from(
    new Set(templates.map((t) => (t.title_prefix || "").trim()).filter(Boolean))
  ).sort((a, b) => b.length - a.length);
  const names = Array.from(new Set(vtbNames.map((n) => n.trim()).filter(Boolean))).sort(
    (a, b) => b.length - a.length
  );

  // Iteratively strip known template prefixes, bracket tags, and leading "{vtb_name}｜" segments
  for (let pass = 0; pass < 4; pass++) {
    const before = s;
    for (const pref of prefixes) {
      if (s.startsWith(pref)) {
        s = s.slice(pref.length).trim();
      }
    }
    s = s.replace(/^(?:【[^】]+】|\[[^\]]+\])\s*/, "").trim();
    for (const name of names) {
      const re = new RegExp(`^${escapeRegExp(name)}\\s*[｜|:：\\-—]+\\s*`);
      if (re.test(s)) {
        s = s.replace(re, "").trim();
      }
    }
    s = s.replace(/^[｜|\s]+|[｜|\s]+$/g, "").trim();
    if (s === before) break;
  }
  return s || video.title_orig || currentTitle;
}

function extractCleanSummary(
  currentDesc: string,
  video: VideoRecord,
  prevTpl: PublishTemplate | undefined,
  prevVtbName: string,
  useRawIfPresent: boolean
): string {
  if (useRawIfPresent && video.summary_zh_raw && video.summary_zh_raw.trim()) {
    return video.summary_zh_raw.trim();
  }
  const raw = (currentDesc || "").trim();
  if (!raw) return "";
  if (raw.includes("────────")) {
    return raw.split("────────")[0]?.trim() || "";
  }
  if (prevTpl?.desc_template) {
    const tplText = prevTpl.desc_template;
    if (!tplText.includes("{summary}")) {
      return "";
    }
    const [beforeRaw, afterRaw] = tplText.split("{summary}");
    const expandStatic = (seg: string) =>
      seg
        .replaceAll("{orig_title}", video.title_orig || "")
        .replaceAll("{author}", prevVtbName)
        .replaceAll("{vtuber_name}", prevVtbName)
        .replaceAll("{published_at}", video.published_at || "")
        .replaceAll("{source_url}", video.source_url || "")
        .trim();
    let extracted = raw;
    const beforeExp = expandStatic(beforeRaw || "");
    const afterExp = expandStatic(afterRaw || "");
    if (beforeExp && extracted.startsWith(beforeExp)) {
      extracted = extracted.slice(beforeExp.length).trim();
    }
    if (afterExp) {
      const idx = extracted.indexOf(afterExp);
      if (idx >= 0) {
        extracted = extracted.slice(0, idx).trim();
      } else {
        const firstAnchorLine = afterExp
          .split(/\r?\n/)
          .map((ln) => ln.trim())
          .find((ln) => ln.length >= 4);
        if (firstAnchorLine) {
          const lineIdx = extracted.indexOf(firstAnchorLine);
          if (lineIdx >= 0) extracted = extracted.slice(0, lineIdx).trim();
        }
      }
    }
    return extracted;
  }
  const metaMarker = raw.search(/(?:^|\n)(?:原标题：|原视频：|原链接：|※\s*声明：)/);
  if (metaMarker >= 0) {
    return raw.slice(0, metaMarker).trim();
  }
  return raw;
}

function renderTemplateMetadata(
  tpl: PublishTemplate,
  vtbName: string,
  baseTitle: string,
  summary: string,
  video: VideoRecord
): { title: string; desc: string } {
  const dateStr = (video.published_at || "").slice(0, 10);
  let tplTitleStr = tpl.title_template || "{prefix}{vtuber_name}｜{title_zh}";
  if (!vtbName || (vtbName && baseTitle.includes(vtbName))) {
    tplTitleStr = tplTitleStr
      .replaceAll("{vtuber_name}｜", "")
      .replaceAll("{vtuber_name}|", "")
      .replaceAll("{author}｜", "")
      .replaceAll("{author}|", "");
  }
  let nextTitle = tplTitleStr
    .replaceAll("{prefix}", tpl.title_prefix || "")
    .replaceAll("{vtuber_name}", vtbName)
    .replaceAll("{author}", vtbName)
    .replaceAll("{title_zh}", baseTitle)
    .replaceAll("{orig_title}", video.title_orig || "")
    .replaceAll("{date}", dateStr)
    .replaceAll("｜｜", "｜")
    .replace(/^[｜|\s]+|[｜|\s]+$/g, "");
  if (!nextTitle) {
    nextTitle = tpl.title_prefix ? `${tpl.title_prefix}${baseTitle}` : baseTitle;
  }

  let renderedDesc = (tpl.desc_template || "")
    .replaceAll("{summary}", summary)
    .replaceAll("{timeline}", "")
    .replaceAll("{orig_title}", video.title_orig || "")
    .replaceAll("{author}", vtbName)
    .replaceAll("{vtuber_name}", vtbName)
    .replaceAll("{published_at}", video.published_at || "")
    .replaceAll("{source_url}", video.source_url || "")
    .replace(/\n{3,}/g, "\n\n")
    .replace(/^\s*\n+/, "")
    .trim();
  const sourceTail = video.source_url ? `\n原链接：${video.source_url}` : "";
  if (video.source_url && !renderedDesc.includes(video.source_url)) {
    const budget = Math.max(0, 2000 - sourceTail.length);
    const trimmed = renderedDesc.length > budget ? renderedDesc.slice(0, budget).trimEnd() : renderedDesc;
    renderedDesc = trimmed ? `${trimmed}${sourceTail}` : `原链接：${video.source_url}`;
  } else if (renderedDesc.length > 2000) {
    if (video.source_url && !renderedDesc.slice(0, 2000).includes(video.source_url)) {
      const budget = Math.max(0, 2000 - sourceTail.length);
      renderedDesc = `${renderedDesc.slice(0, budget).trimEnd()}${sourceTail}`;
    } else {
      renderedDesc = renderedDesc.slice(0, 2000);
    }
  }
  return {
    title: nextTitle.slice(0, 80),
    desc: renderedDesc.slice(0, 2000),
  };
}

export const ReviewPage: React.FC<Props> = ({
  videos,
  vtubers,
  system,
  selectedVideoId,
  onSelectVideo,
  onGoBilibili,
  onRefresh,
  onToast,
  onRegisterUnsavedGuard,
}) => {
  const PROCESSING_STATUSES = new Set([
    "WAITING_COOLDOWN",
    "QUEUED_DOWNLOAD",
    "DOWNLOADING",
    "QUEUED_AI",
    "PROCESSING_AI",
    "COLORING_ASS",
    "RENDERING",
    "POST_PROCESSING",
  ]);
  const candidates = videos.filter(
    (v) =>
      ["PENDING_REVIEW", "UPLOADING", "UPLOADED", "POST_PROCESSING"].includes(v.status) &&
      v.has_video_file !== false
  );
  const selectedExists =
    selectedVideoId != null && candidates.some((v) => v.id === selectedVideoId);
  const defaultCandidate =
    candidates.find((v) => v.status === "PENDING_REVIEW") ?? candidates[0];
  const activeId = selectedExists ? selectedVideoId : (defaultCandidate?.id ?? null);
  const liveVideo = activeId != null ? candidates.find((v) => v.id === activeId) : undefined;

  // Lock default selected video ID immediately so background queue refreshes never jump away from unsaved edits
  useEffect(() => {
    if (selectedVideoId == null && defaultCandidate != null) {
      onSelectVideo(defaultCandidate.id);
    }
  }, [selectedVideoId, defaultCandidate?.id, onSelectVideo]);

  const dialog = useDialog();
  const [bundle, setBundle] = useState<ReviewBundle | null>(null);
  const [nonokaSync, setNonokaSync] = useState<NonokaSyncStatus | null>(null);
  const [checkingSync, setCheckingSync] = useState(false);
  const [templates, setTemplates] = useState<PublishTemplate[]>([]);
  const [partitions, setPartitions] = useState<BilibiliPartition[]>([]);
  const [seasons, setSeasons] = useState<BilibiliSeason[]>([]);
  const [seasonsConfigured, setSeasonsConfigured] = useState(false);
  const [seasonsLoading, setSeasonsLoading] = useState(false);
  const [seasonsError, setSeasonsError] = useState("");
  const [selectedVtuberId, setSelectedVtuberId] = useState<number | null>(null);
  const [collabVtuberIds, setCollabVtuberIds] = useState<number[] | null>(null);
  const [detectingCollab, setDetectingCollab] = useState(false);
  const [selectedTemplateId, setSelectedTemplateId] = useState<number | null>(null);
  const [titleZh, setTitleZh] = useState("");
  const [descZh, setDescZh] = useState("");
  const [biliTid, setBiliTid] = useState(21);
  const [biliTagsText, setBiliTagsText] = useState("VTuber, AI熟肉");
  const [biliSeasonId, setBiliSeasonId] = useState<number | null>(null);
  const [biliSectionId, setBiliSectionId] = useState<number | null>(null);
  const [attachingSeason, setAttachingSeason] = useState(false);
  const [keepForever, setKeepForever] = useState(false);
  const [publishMode, setPublishMode] = useState<PublishMode>("private");
  const [delayHoursInput, setDelayHoursInput] = useState("8");
  const [busy, setBusy] = useState(false);
  const [hasUnsavedChanges, setHasUnsavedChanges] = useState(false);
  const [dryRunCmd, setDryRunCmd] = useState<string>("");

  // Custom cover editor state
  const [coverPanelOpen, setCoverPanelOpen] = useState(false);
  const [coverBadgeText, setCoverBadgeText] = useState("");
  const [coverAccentHex, setCoverAccentHex] = useState("#FF7EB6");
  const [coverPosition, setCoverPosition] = useState<CoverSettings["position"]>("top-left");
  const [coverHasCustomBase, setCoverHasCustomBase] = useState(false);
  const [coverFrameSource, setCoverFrameSource] = useState<"source" | "output">("source");
  const [coverCacheBust, setCoverCacheBust] = useState("");
  const [videoMediaVersion, setVideoMediaVersion] = useState("");
  const [updatingCover, setUpdatingCover] = useState(false);
  const videoElRef = useRef<HTMLVideoElement | null>(null);
  const coverFileInputRef = useRef<HTMLInputElement | null>(null);
  const uploadLockRef = useRef<boolean>(false);
  const activeIdRef = useRef<number | null>(activeId);
  const templatesRef = useRef<PublishTemplate[]>(templates);
  const userTouchedFormRef = useRef<boolean>(false);
  const userEditedTitleRef = useRef<boolean>(false);
  const userEditedDescRef = useRef<boolean>(false);
  const lastLoadedUpdatedAtRef = useRef<string>("");
  const lastStatusRef = useRef<{ id: number | null; status: string }>({ id: null, status: "" });
  activeIdRef.current = activeId;
  templatesRef.current = templates;

  const resolveInitialPublishFields = useCallback(
    (data: ReviewBundle, tpls: PublishTemplate[]) => {
      const videoTpl =
        data.video.publish_template_id != null
          ? tpls.find((t) => t.id === data.video.publish_template_id)
          : undefined;
      const vtuberTpl =
        data.vtuber?.publish_template_id != null
          ? tpls.find((t) => t.id === data.vtuber?.publish_template_id)
          : undefined;
      const defaultTpl = tpls.find((t) => t.is_default);
      const boundTpl = videoTpl || vtuberTpl || defaultTpl;
      const tplId =
        data.video.publish_template_id ??
        data.vtuber?.publish_template_id ??
        defaultTpl?.id ??
        null;
      const tid =
        data.video.bili_tid ??
        videoTpl?.bili_tid ??
        data.vtuber?.bili_tid ??
        boundTpl?.bili_tid ??
        21;
      const tags =
        data.video.bili_tags ??
        videoTpl?.bili_tags ??
        (data.vtuber?.bili_tags?.length ? data.vtuber.bili_tags : boundTpl?.bili_tags) ?? [
          "VTuber",
          "AI熟肉",
        ];
      const mode: PublishMode = data.video.publish_mode ?? boundTpl?.publish_mode ?? "private";
      const delay = data.video.delay_hours ?? boundTpl?.delay_hours ?? 8;
      let seasonId: number | null = null;
      let sectionId: number | null = null;
      if (data.video.bili_season_id != null) {
        seasonId = data.video.bili_season_id > 0 ? data.video.bili_season_id : null;
        sectionId = seasonId && data.video.bili_section_id ? data.video.bili_section_id : null;
      } else if (videoTpl?.bili_season_id && videoTpl.bili_season_id > 0) {
        seasonId = videoTpl.bili_season_id;
        sectionId = videoTpl.bili_section_id ?? null;
      } else if (data.vtuber?.bili_season_id && data.vtuber.bili_season_id > 0) {
        seasonId = data.vtuber.bili_season_id;
        sectionId = data.vtuber.bili_section_id ?? null;
      } else if (boundTpl?.bili_season_id && boundTpl.bili_season_id > 0) {
        seasonId = boundTpl.bili_season_id;
        sectionId = boundTpl.bili_section_id ?? null;
      }
      return { tplId, tid, tags, mode, delay, seasonId, sectionId };
    },
    []
  );

  const loadSeasons = useCallback(async () => {
    setSeasonsLoading(true);
    try {
      const res = await api.getBilibiliSeasons();
      setSeasonsConfigured(res.configured);
      setSeasons(res.seasons || []);
      setSeasonsError(res.error || "");
    } catch (err) {
      setSeasonsError(err instanceof Error ? err.message : String(err));
    } finally {
      setSeasonsLoading(false);
    }
  }, []);

  useEffect(() => {
    Promise.all([api.listPublishTemplates(), api.getBilibiliPartitions()])
      .then(([tpls, parts]) => {
        setTemplates(tpls);
        setPartitions(parts);
      })
      .catch(() => {});
    loadSeasons();
  }, [loadSeasons]);

  // Resolve mount race condition: if templates arrive after getReviewBundle and user hasn't edited yet, sync defaults
  useEffect(() => {
    if (!bundle || templates.length === 0 || userTouchedFormRef.current) return;
    const resolved = resolveInitialPublishFields(bundle, templates);
    setSelectedTemplateId(resolved.tplId);
    setBiliTid(resolved.tid);
    setBiliTagsText(resolved.tags.join(", "));
    setBiliSeasonId(resolved.seasonId);
    setBiliSectionId(resolved.sectionId);
    setPublishMode(resolved.mode);
    setDelayHoursInput(String(resolved.delay));
  }, [bundle, templates, resolveInitialPublishFields]);

  const refreshNonokaSync = useCallback(async (videoId: number) => {
    setCheckingSync(true);
    try {
      const sync = await api.getNonokaSyncStatus(videoId);
      if (activeIdRef.current === videoId) {
        setNonokaSync(sync);
      }
      return sync;
    } catch {
      return null;
    } finally {
      if (activeIdRef.current === videoId) {
        setCheckingSync(false);
      }
    }
  }, []);

  useEffect(() => {
    if (activeId == null) {
      setBundle(null);
      setNonokaSync(null);
      lastLoadedUpdatedAtRef.current = "";
      lastStatusRef.current = { id: null, status: "" };
      return;
    }
    let cancelled = false;
    lastStatusRef.current = { id: activeId, status: liveVideo?.status || "" };
    setNonokaSync(null);
    api
      .getReviewBundle(activeId)
      .then((data) => {
        if (cancelled) return;
        setBundle(data);
        setNonokaSync(data.nonoka_sync ?? null);
        lastLoadedUpdatedAtRef.current = data.video.updated_at || "";
        lastStatusRef.current = { id: activeId, status: data.video.status || "" };
        userTouchedFormRef.current = false;
        userEditedTitleRef.current = false;
        userEditedDescRef.current = false;
        setHasUnsavedChanges(false);
        setSelectedVtuberId(data.video.vtuber_id ?? null);
        setCollabVtuberIds(data.video.collab_vtuber_ids ?? null);
        setTitleZh(data.video.title_zh || `【AI熟肉】${data.video.title_orig}`);
        setDescZh(data.video.desc_zh || "");
        const resolved = resolveInitialPublishFields(data, templatesRef.current);
        setSelectedTemplateId(resolved.tplId);
        setBiliTid(resolved.tid);
        setBiliTagsText(resolved.tags.join(", "));
        setBiliSeasonId(resolved.seasonId);
        setBiliSectionId(resolved.sectionId);
        setPublishMode(resolved.mode);
        setDelayHoursInput(String(resolved.delay));
        setKeepForever(data.video.keep_forever);
        setCoverBadgeText(data.cover_settings?.badge_text ?? data.vtuber?.badge_text ?? "");
        setCoverAccentHex(data.cover_settings?.accent_hex ?? data.vtuber?.primary_color ?? "#FF7EB6");
        setCoverPosition(data.cover_settings?.position ?? "top-left");
        setCoverHasCustomBase(Boolean(data.cover_settings?.has_custom_base));
        setCoverCacheBust(data.video.updated_at || "");
        setVideoMediaVersion(String(data.output_mtime || data.video.id));
        setDryRunCmd("");
      })
      .catch((err) => {
        if (!cancelled) {
          onToast(`加载审片详情失败：${err instanceof Error ? err.message : String(err)}`);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [activeId]);

  // Reload media/samples/sync automatically when a re-render/repair finishes for the active video
  useEffect(() => {
    if (activeId == null || !liveVideo) return;
    const prev = lastStatusRef.current;
    const nextStatus = liveVideo.status;
    lastStatusRef.current = { id: activeId, status: nextStatus };
    const finishedReprocess =
      prev.id === activeId &&
      Boolean(prev.status) &&
      PROCESSING_STATUSES.has(prev.status) &&
      ["PENDING_REVIEW", "UPLOADED"].includes(nextStatus);
    if (!finishedReprocess) return;
    let cancelled = false;
    api
      .getReviewBundle(activeId)
      .then((data) => {
        if (cancelled || activeIdRef.current !== activeId) return;
        setBundle(data);
        setNonokaSync(data.nonoka_sync ?? null);
        lastLoadedUpdatedAtRef.current = data.video.updated_at || "";
        setCoverCacheBust(data.video.updated_at || String(Date.now()));
        setVideoMediaVersion(String(data.output_mtime || Date.now()));
        if (!userTouchedFormRef.current) {
          setTitleZh(data.video.title_zh || `【AI熟肉】${data.video.title_orig}`);
          setDescZh(data.video.desc_zh || "");
          setCoverBadgeText(data.cover_settings?.badge_text ?? data.vtuber?.badge_text ?? "");
          setCoverAccentHex(data.cover_settings?.accent_hex ?? data.vtuber?.primary_color ?? "#FF7EB6");
          setCoverPosition(data.cover_settings?.position ?? "top-left");
          setCoverHasCustomBase(Boolean(data.cover_settings?.has_custom_base));
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [activeId, liveVideo?.status, liveVideo?.updated_at]);

  // Warn before closing/reloading page when review form has unsaved edits
  useEffect(() => {
    if (!hasUnsavedChanges) return;
    const onBeforeUnload = (ev: BeforeUnloadEvent) => {
      ev.preventDefault();
      ev.returnValue = "";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [hasUnsavedChanges]);

  // Re-check Nonoka edits whenever user returns focus to Auto-Yaki
  useEffect(() => {
    if (activeId == null) return;
    const onFocus = () => {
      refreshNonokaSync(activeId);
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [activeId, refreshNonokaSync]);

  const buildReviewPatch = (overrideDelay?: number) => {
    const rawDelay = delayHoursInput.trim();
    const parsedDelay =
      overrideDelay !== undefined ? overrideDelay : rawDelay === "" ? NaN : Number(rawDelay);
    const safeDelay = Number.isFinite(parsedDelay)
      ? Math.max(4, Math.min(48, Math.round(parsedDelay)))
      : 8;
    const tags = biliTagsText
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean);
    return {
      vtuber_id: selectedVtuberId,
      collab_vtuber_ids: collabVtuberIds,
      publish_template_id: selectedTemplateId,
      title_zh: titleZh,
      desc_zh: descZh,
      bili_tid: biliTid,
      bili_tags: tags,
      bili_season_id: biliSeasonId && biliSeasonId > 0 ? biliSeasonId : 0,
      bili_section_id: biliSeasonId && biliSeasonId > 0 ? biliSectionId : null,
      publish_mode: publishMode,
      delay_hours: safeDelay,
      keep_forever: keepForever,
    };
  };

  const applyTemplate = (tplId: number) => {
    const tpl = templates.find((t) => t.id === tplId);
    if (!tpl || !bundle) return;
    userTouchedFormRef.current = true;

    const currentVtb =
      (selectedVtuberId != null ? vtubers.find((v) => v.id === selectedVtuberId) : undefined) ??
      (selectedVtuberId === bundle.video.vtuber_id ? bundle.vtuber : null) ??
      null;
    const prevTpl =
      templates.find((t) => t.id === selectedTemplateId) ??
      templates.find((t) => t.id === (bundle.video.publish_template_id ?? bundle.vtuber?.publish_template_id));

    // If this publish template is uniquely bound to a specific VTuber profile, sync VTB attribution automatically
    const ownerVtubers = vtubers.filter((v) => v.publish_template_id === tpl.id);
    const syncedOwnerVtb =
      ownerVtubers.length === 1 && ownerVtubers[0].id !== selectedVtuberId ? ownerVtubers[0] : null;
    const targetVtb = syncedOwnerVtb ?? currentVtb;
    const targetVtbName = targetVtb?.name || "";

    const allVtbNames = [
      ...(bundle.vtuber?.name ? [bundle.vtuber.name] : []),
      ...(currentVtb?.name ? [currentVtb.name] : []),
      ...vtubers.map((v) => v.name),
    ];
    const baseTitle = extractCleanBaseTitle(
      titleZh,
      bundle.video,
      allVtbNames,
      templates,
      !userEditedTitleRef.current
    );
    const existingSummary = extractCleanSummary(
      descZh,
      bundle.video,
      prevTpl,
      currentVtb?.name || bundle.vtuber?.name || "",
      !userEditedDescRef.current
    );
    const rendered = renderTemplateMetadata(tpl, targetVtbName, baseTitle, existingSummary, bundle.video);

    setSelectedTemplateId(tpl.id);
    if (syncedOwnerVtb) {
      setSelectedVtuberId(syncedOwnerVtb.id);
    }
    setTitleZh(rendered.title);
    setDescZh(rendered.desc);
    setBiliTid(tpl.bili_tid);
    setBiliTagsText(tpl.bili_tags.join(", "));
    const nextSeasonId = tpl.bili_season_id ?? syncedOwnerVtb?.bili_season_id ?? null;
    const nextSectionId =
      nextSeasonId && nextSeasonId > 0
        ? (tpl.bili_season_id ? tpl.bili_section_id : syncedOwnerVtb?.bili_section_id) ?? null
        : null;
    setBiliSeasonId(nextSeasonId && nextSeasonId > 0 ? nextSeasonId : null);
    setBiliSectionId(nextSectionId);
    setPublishMode(tpl.publish_mode);
    setDelayHoursInput(String(tpl.delay_hours));
    setHasUnsavedChanges(true);
    onToast(
      syncedOwnerVtb
        ? `已套用发布模板「${tpl.name}」（同步切换关联 VTB：${syncedOwnerVtb.name}）`
        : `已套用发布模板：${tpl.name}`
    );
  };

  const handleChangeVtuber = (rawVal: string) => {
    if (!bundle) return;
    userTouchedFormRef.current = true;
    const nextVtbId = rawVal ? Number(rawVal) : null;
    const prevVtb =
      (selectedVtuberId != null ? vtubers.find((v) => v.id === selectedVtuberId) : undefined) ??
      (selectedVtuberId === bundle.video.vtuber_id ? bundle.vtuber : null) ??
      null;
    const nextVtb = nextVtbId != null ? (vtubers.find((v) => v.id === nextVtbId) ?? null) : null;
    const prevTpl =
      templates.find((t) => t.id === selectedTemplateId) ??
      templates.find((t) => t.id === (bundle.video.publish_template_id ?? bundle.vtuber?.publish_template_id));
    const defaultTpl = templates.find((t) => t.is_default);
    const nextTpl = nextVtb
      ? (nextVtb.publish_template_id != null
          ? templates.find((t) => t.id === nextVtb.publish_template_id)
          : defaultTpl) ??
        prevTpl ??
        defaultTpl
      : prevTpl && prevVtb && prevVtb.publish_template_id === prevTpl.id && defaultTpl
        ? defaultTpl
        : prevTpl ?? defaultTpl;

    setSelectedVtuberId(nextVtbId);
    if (nextTpl) {
      const allVtbNames = [
        ...(bundle.vtuber?.name ? [bundle.vtuber.name] : []),
        ...(prevVtb?.name ? [prevVtb.name] : []),
        ...vtubers.map((v) => v.name),
      ];
      const baseTitle = extractCleanBaseTitle(
        titleZh,
        bundle.video,
        allVtbNames,
        templates,
        !userEditedTitleRef.current
      );
      const existingSummary = extractCleanSummary(
        descZh,
        bundle.video,
        prevTpl,
        prevVtb?.name || bundle.vtuber?.name || "",
        !userEditedDescRef.current
      );
      const rendered = renderTemplateMetadata(
        nextTpl,
        nextVtb?.name || "",
        baseTitle,
        existingSummary,
        bundle.video
      );
      setSelectedTemplateId(nextTpl.id);
      setTitleZh(rendered.title);
      setDescZh(rendered.desc);
      setBiliTid(nextVtb?.bili_tid ?? nextTpl.bili_tid);
      setBiliTagsText(
        (nextVtb?.bili_tags?.length ? nextVtb.bili_tags : nextTpl.bili_tags).join(", ")
      );
      const vtbSeason = nextVtb?.bili_season_id ?? nextTpl.bili_season_id ?? null;
      const vtbSection =
        vtbSeason && vtbSeason > 0
          ? (nextVtb?.bili_season_id ? nextVtb.bili_section_id : nextTpl.bili_section_id) ?? null
          : null;
      setBiliSeasonId(vtbSeason && vtbSeason > 0 ? vtbSeason : null);
      setBiliSectionId(vtbSection);
      setPublishMode(nextTpl.publish_mode);
      setDelayHoursInput(String(nextTpl.delay_hours));
    } else if (nextVtb) {
      setBiliTid(nextVtb.bili_tid);
      if (nextVtb.bili_tags?.length) {
        setBiliTagsText(nextVtb.bili_tags.join(", "));
      }
      setBiliSeasonId(nextVtb.bili_season_id && nextVtb.bili_season_id > 0 ? nextVtb.bili_season_id : null);
      setBiliSectionId(nextVtb.bili_season_id ? (nextVtb.bili_section_id ?? null) : null);
    }
    setHasUnsavedChanges(true);
    onToast(
      nextVtb
        ? `已切换关联 VTB：${nextVtb.name}${nextTpl ? `（已套用模板：${nextTpl.name}）` : ""}`
        : "已取消绑定 VTB 档案（保存或投稿时生效）"
    );
  };

  const handleSaveMeta = async (): Promise<boolean> => {
    if (!bundle) return true;
    setBusy(true);
    try {
      const patch = buildReviewPatch();
      await api.patchVideo(bundle.video.id, patch);
      const refreshed = await api.getReviewBundle(bundle.video.id).catch(() => null);
      if (refreshed && activeIdRef.current === bundle.video.id) {
        setBundle(refreshed);
        lastLoadedUpdatedAtRef.current = refreshed.video.updated_at || "";
        if (refreshed.cover_settings) {
          setCoverBadgeText(refreshed.cover_settings.badge_text);
          setCoverAccentHex(refreshed.cover_settings.accent_hex);
          setCoverPosition(refreshed.cover_settings.position);
          setCoverHasCustomBase(refreshed.cover_settings.has_custom_base);
          setCoverCacheBust(refreshed.video.updated_at || String(Date.now()));
        }
      }
      userTouchedFormRef.current = false;
      setHasUnsavedChanges(false);
      onToast("已保存标题、简介、发布模板与 VTB 绑定设置");
      await onRefresh();
      return true;
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
      return false;
    } finally {
      setBusy(false);
    }
  };

  const handleSaveMetaRef = useRef(handleSaveMeta);
  handleSaveMetaRef.current = handleSaveMeta;

  const confirmLeaveUnsaved = useCallback(async (): Promise<boolean> => {
    if (!hasUnsavedChanges || !bundle) return true;
    const choice = await dialog.choose({
      title: "当前稿件有未保存的修改",
      message: "你在审片台修改了标题、简介、合集或发布设置，尚未保存。",
      tone: "warning",
      icon: "warning",
      actions: [
        { id: "cancel", label: "留在此页", variant: "text" },
        { id: "discard", label: "放弃修改", variant: "outlined" },
        { id: "save", label: "保存并继续", variant: "filled" },
      ],
    });
    if (!choice || choice === "cancel") return false;
    if (choice === "discard") {
      userTouchedFormRef.current = false;
      setHasUnsavedChanges(false);
      return true;
    }
    return await handleSaveMetaRef.current();
  }, [hasUnsavedChanges, bundle, dialog]);

  const confirmLeaveRef = useRef(confirmLeaveUnsaved);
  confirmLeaveRef.current = confirmLeaveUnsaved;

  useEffect(() => {
    if (!onRegisterUnsavedGuard) return;
    onRegisterUnsavedGuard(() => confirmLeaveRef.current());
    return () => onRegisterUnsavedGuard(null);
  }, [onRegisterUnsavedGuard]);

  const handleRequestSelectVideo = async (nextId: number) => {
    if (nextId === activeId) return;
    const ok = await confirmLeaveUnsaved();
    if (ok) {
      onSelectVideo(nextId);
    }
  };

  const handleSeekToSec = (sec: number) => {
    const el = videoElRef.current;
    if (!Number.isFinite(sec) || sec < 0 || !el) return;
    el.currentTime = sec;
    el.scrollIntoView({ behavior: "smooth", block: "nearest" });
    el.play().catch(() => {});
  };

  const getCurrentPlayerSec = (): number | null => {
    const el = videoElRef.current;
    if (!el || !Number.isFinite(el.currentTime)) return null;
    return el.currentTime;
  };

  const handleInsertTimelineOutlineToDesc = (outline: string) => {
    const clean = (outline || "").trim();
    if (!clean) return;
    setDescZh((prev) => {
      const cur = (prev || "").trim();
      const marker = "──────── 原视频信息 ────────";
      let next = cur;
      if (cur.includes(marker)) {
        const idx = cur.indexOf(marker);
        const before = cur.slice(0, idx).trimEnd();
        const after = cur.slice(idx);
        next = before ? `${before}\n\n${clean}\n\n${after}` : `${clean}\n\n${after}`;
      } else {
        next = cur ? `${cur}\n\n${clean}` : clean;
      }
      if (next.length > 2000 && bundle?.video.source_url) {
        const tail = `\n原链接：${bundle.video.source_url}`;
        if (!next.slice(0, 2000).includes(bundle.video.source_url)) {
          return `${next.slice(0, Math.max(0, 2000 - tail.length)).trimEnd()}${tail}`;
        }
      }
      return next.slice(0, 2000);
    });
    userTouchedFormRef.current = true;
    userEditedDescRef.current = true;
    setHasUnsavedChanges(true);
    onToast("已将精简时间轴大纲插入视频简介（记得点击「保存修改」或直接投稿）");
  };

  const handleSeekToSubtitle = (rawTime: string) => {
    const sec = parseSubtitleTimestampSec(rawTime);
    if (sec == null) return;
    handleSeekToSec(sec);
  };

  const applyCoverResult = (targetId: number, res: { cover_settings: CoverSettings; updated_at: string }) => {
    if (activeIdRef.current !== targetId) return;
    setCoverBadgeText(res.cover_settings.badge_text);
    setCoverAccentHex(res.cover_settings.accent_hex);
    setCoverPosition(res.cover_settings.position);
    setCoverHasCustomBase(res.cover_settings.has_custom_base);
    const stamp = res.updated_at || String(Date.now());
    setCoverCacheBust(stamp);
    setBundle((prev) =>
      prev && prev.video.id === targetId
        ? {
            ...prev,
            files: { ...prev.files, "cover_marked.jpg": true },
            cover_settings: res.cover_settings,
          }
        : prev
    );
  };

  const normalizeCoverAccent = (): string | null => {
    const trimmed = coverAccentHex.trim();
    if (!trimmed) return "";
    const withHash = trimmed.startsWith("#") ? trimmed : `#${trimmed}`;
    if (!/^#[0-9A-Fa-f]{6}$/.test(withHash)) {
      onToast("封面角标配色格式无效，请填写 6 位十六进制色值（例如 #FF7EB6）");
      return null;
    }
    return withHash.toUpperCase();
  };

  const handleCaptureCoverFrame = async () => {
    if (!bundle) return;
    const safeAccent = normalizeCoverAccent();
    if (safeAccent === null) return;
    const targetId = bundle.video.id;
    const currentSec = videoElRef.current?.currentTime ?? 0;
    setUpdatingCover(true);
    try {
      const res = await api.updateVideoCover(targetId, {
        mode: "frame",
        timestamp_sec: currentSec,
        frame_source: coverFrameSource,
        badge_text: coverBadgeText,
        accent_hex: safeAccent,
        position: coverPosition,
      });
      applyCoverResult(targetId, res);
      onToast(
        `已截取 ${currentSec.toFixed(1)}s 画面作为新封面（${coverFrameSource === "output" ? "成品带字幕帧" : "原片干净帧"}）`
      );
    } catch (err) {
      onToast(`截取封面失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUpdatingCover(false);
    }
  };

  const handleUploadCoverImage = async (file: File) => {
    if (!bundle) return;
    const safeAccent = normalizeCoverAccent();
    if (safeAccent === null) return;
    const targetId = bundle.video.id;
    setUpdatingCover(true);
    try {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = () => reject(reader.error || new Error("读取封面图片失败"));
        reader.readAsDataURL(file);
      });
      const res = await api.updateVideoCover(targetId, {
        mode: "upload",
        image_base64: dataUrl,
        badge_text: coverBadgeText,
        accent_hex: safeAccent,
        position: coverPosition,
      });
      applyCoverResult(targetId, res);
      onToast(`已应用本地封面图片：${file.name}`);
    } catch (err) {
      onToast(`上传封面失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUpdatingCover(false);
    }
  };

  const handleApplyCoverBadge = async () => {
    if (!bundle) return;
    const safeAccent = normalizeCoverAccent();
    if (safeAccent === null) return;
    const targetId = bundle.video.id;
    setUpdatingCover(true);
    try {
      const res = await api.updateVideoCover(targetId, {
        mode: "badge",
        badge_text: coverBadgeText,
        accent_hex: safeAccent,
        position: coverPosition,
      });
      applyCoverResult(targetId, res);
      onToast("已更新封面角标样式");
    } catch (err) {
      onToast(`更新封面角标失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUpdatingCover(false);
    }
  };

  const handleResetCover = async () => {
    if (!bundle) return;
    const targetId = bundle.video.id;
    setUpdatingCover(true);
    try {
      const res = await api.updateVideoCover(targetId, { mode: "reset" });
      applyCoverResult(targetId, res);
      onToast("已恢复原始视频封面与默认角标");
    } catch (err) {
      onToast(`恢复封面失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setUpdatingCover(false);
    }
  };

  const handleDetectCollab = async () => {
    if (!bundle) return;
    const targetId = bundle.video.id;
    setDetectingCollab(true);
    try {
      const res = await api.detectVideoCollab(targetId, true);
      if (activeIdRef.current === targetId) {
        setCollabVtuberIds(res.collab_vtuber_ids);
      }
      const names = res.matched_vtubers.map((m) => m.name);
      onToast(
        names.length >= 2
          ? `已自动识别联动参与 VTB：${names.join("、")}`
          : names.length === 1
            ? `仅检测到单人 VTB：${names[0]}（如有多人联动请手动点选）`
            : "未从标题/简介匹配到档案中的 VTB，可手动点选或补充 VTB 别名"
      );
      await onRefresh();
    } catch (err) {
      onToast(`自动识别联动失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setDetectingCollab(false);
    }
  };

  const toggleCollabVtuber = (vtuberId: number) => {
    userTouchedFormRef.current = true;
    setHasUnsavedChanges(true);
    setCollabVtuberIds((prev) => {
      const base = prev !== null ? prev : selectedVtuberId != null ? [selectedVtuberId] : [];
      if (base.includes(vtuberId)) {
        return base.filter((id) => id !== vtuberId);
      }
      return [...base, vtuberId];
    });
  };

  const handleOpenFolder = async () => {
    if (!bundle) return;
    try {
      await api.openVideoFolder(bundle.video.id);
    } catch (err) {
      onToast(`打开目录失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleOpenInNonoka = async () => {
    if (!bundle) return;
    setBusy(true);
    try {
      const latestStatus = await api.getSystemStatus().catch(() => system);
      let restartIfRunning = false;
      if (latestStatus?.nonoka_desktop_running) {
        const choice = await dialog.choose({
          title: "检测到 Nonoka Sub X 正在运行",
          message: "Nonoka 启动后只在内存中读取一次首页列表；如果直接唤起窗口，可能暂时看不到新添加的视频。",
          details: ["推荐「重启并刷新打开」：安全重启后首页会自动出现该视频并保留你的其他记录。"],
          tone: "warning",
          icon: "refresh",
          actions: [
            { id: "cancel", label: "取消", variant: "text" },
            { id: "folder", label: "打开原片文件夹", variant: "outlined" },
            { id: "focus", label: "仅唤起窗口", variant: "tonal" },
            { id: "restart", label: "重启并刷新打开", variant: "filled" },
          ],
        });
        if (!choice || choice === "cancel") return;
        if (choice === "folder") {
          await api.openVideoFolder(bundle.video.id);
          return;
        }
        restartIfRunning = choice === "restart";
      }
      const res = await api.openVideoInNonoka(bundle.video.id, restartIfRunning);
      onToast(res.message);
      await onRefresh();
    } catch (err) {
      onToast(`跳转 Nonoka 失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleRecolor = async (mode: "auto" | "sync_nonoka" | "force_recolor" = "auto") => {
    if (!bundle) return;
    setBusy(true);
    try {
      // Persist any template/VTB/metadata changes before re-rendering so Stage 5 & auto-upload honor them
      await api.patchVideo(bundle.video.id, buildReviewPatch());
      userTouchedFormRef.current = false;
      setHasUnsavedChanges(false);
      await api.recolorVideo(bundle.video.id, mode);
      onToast(
        mode === "sync_nonoka"
          ? "已送回同步 Nonoka 字幕/剪辑并重新压制（保留你的精修内容）"
          : mode === "force_recolor"
            ? "已送回重新执行声纹分轨上色并压制"
            : "已送回重配色压制（自动检测并保留 Nonoka 精修字幕与剪辑）"
      );
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleUpload = async (dryRun: boolean, forceReupload = false, overrideMode?: PublishMode) => {
    if (!bundle || uploadLockRef.current) return;
    const targetId = bundle.video.id;
    const effectiveMode = overrideMode ?? publishMode;
    let safeDelay = 8;
    if (effectiveMode === "scheduled") {
      const rawDelay = delayHoursInput.trim();
      const parsed = rawDelay === "" ? NaN : Number(rawDelay);
      if (!Number.isInteger(parsed) || parsed < 4 || parsed > 48) {
        onToast("定时延迟发布小时数请填写 4～48 之间的整数（如需立刻公开请选择「立刻公开发布」）");
        return;
      }
      safeDelay = parsed;
    } else {
      const parsed = Number(delayHoursInput.trim());
      safeDelay = Number.isFinite(parsed) ? Math.max(4, Math.min(48, Math.round(parsed))) : 8;
    }

    uploadLockRef.current = true;
    setBusy(true);
    try {
      if (!dryRun && usingNonoka) {
        const latestSync = await refreshNonokaSync(targetId);
        if (latestSync?.has_changes) {
          const choice = await dialog.choose({
            title: "检测到 Nonoka 有未同步改动",
            message: `${latestSync.message || "字幕或视频剪辑已发生变化"}。\n是否先同步这些改动并重新压制成品后再投稿？`,
            tone: "warning",
            icon: "warning",
            actions: [
              { id: "cancel", label: "取消", variant: "text" },
              { id: "upload_anyway", label: "忽略改动直接上传", variant: "outlined" },
              { id: "sync_rerender", label: "同步改动并重压", variant: "filled" },
            ],
          });
          if (!choice || choice === "cancel") return;
          if (choice === "sync_rerender") {
            uploadLockRef.current = false;
            await handleRecolor("sync_nonoka");
            return;
          }
        }
      }
      if (!dryRun && forceReupload) {
        const ok = await dialog.confirm({
          title: "确认重复投稿",
          message: "该视频已投稿成功，确定要再次重复投稿至 B 站吗？",
          confirmLabel: "再次投稿",
          tone: "warning",
          icon: "warning",
        });
        if (!ok) return;
      }

      const reviewPatch = {
        ...buildReviewPatch(safeDelay),
        publish_mode: effectiveMode,
        delay_hours: safeDelay,
      };
      if (!dryRun) {
        await api.patchVideo(targetId, reviewPatch);
        userTouchedFormRef.current = false;
        setHasUnsavedChanges(false);
      }
      const res = await api.uploadVideo(targetId, {
        publish_mode: effectiveMode,
        delay_hours: safeDelay,
        tid: biliTid,
        tags: reviewPatch.bili_tags,
        season_id: reviewPatch.bili_season_id,
        section_id: reviewPatch.bili_section_id,
        publish_template_id: selectedTemplateId,
        title_zh: titleZh,
        desc_zh: descZh,
        dry_run: dryRun,
        force_reupload: forceReupload,
      });
      if (dryRun) {
        if (activeIdRef.current === targetId) {
          setDryRunCmd(res.command.join(" "));
        }
        onToast("已生成 biliup 投稿命令预览（Dry Run）");
      } else if (res.async_started) {
        onToast("已开始后台上传至 B 站，可在当前页或仪表盘实时查看上传进度");
        await onRefresh();
      } else {
        onToast(`投稿成功${res.bvid ? `：${res.bvid}` : ""}`);
        await onRefresh();
      }
    } catch (err) {
      onToast(`投稿失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      uploadLockRef.current = false;
      setBusy(false);
    }
  };

  const handleAttachSeason = async () => {
    if (!bundle || !biliSeasonId || biliSeasonId <= 0) return;
    setAttachingSeason(true);
    try {
      const res = await api.attachVideoToSeason(bundle.video.id, {
        season_id: biliSeasonId,
        section_id: biliSectionId,
        title: titleZh,
      });
      onToast(res.message || "已成功加入 B 站合集");
      await onRefresh();
    } catch (err) {
      onToast(`加入合集失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setAttachingSeason(false);
    }
  };

  const handleCancelUpload = async () => {
    if (!bundle) return;
    const ok = await dialog.confirm({
      title: "中止 B 站上传",
      message: "确定中止当前正在进行的 B 站上传吗？",
      confirmLabel: "中止上传",
      cancelLabel: "继续上传",
      tone: "warning",
      icon: "warning",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.cancelVideo(bundle.video.id);
      onToast("已发送取消上传指令");
      await onRefresh();
    } catch (err) {
      onToast(`取消上传失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleRepairMissingAi = async () => {
    if (!bundle) return;
    const ok = await dialog.confirm({
      title: "质检并补跑缺失字幕",
      message: "确定对该视频执行分片质检并补跑缺失字幕吗？",
      details: [
        "已完整转写的分片将直接跳过（不重复消耗额度）",
        "仅对检测到字幕大段缺失的分片自动跳过卡死毒点并切短补跑，随后自动重配色压制",
      ],
      confirmLabel: "开始补跑",
      icon: "refresh",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.retryVideo(bundle.video.id, "QUEUED_AI", false);
      onToast("已送回 AI 分片质检补跑（自动复用健康分片缓存）");
      await onRefresh();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const usingNonoka = (system?.engine_backend || "nonoka") === "nonoka";
  const effectiveStatus = liveVideo?.status ?? bundle?.video.status;
  const effectiveBvid = liveVideo?.bvid || bundle?.video.bvid || "";
  const effectiveError = liveVideo?.error_msg ?? bundle?.video.error_msg ?? "";
  const isUploading = effectiveStatus === "UPLOADING";
  const isUploaded = effectiveStatus === "UPLOADED";
  const isProcessing = PROCESSING_STATUSES.has(effectiveStatus || "");
  const selectOptions = candidates;
  const activeUpload =
    bundle && system?.worker.active_upload?.video_id === bundle.video.id ? system.worker.active_upload : null;
  const uploadPct = activeUpload?.progress_pct ?? 1.0;
  const uploadLine = activeUpload?.line || "正在后台上传至 B 站...";

  return (
    <div className="md-page-inner">
      <div className="md-row-between" style={{ flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 22 }}>审片与投稿缓冲工作台</h2>
          <p className="md-card-subtitle">
            核对封面与成品硬字幕，支持一键跳转 Nonoka Sub X 精修、套用 B 站发布模板、选择投稿合集及缓冲投稿。
          </p>
        </div>
      </div>

      {selectOptions.length > 0 && (
        <ReviewVideoPicker
          videos={selectOptions}
          vtubers={vtubers}
          activeId={activeId}
          onSelectVideo={handleRequestSelectVideo}
        />
      )}

      {!bundle ? (
        <div className="md-card outlined" style={{ textAlign: "center", padding: 48 }}>
          <h3 className="md-card-title">当前没有待审片视频</h3>
          <p className="md-card-subtitle">
            当任务队列完成 AI 听译、分色硬压与文案生成后，视频会自动进入此工作台等待确认；已归档清理或删除本地视频文件的记录不会在此显示。
          </p>
        </div>
      ) : (
        <div className="md-grid-2">
          {/* Left: Visual Media & Sample Subtitles */}
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div className="md-card outlined">
              <div className="md-row-between" style={{ marginBottom: 10, gap: 8, flexWrap: "wrap" }}>
                <h3 className="md-card-title" style={{ margin: 0 }}>
                  封面与成品预览
                </h3>
                <div className="md-row" style={{ gap: 6, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="md-btn text sm"
                    disabled={busy}
                    onClick={handleOpenFolder}
                  >
                    <Icon name="folder" size={15} />
                    打开目录
                  </button>
                  {usingNonoka && (
                    <button
                      type="button"
                      className="md-btn tonal sm"
                      disabled={busy}
                      onClick={handleOpenInNonoka}
                    >
                      <Icon name="open" size={15} />
                      在 Nonoka Sub X 中打开编辑
                    </button>
                  )}
                </div>
              </div>

              {usingNonoka && nonokaSync?.has_changes && (
                <div
                  className="md-banner warning"
                  style={{
                    marginBottom: 12,
                    padding: "10px 12px",
                    borderRadius: 12,
                    flexDirection: "column",
                    alignItems: "stretch",
                    gap: 8,
                  }}
                >
                  <div className="md-row" style={{ gap: 8, alignItems: "flex-start" }}>
                    <Icon name="warning" size={18} />
                    <div style={{ fontSize: 12.5, lineHeight: 1.5 }}>
                      <strong>检测到 Nonoka 有未同步改动：</strong>
                      {nonokaSync.message || "字幕或视频长度已变化"}
                    </div>
                  </div>
                  <div className="md-row" style={{ justifyContent: "flex-end", gap: 6, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="md-btn text sm"
                      disabled={busy || checkingSync}
                      onClick={() => refreshNonokaSync(bundle.video.id)}
                    >
                      <Icon name="refresh" size={14} className={checkingSync ? "md-spin" : undefined} />
                      刷新检测
                    </button>
                    <button
                      type="button"
                      className="md-btn filled sm"
                      disabled={busy || isUploading}
                      onClick={() => handleRecolor("sync_nonoka")}
                    >
                      同步 Nonoka 改动并重压
                    </button>
                  </div>
                </div>
              )}
              {bundle.files["cover_marked.jpg"] || bundle.files["source.jpg"] ? (
                <img
                  src={`/api/videos/${bundle.video.id}/media/${
                    bundle.files["cover_marked.jpg"] ? "cover_marked.jpg" : "source.jpg"
                  }?t=${encodeURIComponent(coverCacheBust || bundle.video.updated_at || "")}`}
                  alt="cover preview"
                  style={{ width: "100%", borderRadius: 12, display: "block", marginBottom: 10 }}
                />
              ) : (
                <p className="md-card-subtitle">未生成封面图</p>
              )}

              {/* Custom Cover Toolbar & Collapsible Badge Styling */}
              <div
                style={{
                  padding: "10px 12px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                  marginBottom: 12,
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                }}
              >
                <div className="md-row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                  <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                    {bundle.files["output.mp4"] && (
                      <button
                        type="button"
                        className="md-btn tonal sm"
                        disabled={updatingCover}
                        onClick={handleCaptureCoverFrame}
                        title="截取下方视频播放器当前暂停时间点的画面作为封面"
                      >
                        <Icon name="tv" size={14} />
                        {updatingCover ? "生成中..." : "截取当前帧作封面"}
                      </button>
                    )}
                    <button
                      type="button"
                      className="md-btn outlined sm"
                      disabled={updatingCover}
                      onClick={() => coverFileInputRef.current?.click()}
                    >
                      <Icon name="upload" size={14} />
                      上传本地封面
                    </button>
                    <input
                      ref={coverFileInputRef}
                      type="file"
                      accept="image/*"
                      disabled={updatingCover}
                      style={{ display: "none" }}
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        if (file) handleUploadCoverImage(file);
                        e.target.value = "";
                      }}
                    />
                    <button
                      type="button"
                      className={`md-btn ${coverPanelOpen ? "tonal" : "text"} sm`}
                      onClick={() => setCoverPanelOpen((v) => !v)}
                    >
                      <Icon name="palette" size={14} />
                      {coverPanelOpen ? "收起封面精调" : "角标与截帧设置"}
                    </button>
                  </div>
                  {(coverHasCustomBase || bundle.files["source.jpg"]) && (
                    <button
                      type="button"
                      className="md-btn text sm"
                      disabled={updatingCover}
                      onClick={handleResetCover}
                      title="清除自定义底图并恢复原始视频封面与默认角标"
                    >
                      恢复原封面
                    </button>
                  )}
                </div>

                {coverPanelOpen && (
                  <div
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      gap: 10,
                      paddingTop: 8,
                      borderTop: "1px solid var(--md-sys-color-outline-variant)",
                    }}
                  >
                    <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
                      <label className="md-field" style={{ flex: 1, minWidth: 140 }}>
                        <span className="md-field-label">封面角标文案（留空不贴角标）</span>
                        <input
                          className="md-input"
                          maxLength={24}
                          value={coverBadgeText}
                          onChange={(e) => setCoverBadgeText(e.target.value)}
                          placeholder="留空保持干净封面"
                        />
                      </label>
                      <div className="md-field" style={{ width: 132 }}>
                        <span className="md-field-label">角标配色</span>
                        <div className="md-row" style={{ gap: 6 }}>
                          <input
                            type="color"
                            aria-label="选择角标配色"
                            value={/^#[0-9A-Fa-f]{6}$/.test(coverAccentHex) ? coverAccentHex : "#FF7EB6"}
                            onChange={(e) => setCoverAccentHex(e.target.value.toUpperCase())}
                            style={{ width: 34, height: 34, border: "none", background: "transparent", cursor: "pointer" }}
                          />
                          <input
                            className="md-input tabular-nums"
                            aria-label="角标配色十六进制值"
                            style={{ padding: "6px 8px" }}
                            value={coverAccentHex}
                            onChange={(e) => setCoverAccentHex(e.target.value)}
                          />
                        </div>
                      </div>
                    </div>

                    <div className="md-row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                      <div className="md-row" style={{ flexWrap: "wrap", gap: 6 }}>
                        <span className="md-card-subtitle" style={{ fontSize: 12 }}>角标位置：</span>
                        {(
                          [
                            ["top-left", "左上"],
                            ["top-right", "右上"],
                            ["bottom-left", "左下"],
                            ["bottom-right", "右下"],
                          ] as const
                        ).map(([pos, label]) => (
                          <button
                            key={pos}
                            type="button"
                            aria-pressed={coverPosition === pos}
                            className={`md-chip ${coverPosition === pos ? "selected" : ""}`}
                            style={{ height: 26, fontSize: 12 }}
                            onClick={() => setCoverPosition(pos)}
                          >
                            {label}
                          </button>
                        ))}
                      </div>

                      <div className="md-row" style={{ gap: 6 }}>
                        <select
                          className="md-select"
                          style={{ height: 30, padding: "2px 8px", fontSize: 12 }}
                          value={coverFrameSource}
                          onChange={(e) => setCoverFrameSource(e.target.value as "source" | "output")}
                          title="截取视频帧时使用的源视频"
                        >
                          <option value="source">截帧来源：原片无字幕</option>
                          <option value="output">截帧来源：成品含字幕</option>
                        </select>
                        <button
                          type="button"
                          className="md-btn filled sm"
                          disabled={updatingCover}
                          onClick={handleApplyCoverBadge}
                        >
                          {updatingCover ? "应用中..." : "应用角标"}
                        </button>
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {bundle.files["output.mp4"] ? (
                <video
                  ref={videoElRef}
                  key={`${bundle.video.id}-${videoMediaVersion}`}
                  controls
                  src={`/api/videos/${bundle.video.id}/media/output.mp4?t=${encodeURIComponent(videoMediaVersion || String(bundle.video.id))}`}
                  style={{ width: "100%", borderRadius: 12, background: "#000" }}
                />
              ) : (
                <div
                  className="md-banner"
                  style={{
                    marginTop: 4,
                    padding: "10px 12px",
                    borderRadius: 12,
                    background: "var(--md-sys-color-surface-container-low)",
                    color: "var(--md-sys-color-on-surface)",
                    border: "1px solid var(--md-sys-color-outline-variant)",
                    fontSize: 12.5,
                    lineHeight: 1.5,
                  }}
                >
                  <div className="md-row" style={{ gap: 8, alignItems: "flex-start" }}>
                    <Icon name="info" size={16} />
                    <span>
                      当前未压制带硬字幕的成品 MP4（如归档字幕模式）。您可直接点击右侧投稿按钮上传原片生肉，也可点击「精修后重配色压制」先压制硬字幕。
                    </span>
                  </div>
                </div>
              )}
            </div>

            <div className="md-card">
              <div className="md-row-between" style={{ marginBottom: 10 }}>
                <h3 className="md-card-title">抽样双语字幕核验</h3>
                <div className="md-row" style={{ gap: 6 }}>
                  {bundle.files["final.ass"] && (
                    <a
                      href={`/api/videos/${bundle.video.id}/media/final.ass?t=${encodeURIComponent(coverCacheBust || bundle.video.updated_at || "")}`}
                      download
                      className="md-btn text sm"
                      style={{ textDecoration: "none" }}
                    >
                      下载 ASS
                    </a>
                  )}
                  {bundle.files["final.srt"] && (
                    <a
                      href={`/api/videos/${bundle.video.id}/media/final.srt?t=${encodeURIComponent(coverCacheBust || bundle.video.updated_at || "")}`}
                      download
                      className="md-btn text sm"
                      style={{ textDecoration: "none" }}
                    >
                      下载 SRT
                    </a>
                  )}
                </div>
              </div>
              {bundle.samples.length === 0 ? (
                <p className="md-card-subtitle">暂无抽样字幕记录。</p>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  {bundle.samples.map((s, idx) => {
                    const canSeek = bundle.files["output.mp4"] && parseSubtitleTimestampSec(s.time) != null;
                    return canSeek ? (
                      <button
                        key={idx}
                        type="button"
                        onClick={() => handleSeekToSubtitle(s.time)}
                        style={{
                          width: "100%",
                          textAlign: "left",
                          fontFamily: "inherit",
                          color: "inherit",
                          cursor: "pointer",
                          padding: "10px 12px",
                          borderRadius: 10,
                          background: "var(--md-sys-color-surface-container-lowest)",
                          border: "1px solid var(--md-sys-color-outline-variant)",
                        }}
                        title={`点击跳转到视频 ${s.time} 处播放核对`}
                      >
                        <div className="md-row-between">
                          <span className="md-card-subtitle tabular-nums">{s.time}</span>
                          <span
                            style={{
                              fontSize: 11.5,
                              color: "var(--md-sys-color-primary)",
                              fontWeight: 600,
                            }}
                          >
                            ▶ 跳转播放
                          </span>
                        </div>
                        <div style={{ fontWeight: 600, marginTop: 2 }}>{s.zh || "(无中文)"}</div>
                        <div className="md-card-subtitle">{s.ja}</div>
                      </button>
                    ) : (
                      <div
                        key={idx}
                        style={{
                          padding: "10px 12px",
                          borderRadius: 10,
                          background: "var(--md-sys-color-surface-container-lowest)",
                          border: "1px solid var(--md-sys-color-outline-variant)",
                        }}
                      >
                        <div className="md-card-subtitle tabular-nums">{s.time}</div>
                        <div style={{ fontWeight: 600, marginTop: 2 }}>{s.zh || "(无中文)"}</div>
                        <div className="md-card-subtitle">{s.ja}</div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <TimelineSummaryPanel
              videoId={bundle.video.id}
              bvid={effectiveBvid}
              hasVideoPlayer={Boolean(bundle.files["output.mp4"])}
              hasSubtitles={Boolean(bundle.files["final.srt"] || bundle.files["final.ass"])}
              globalTimelineEnabled={Boolean(system?.timeline?.enabled)}
              onSeekToSec={handleSeekToSec}
              getCurrentPlayerSec={getCurrentPlayerSec}
              onInsertOutlineToDesc={handleInsertTimelineOutlineToDesc}
              onToast={onToast}
            />
          </div>

          {/* Right: Metadata, Publish Template & Upload Controls */}
          <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div className="md-row-between" style={{ flexWrap: "wrap" }}>
              <h3 className="md-card-title" style={{ margin: 0 }}>
                B 站投稿表单（强制转载合规）
              </h3>
              <div className="md-row" style={{ gap: 6 }}>
                <button type="button" className="md-btn text sm" onClick={onGoBilibili}>
                  管理模板 / B 站账号
                </button>
                <span
                  className="md-status-pill primary"
                  title="B 站 API 参数 copyright=2（强制转载并附带原视频链接）"
                >
                  稿件类型：转载
                </span>
              </div>
            </div>

            {isUploading && (
              <div
                className="md-card"
                style={{
                  padding: 14,
                  borderRadius: 14,
                  background: "var(--md-sys-color-primary-container)",
                  color: "var(--md-sys-color-on-primary-container)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                }}
              >
                <div className="md-row-between">
                  <div className="md-row" style={{ gap: 8 }}>
                    <Icon name="refresh" size={16} className="md-spin" />
                    <strong>正在后台投稿至 B 站...</strong>
                  </div>
                  <div className="md-row" style={{ gap: 8 }}>
                    <span className="tabular-nums" style={{ fontWeight: 700 }}>
                      {uploadPct.toFixed(1)}%
                    </span>
                    <button
                      type="button"
                      className="md-btn outlined sm"
                      disabled={busy}
                      onClick={handleCancelUpload}
                    >
                      取消上传
                    </button>
                  </div>
                </div>
                <MdLinearProgress
                  value={Math.min(100, Math.max(4, uploadPct))}
                  label="B 站上传进度"
                  onContainer
                />
                <div style={{ fontSize: 12, opacity: 0.9 }}>{uploadLine}</div>
              </div>
            )}

            {isUploaded && (
              <div
                className="md-card md-row-between"
                style={{
                  padding: "12px 14px",
                  borderRadius: "var(--md-sys-shape-md)",
                  background: "var(--md-sys-color-success-container)",
                  color: "var(--md-sys-color-on-success-container)",
                  flexWrap: "wrap",
                  gap: 8,
                }}
              >
                <div className="md-row" style={{ gap: 8 }}>
                  <Icon name="check" size={18} />
                  <div>
                    <div style={{ fontWeight: 700 }}>
                      已投稿成功{effectiveBvid ? ` · ${effectiveBvid}` : ""}
                    </div>
                    <div style={{ fontSize: 12, opacity: 0.88 }}>
                      稿件已送达 B 站创作中心（按所选缓冲模式发布）
                    </div>
                  </div>
                </div>
                {effectiveBvid && (
                  <a
                    href={`https://www.bilibili.com/video/${effectiveBvid}`}
                    target="_blank"
                    rel="noreferrer"
                    className="md-btn tonal sm"
                    style={{ textDecoration: "none" }}
                  >
                    打开 B 站稿件 <Icon name="open" size={14} />
                  </a>
                )}
              </div>
            )}

            {!isUploading && !isUploaded && effectiveError && (
              <div
                className="md-card"
                style={{
                  padding: "10px 14px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-error-container)",
                  color: "var(--md-sys-color-on-error-container)",
                  fontSize: 12,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                <strong>上次投稿提示：</strong> {effectiveError}
              </div>
            )}

            <div className="md-row" style={{ flexWrap: "wrap" }}>
              {vtubers.length > 0 && (
                <label className="md-field" style={{ flex: 1, minWidth: 170 }}>
                  <span className="md-field-label">关联 VTB 档案</span>
                  <select
                    className="md-select"
                    value={selectedVtuberId ?? ""}
                    onChange={(e) => handleChangeVtuber(e.target.value)}
                  >
                    <option value="">不绑定 VTB 档案</option>
                    {vtubers.map((v) => (
                      <option key={v.id} value={v.id}>
                        {v.name}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {templates.length > 0 && (
                <label className="md-field" style={{ flex: 1, minWidth: 200 }}>
                  <span className="md-field-label">切换 / 套用发布模板</span>
                  <select
                    className="md-select"
                    value={selectedTemplateId ?? ""}
                    onChange={(e) => {
                      if (e.target.value) applyTemplate(Number(e.target.value));
                    }}
                  >
                    <option value="">选择预设模板填充标题/简介/分区/标签...</option>
                    {templates.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.name} {t.is_default ? "(默认)" : ""}
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>

            {vtubers.length > 1 && (
              <div
                className="md-field"
                style={{
                  padding: "10px 12px",
                  borderRadius: 12,
                  background: "var(--md-sys-color-surface-container-lowest)",
                  border: "1px solid var(--md-sys-color-outline-variant)",
                }}
              >
                <div className="md-row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                  <span className="md-field-label" style={{ margin: 0 }}>
                    联动参与 VTB（用于限定声纹分色与合并术语库）
                  </span>
                  <div className="md-row" style={{ gap: 6 }}>
                    <button
                      type="button"
                      className="md-btn tonal sm"
                      disabled={detectingCollab || busy}
                      onClick={handleDetectCollab}
                    >
                      <Icon
                        name="refresh"
                        size={14}
                        className={detectingCollab ? "md-spin" : undefined}
                      />
                      {detectingCollab ? "识别中..." : "自动识别"}
                    </button>
                    {collabVtuberIds !== null && (
                      <button
                        type="button"
                        className="md-btn text sm"
                        onClick={() => {
                          userTouchedFormRef.current = true;
                          setHasUnsavedChanges(true);
                          setCollabVtuberIds(null);
                        }}
                      >
                        恢复自动
                      </button>
                    )}
                  </div>
                </div>
                <div className="md-row" style={{ flexWrap: "wrap", gap: 6, marginTop: 6 }}>
                  {vtubers.map((v) => {
                    const effectiveIds =
                      collabVtuberIds !== null
                        ? collabVtuberIds
                        : selectedVtuberId != null
                          ? [selectedVtuberId]
                          : [];
                    const selected = effectiveIds.includes(v.id);
                    return (
                      <button
                        key={v.id}
                        type="button"
                        aria-pressed={selected}
                        className={`md-chip ${selected ? "selected" : ""}`}
                        style={{ height: 28, fontSize: 12 }}
                        onClick={() => toggleCollabVtuber(v.id)}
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
                        {v.id === selectedVtuberId && (
                          <span style={{ opacity: 0.72, fontSize: 11 }}>主</span>
                        )}
                      </button>
                    );
                  })}
                </div>
                <div className="md-card-subtitle" style={{ fontSize: 11.5, marginTop: 4 }}>
                  {collabVtuberIds === null
                    ? "当前为自动模式：AI 与声纹阶段会自动检测标题/简介中提及的联动 VTB。"
                    : `已选定 ${collabVtuberIds.length} 位参与 VTB；修改后点击下方「精修后重配色压制」即可按最新名单重新分色。`}
                </div>
              </div>
            )}

            <label className="md-field">
              <span className="md-field-label">投稿标题（{titleZh.length}/80）</span>
              <input
                className="md-input"
                maxLength={80}
                value={titleZh}
                onChange={(e) => {
                  userTouchedFormRef.current = true;
                  userEditedTitleRef.current = true;
                  setHasUnsavedChanges(true);
                  setTitleZh(e.target.value);
                }}
              />
            </label>

            <div className="md-row" style={{ flexWrap: "wrap" }}>
              <label className="md-field" style={{ width: 175 }}>
                <span className="md-field-label">投稿分区</span>
                <select
                  className="md-select"
                  value={biliTid}
                  onChange={(e) => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setBiliTid(Number(e.target.value));
                  }}
                >
                  {partitions.map((p) => (
                    <option key={p.tid} value={p.tid}>
                      {p.name} ({p.tid})
                    </option>
                  ))}
                </select>
              </label>
              <label className="md-field" style={{ flex: 1, minWidth: 180 }}>
                <span className="md-field-label">投稿标签（逗号分隔）</span>
                <input
                  className="md-input"
                  value={biliTagsText}
                  onChange={(e) => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setBiliTagsText(e.target.value);
                  }}
                />
              </label>
            </div>

            <BilibiliSeasonField
              label="投稿合集（可选，投稿后自动归入所选合集）"
              emptyLabel="不加入合集"
              seasons={seasons}
              configured={seasonsConfigured}
              loading={seasonsLoading}
              error={seasonsError}
              seasonId={biliSeasonId}
              sectionId={biliSectionId}
              onChange={(sid, secId) => {
                userTouchedFormRef.current = true;
                setHasUnsavedChanges(true);
                setBiliSeasonId(sid);
                setBiliSectionId(secId);
              }}
              onRefresh={loadSeasons}
              actionSlot={
                isUploaded && effectiveBvid && biliSeasonId ? (
                  <button
                    type="button"
                    className="md-btn tonal sm"
                    disabled={attachingSeason || busy}
                    onClick={handleAttachSeason}
                    title="将已投稿的该视频直接加入当前所选 B 站合集"
                  >
                    {attachingSeason ? "加入中..." : "加入该合集"}
                  </button>
                ) : undefined
              }
            />

            <label className="md-field">
              <span className="md-field-label">转载来源（强制原视频链接）</span>
              <input className="md-input" readOnly value={bundle.video.source_url} />
            </label>

            <label className="md-field">
              <span className="md-field-label">视频简介（含原链接与 AI 声明）</span>
              <textarea
                className="md-textarea"
                rows={6}
                value={descZh}
                onChange={(e) => {
                  userTouchedFormRef.current = true;
                  userEditedDescRef.current = true;
                  setHasUnsavedChanges(true);
                  setDescZh(e.target.value);
                }}
              />
            </label>

            <div className="md-field">
              <span className="md-field-label">发布模式</span>
              <div className="md-btn-group" role="group" aria-label="发布模式" style={{ alignSelf: "flex-start" }}>
                <button
                  type="button"
                  aria-pressed={publishMode === "private"}
                  className={`md-btn-group-item ${publishMode === "private" ? "active" : ""}`}
                  onClick={() => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setPublishMode("private");
                  }}
                >
                  {publishMode === "private" && <Icon name="check" size={16} />}
                  仅自己可见
                </button>
                <button
                  type="button"
                  aria-pressed={publishMode === "scheduled"}
                  className={`md-btn-group-item ${publishMode === "scheduled" ? "active" : ""}`}
                  onClick={() => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setPublishMode("scheduled");
                  }}
                >
                  {publishMode === "scheduled" && <Icon name="check" size={16} />}
                  定时延迟发布
                </button>
                <button
                  type="button"
                  aria-pressed={publishMode === "public"}
                  className={`md-btn-group-item ${publishMode === "public" ? "active" : ""}`}
                  onClick={() => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setPublishMode("public");
                  }}
                >
                  {publishMode === "public" && <Icon name="check" size={16} />}
                  立刻公开发布
                </button>
              </div>
            </div>

            {publishMode === "scheduled" && (
              <label className="md-field">
                <span className="md-field-label">延迟公开小时数（4–48 整数，建议 6–12 小时缓冲）</span>
                <input
                  type="number"
                  min={4}
                  max={48}
                  step={1}
                  className="md-input tabular-nums"
                  value={delayHoursInput}
                  onChange={(e) => {
                    userTouchedFormRef.current = true;
                    setHasUnsavedChanges(true);
                    setDelayHoursInput(e.target.value);
                  }}
                  onBlur={() => {
                    const raw = delayHoursInput.trim();
                    const n = raw === "" ? NaN : Number(raw);
                    const clamped = Number.isFinite(n) ? Math.max(4, Math.min(48, Math.round(n))) : 8;
                    setDelayHoursInput(String(clamped));
                  }}
                />
              </label>
            )}

            <div className="md-row-between">
              <div>
                <div style={{ fontWeight: 600 }}>锁定永久保留原片与成品</div>
                <div className="md-card-subtitle">开启后磁盘自动回收不会清理此视频</div>
              </div>
              <MdSwitch
                checked={keepForever}
                label="锁定永久保留原片与成品"
                onChange={() => {
                  userTouchedFormRef.current = true;
                  setHasUnsavedChanges(true);
                  setKeepForever(!keepForever);
                }}
              />
            </div>

            {dryRunCmd && (
              <div className="md-log-box" style={{ maxHeight: 120 }}>
                <span style={{ opacity: 0.65 }}>Dry-Run biliup 命令：</span>
                <code style={{ wordBreak: "break-all" }}>{dryRunCmd}</code>
              </div>
            )}

            <div className="md-row" style={{ flexWrap: "wrap", justifyContent: "flex-end", marginTop: "auto" }}>
              <button
                className="md-btn text"
                disabled={busy || isUploading || isProcessing}
                onClick={handleRepairMissingAi}
                title="检测并补跑漏字/卡死分片（跳过健康分片缓存，不重复扣费）"
              >
                质检补跑缺段
              </button>
              <button
                className="md-btn text"
                disabled={busy || isUploading || isProcessing}
                onClick={() => handleRecolor(nonokaSync?.has_changes ? "sync_nonoka" : "auto")}
                title="自动检测 Nonoka 精修字幕/剪辑并重新压制（未修改时可重新执行声纹上色）"
              >
                {nonokaSync?.has_changes ? "同步改动并重压" : "精修后重配色压制"}
              </button>
              {hasUnsavedChanges && (
                <span className="md-status-pill warning" style={{ marginRight: "auto" }}>
                  有未保存修改
                </span>
              )}
              <button className="md-btn outlined" disabled={busy || isUploading || isProcessing} onClick={handleSaveMeta}>
                保存修改
              </button>
              <button className="md-btn tonal" disabled={busy || isProcessing} onClick={() => handleUpload(true)}>
                预览命令
              </button>
              {isUploaded ? (
                <>
                  <button
                    className="md-btn outlined"
                    disabled={busy || isProcessing}
                    onClick={() => handleUpload(false, true)}
                    title="如确实需要再次上传可点此重新投稿"
                  >
                    重新投稿
                  </button>
                  <button className="md-btn filled" disabled>
                    <Icon name="check" size={18} />
                    已投稿{effectiveBvid ? ` (${effectiveBvid})` : ""}
                  </button>
                </>
              ) : (
                <button
                  className="md-btn filled"
                  disabled={busy || isUploading || isProcessing}
                  onClick={() => handleUpload(false)}
                >
                  <Icon name={isUploading ? "refresh" : "upload"} size={18} className={isUploading ? "md-spin" : undefined} />
                  {isUploading
                    ? `上传中 ${uploadPct.toFixed(0)}%`
                    : publishMode === "public"
                      ? "立刻公开发布"
                      : publishMode === "scheduled"
                        ? "确认定时投稿"
                        : "确认投稿"}
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
