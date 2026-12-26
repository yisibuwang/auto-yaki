import React, { useEffect, useState } from "react";
import { api } from "../api/client";
import type { CleanupMode, CleanupPolicy, StorageSummary } from "../api/types";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";
import { MdSwitch } from "../components/MdSwitch";
import { VideoStatusPill } from "../components/StatusPill";
import { formatBytes } from "../theme/color";

interface Props {
  onRefreshGlobal: () => Promise<void>;
  onToast: (msg: string) => void;
}

const MODES: Array<{ id: CleanupMode; label: string }> = [
  { id: "keep_forever", label: "永久保留" },
  { id: "max_size_gb", label: "按体积上限" },
  { id: "max_age_days", label: "按保留天数" },
  { id: "hybrid", label: "体积 + 天数混合" },
];

export const StoragePage: React.FC<Props> = ({ onRefreshGlobal, onToast }) => {
  const dialog = useDialog();
  const [summary, setSummary] = useState<StorageSummary | null>(null);
  const [policy, setPolicy] = useState<CleanupPolicy>({
    mode: "keep_forever",
    max_size_gb: 100,
    target_watermark_ratio: 0.85,
    max_age_days: 7,
    delete_archives: false,
  });
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [deleteArchivesWithClean, setDeleteArchivesWithClean] = useState(false);
  const [busy, setBusy] = useState(false);

  const BUSY_STATUSES = new Set([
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

  const load = async () => {
    const data = await api.getStorage();
    setSummary(data);
    setPolicy({
      ...data.policy,
      delete_archives: Boolean(data.policy.delete_archives),
    });
    const selectableIds = new Set(
      data.items
        .filter((item) => (item.reclaimable_bytes > 0 || item.archive_bytes > 0) && !BUSY_STATUSES.has(item.status))
        .map((item) => item.video_row_id)
    );
    setSelectedIds((prev) => prev.filter((id) => selectableIds.has(id)));
  };

  useEffect(() => {
    load().catch((err) => onToast(`加载存储信息失败：${err instanceof Error ? err.message : String(err)}`));
  }, []);

  const savePolicy = async () => {
    const safePolicy: CleanupPolicy = {
      ...policy,
      max_size_gb: Math.max(1, Number(policy.max_size_gb) || 100),
      max_age_days: Math.max(1, Math.round(Number(policy.max_age_days) || 7)),
    };
    setPolicy(safePolicy);
    setBusy(true);
    try {
      await api.saveSettings({ cleanup_policy: safePolicy });
      onToast("已保存磁盘回收策略");
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`保存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const runPolicyNow = async () => {
    setBusy(true);
    try {
      const rep = await api.runCleanup();
      onToast(`策略清理完成：释放 ${formatBytes(rep.freed_bytes)}（共 ${rep.cleaned_video_ids.length} 条）`);
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`策略清理失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const visibleItems = (summary?.items || []).filter(
    (item) => item.reclaimable_bytes > 0 || item.archive_bytes > 0
  );
  const selectableIds = visibleItems
    .filter((item) => !BUSY_STATUSES.has(item.status) && !item.keep_forever && !item.vtuber_keep_forever)
    .map((item) => item.video_row_id);
  const selectedItems = visibleItems.filter((item) => selectedIds.includes(item.video_row_id));
  const selectedPinnedCount = selectedItems.filter(
    (item) => item.keep_forever || item.vtuber_keep_forever
  ).length;
  const selectedMediaIds = selectedItems
    .filter((item) => item.reclaimable_bytes > 0)
    .map((item) => item.video_row_id);
  const selectedArchiveIds = selectedItems
    .filter((item) => item.archive_bytes > 0)
    .map((item) => item.video_row_id);
  const cleanTargetIds = deleteArchivesWithClean
    ? selectedItems.map((item) => item.video_row_id)
    : selectedMediaIds;

  const cleanSelected = async () => {
    if (cleanTargetIds.length === 0) return;
    const pinnedWarn =
      selectedPinnedCount > 0
        ? [`注意：所选项中包含 ${selectedPinnedCount} 条已锁定永久保留的视频，本次手动清理将强制覆盖锁定并释放空间`]
        : [];
    const ok = await dialog.confirm({
      title: deleteArchivesWithClean ? "彻底清理选中视频与字幕" : "清理选中视频缓存",
      message: deleteArchivesWithClean
        ? `确认清理选中的 ${cleanTargetIds.length} 条视频的大体积缓存与归档字幕/元数据吗？`
        : `确认清理选中的 ${cleanTargetIds.length} 条视频大体积缓存吗？`,
      details: [
        ...(deleteArchivesWithClean
          ? ["原片、压制成品以及 ASS/SRT 字幕、封面与元数据都将一并删除（不可撤销）"]
          : ["原片与压制成品会被清理以释放空间，字幕与元数据将保留"]),
        ...pinnedWarn,
      ],
      confirmLabel: deleteArchivesWithClean ? "彻底清理" : "确认清理",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    setBusy(true);
    try {
      const rep = await api.runCleanup(cleanTargetIds, {
        delete_media: true,
        delete_archives: deleteArchivesWithClean,
      });
      setSelectedIds([]);
      onToast(`手动释放完成：共释放 ${formatBytes(rep.freed_bytes)}`);
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`释放缓存失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const cleanSelectedSubtitles = async () => {
    if (selectedArchiveIds.length === 0) return;
    const pinnedWarn =
      selectedPinnedCount > 0
        ? [`注意：所选项中包含 ${selectedPinnedCount} 条已锁定永久保留的视频，本次手动删除将覆盖锁定`]
        : [];
    const ok = await dialog.confirm({
      title: "删除选中视频的字幕与归档",
      message: `确认删除选中的 ${selectedArchiveIds.length} 条视频的归档字幕与元数据文件吗？`,
      details: [
        "将清理 ASS/SRT 字幕、封面与元数据文件（此操作不可撤销）",
        "如该视频仍保留原片或成品 MP4，不会删除视频文件",
        ...pinnedWarn,
      ],
      confirmLabel: "删除字幕",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    setBusy(true);
    try {
      const rep = await api.runCleanup(selectedArchiveIds, {
        delete_media: false,
        delete_archives: true,
      });
      setSelectedIds([]);
      onToast(`已删除字幕与归档：共释放 ${formatBytes(rep.freed_bytes)}`);
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`删除字幕失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const cleanSingleSubtitles = async (item: StorageSummary["items"][number]) => {
    const ok = await dialog.confirm({
      title: "删除字幕与归档文件",
      message: `确认删除「${item.title}」的归档字幕与元数据（${formatBytes(item.archive_bytes)}）吗？`,
      details: [
        "将删除该任务的 ASS/SRT 字幕、封面与元数据文件（不可撤销）",
        item.reclaimable_bytes > 0 ? "该任务的大体积视频缓存将保持不变" : "清理后该目录将被移除",
      ],
      confirmLabel: "删除字幕",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    setBusy(true);
    try {
      const rep = await api.runCleanup([item.video_row_id], {
        delete_media: false,
        delete_archives: true,
      });
      onToast(`已删除字幕与归档：释放 ${formatBytes(rep.freed_bytes)}`);
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`删除字幕失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleOpenFolder = async (rowId: number) => {
    try {
      await api.openVideoFolder(rowId);
    } catch (err) {
      onToast(`打开目录失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const toggleVideoPin = async (rowId: number, current: boolean) => {
    try {
      await api.patchVideo(rowId, { keep_forever: !current });
      onToast(!current ? "已锁定该视频永久保留" : "已解除永久保留锁");
      await load();
      await onRefreshGlobal();
    } catch (err) {
      onToast(`操作失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const allSelected = selectableIds.length > 0 && selectableIds.every((id) => selectedIds.includes(id));
  const someSelected = selectableIds.some((id) => selectedIds.includes(id)) && !allSelected;

  const toggleSelectAll = () => {
    if (allSelected) {
      setSelectedIds([]);
    } else {
      setSelectedIds(selectableIds);
    }
  };

  const total = Math.max(1, summary?.total_bytes || 0);
  const rawPct = ((summary?.raw_media_bytes || 0) / total) * 100;
  const rendPct = ((summary?.rendered_bytes || 0) / total) * 100;
  const archPct = ((summary?.archive_bytes || 0) / total) * 100;

  return (
    <div className="md-page-inner">
      <div>
        <h2 style={{ margin: 0, fontSize: 22 }}>存储与灵活磁盘回收</h2>
        <p className="md-card-subtitle">
          自由设定「永久保留」或「自定义体积上限（GB）FIFO 自动回收」，默认保留 ASS/SRT 字幕、封面与元数据，也可按需手动或自动一并删除。
        </p>
      </div>

      {/* Breakdown Bar */}
      <div className="md-card elevated">
        <div className="md-row-between" style={{ marginBottom: 12 }}>
          <div>
            <h3 className="md-card-title">当前缓存总占用</h3>
            <div className="tabular-nums" style={{ fontSize: 28, fontWeight: 700 }}>
              {formatBytes(summary?.total_bytes || 0)}
            </div>
          </div>
          <div style={{ textAlign: "right" }}>
            <span className="md-card-subtitle">可安全回收（已投稿且未锁定）</span>
            <div className="tabular-nums" style={{ fontSize: 20, fontWeight: 600, color: "var(--md-sys-color-primary)" }}>
              {formatBytes(summary?.reclaimable_bytes || 0)}
            </div>
          </div>
        </div>

        <div
          style={{
            display: "flex",
            height: 12,
            borderRadius: 999,
            overflow: "hidden",
            background: "var(--md-sys-color-surface-container-highest)",
            marginBottom: 10,
          }}
        >
          <div style={{ width: `${rawPct}%`, background: "var(--md-sys-color-primary)" }} />
          <div style={{ width: `${rendPct}%`, background: "var(--md-sys-color-tertiary)" }} />
          <div style={{ width: `${archPct}%`, background: "var(--md-sys-color-success)" }} />
        </div>

        <div className="md-row" style={{ flexWrap: "wrap", gap: 18 }}>
          <span className="md-card-subtitle tabular-nums">
            <span style={{ color: "var(--md-sys-color-primary)" }} aria-hidden="true">●</span> 原片与中间音视频：{formatBytes(summary?.raw_media_bytes || 0)}
          </span>
          <span className="md-card-subtitle tabular-nums">
            <span style={{ color: "var(--md-sys-color-tertiary)" }} aria-hidden="true">●</span> 成品硬压 MP4：{formatBytes(summary?.rendered_bytes || 0)}
          </span>
          <span className="md-card-subtitle tabular-nums">
            <span style={{ color: "var(--md-sys-color-success)" }} aria-hidden="true">●</span> 永久保留归档（字幕/JSON/封面）：{formatBytes(summary?.archive_bytes || 0)}
          </span>
        </div>
      </div>

      {/* Policy Card */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <h3 className="md-card-title">自动清理策略配置</h3>
        <div className="md-btn-group" role="group" aria-label="自动清理策略" style={{ alignSelf: "flex-start" }}>
          {MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              aria-pressed={policy.mode === m.id}
              className={`md-btn-group-item ${policy.mode === m.id ? "active" : ""}`}
              onClick={() => setPolicy({ ...policy, mode: m.id })}
            >
              {policy.mode === m.id && <Icon name="check" size={16} />}
              {m.label}
            </button>
          ))}
        </div>

        {policy.mode === "keep_forever" && (
          <p className="md-card-subtitle">
            当前为「永久保留」模式：后台不会自动删除任何视频，仅在下方手动勾选释放时才清理大体积缓存。
          </p>
        )}

        {(policy.mode === "max_size_gb" || policy.mode === "hybrid") && (
          <div className="md-row" style={{ flexWrap: "wrap" }}>
            <label className="md-field" style={{ width: 220 }}>
              <span className="md-field-label">自定义缓存体积上限（GB）</span>
              <input
                type="number"
                min={1}
                step={5}
                className="md-input tabular-nums"
                value={policy.max_size_gb || ""}
                onChange={(e) => setPolicy({ ...policy, max_size_gb: Number(e.target.value) })}
                onBlur={() => setPolicy((prev) => ({ ...prev, max_size_gb: Math.max(1, Number(prev.max_size_gb) || 100) }))}
              />
            </label>
            <div className="md-row" style={{ paddingTop: 20, gap: 6 }}>
              {[50, 100, 200, 500].map((gb) => (
                <button
                  key={gb}
                  type="button"
                  aria-pressed={policy.max_size_gb === gb}
                  className={`md-chip ${policy.max_size_gb === gb ? "selected" : ""}`}
                  onClick={() => setPolicy({ ...policy, max_size_gb: gb })}
                >
                  {gb} GB
                </button>
              ))}
            </div>
          </div>
        )}

        {(policy.mode === "max_age_days" || policy.mode === "hybrid") && (
          <label className="md-field" style={{ width: 220 }}>
            <span className="md-field-label">投稿过审后保留天数</span>
            <input
              type="number"
              min={1}
              step={1}
              className="md-input tabular-nums"
              value={policy.max_age_days || ""}
              onChange={(e) => setPolicy({ ...policy, max_age_days: Number(e.target.value) })}
              onBlur={() => setPolicy((prev) => ({ ...prev, max_age_days: Math.max(1, Math.round(Number(prev.max_age_days) || 7)) }))}
            />
          </label>
        )}

        {policy.mode !== "keep_forever" && (
          <div className="md-row-between" style={{ gap: 12, flexWrap: "wrap" }}>
            <div>
              <div style={{ fontWeight: 600, fontSize: 14 }}>自动清理时同时删除字幕与归档</div>
              <div className="md-card-subtitle">
                默认关闭（清理大体积视频时保留 ASS/SRT 字幕、封面与元数据）；开启后按策略回收时一并清空目录。
              </div>
            </div>
            <MdSwitch
              checked={Boolean(policy.delete_archives)}
              label="自动清理时同时删除字幕与归档"
              onChange={() => setPolicy((prev) => ({ ...prev, delete_archives: !prev.delete_archives }))}
            />
          </div>
        )}

        <div className="md-row">
          <button className="md-btn filled" disabled={busy} onClick={savePolicy}>
            保存清理策略
          </button>
          <button className="md-btn tonal" disabled={busy} onClick={runPolicyNow}>
            立即按策略巡检一次
          </button>
        </div>
      </div>

      {/* Per-Video Storage Table */}
      <div className="md-card outlined" style={{ padding: 0, overflow: "hidden" }}>
        <div
          className="md-row-between"
          style={{
            padding: "16px 20px",
            borderBottom: "1px solid var(--md-sys-color-outline-variant)",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <div>
            <h3 className="md-card-title" style={{ margin: 0 }}>
              视频缓存明细与防删锁定
            </h3>
            <div className="md-card-subtitle tabular-nums" style={{ marginTop: 2 }}>
              仅显示存在本地占用的记录（当前 {visibleItems.length} 条）
            </div>
          </div>
          <div className="md-row" style={{ gap: 10, flexWrap: "wrap" }}>
            <label
              className="md-row"
              style={{ gap: 6, fontSize: 13, cursor: "pointer", userSelect: "none" }}
              title="勾选后点击「释放已选」会同时删除原片/成品视频与 ASS/SRT 字幕及元数据"
            >
              <input
                type="checkbox"
                className="md-checkbox"
                checked={deleteArchivesWithClean}
                onChange={(e) => setDeleteArchivesWithClean(e.target.checked)}
              />
              <span>同时删除字幕与归档</span>
            </label>
            <button
              type="button"
              className="md-btn outlined sm"
              disabled={busy || selectedArchiveIds.length === 0}
              onClick={cleanSelectedSubtitles}
              title="仅删除已勾选视频的 ASS/SRT 字幕、封面与元数据"
            >
              <Icon name="subtitles" size={15} />
              删除字幕 ({selectedArchiveIds.length})
            </button>
            <button
              type="button"
              className="md-btn danger sm"
              disabled={busy || cleanTargetIds.length === 0}
              onClick={cleanSelected}
            >
              <Icon name="delete" size={16} />
              {deleteArchivesWithClean
                ? `彻底清理已选 (${cleanTargetIds.length})`
                : `释放已选 (${cleanTargetIds.length})`}
            </button>
          </div>
        </div>
        {!summary || visibleItems.length === 0 ? (
          <div style={{ padding: 36, textAlign: "center" }} className="md-card-subtitle">
            当前没有占用磁盘空间的视频缓存或归档字幕记录。
          </div>
        ) : (
          <div style={{ overflowX: "auto" }}>
          <table className="md-table compact">
            <thead>
              <tr>
                <th style={{ width: 42, textAlign: "center" }}>
                  <input
                    type="checkbox"
                    className="md-checkbox"
                    aria-label="全选可清理视频"
                    title={selectableIds.length > 0 ? "全选 / 取消全选所有可清理视频" : "当前无可清理视频"}
                    disabled={selectableIds.length === 0}
                    checked={allSelected}
                    ref={(el) => {
                      if (el) el.indeterminate = someSelected;
                    }}
                    onChange={toggleSelectAll}
                  />
                </th>
                <th style={{ minWidth: 240 }}>视频</th>
                <th>状态</th>
                <th>大体积缓存</th>
                <th title="包含 ASS/SRT 字幕、封面与元数据文件">归档字幕</th>
                <th>永久锁定</th>
                <th style={{ textAlign: "right" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {visibleItems.map((item) => {
                const pinned = item.keep_forever || item.vtuber_keep_forever;
                const isBusyStatus = BUSY_STATUSES.has(item.status);
                const disabledCheck = isBusyStatus;
                const isChecked = selectedIds.includes(item.video_row_id);
                return (
                  <tr key={item.video_row_id} className={isChecked ? "selected" : undefined}>
                    <td style={{ textAlign: "center" }}>
                      <input
                        type="checkbox"
                        className="md-checkbox"
                        aria-label={`选择清理 ${item.title}`}
                        disabled={disabledCheck}
                        title={
                          isBusyStatus ? "该任务正在处理或上传中，暂不可清理" : "勾选用于批量释放缓存或删除字幕"
                        }
                        checked={isChecked}
                        onChange={() => toggleSelect(item.video_row_id)}
                      />
                    </td>
                    <td style={{ fontWeight: 500, wordBreak: "break-word" }}>{item.title}</td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <VideoStatusPill status={item.status} />
                    </td>
                    <td className="tabular-nums" style={{ whiteSpace: "nowrap" }}>
                      {formatBytes(item.reclaimable_bytes)}
                    </td>
                    <td className="tabular-nums" style={{ whiteSpace: "nowrap" }}>
                      {formatBytes(item.archive_bytes)}
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <button
                        type="button"
                        className={`md-btn ${pinned ? "tonal" : "text"} sm`}
                        disabled={item.vtuber_keep_forever}
                        onClick={() => toggleVideoPin(item.video_row_id, item.keep_forever)}
                        title={
                          item.vtuber_keep_forever
                            ? "已由 VTB 档案锁定永久保留，请在「VTB 档案」中调整"
                            : "切换单条防清理锁"
                        }
                      >
                        <Icon name={pinned ? "lock" : "unlock"} size={15} />
                        {item.vtuber_keep_forever ? "VTB 锁定" : item.keep_forever ? "已锁定" : "未锁定"}
                      </button>
                    </td>
                    <td style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                      <div className="md-row" style={{ justifyContent: "flex-end", gap: 4 }}>
                        {item.archive_bytes > 0 && (
                          <button
                            type="button"
                            className="md-btn text sm"
                            disabled={busy || isBusyStatus}
                            onClick={() => cleanSingleSubtitles(item)}
                            title={
                              isBusyStatus
                                ? "该任务正在执行中，暂不可删除字幕"
                                : "删除该视频的归档字幕、封面与元数据"
                            }
                          >
                            删字幕
                          </button>
                        )}
                        <button
                          type="button"
                          className="md-icon-btn sm"
                          disabled={item.has_local_dir === false}
                          onClick={() => handleOpenFolder(item.video_row_id)}
                          title="打开视频任务所在文件夹"
                          aria-label="打开视频任务所在文件夹"
                        >
                          <Icon name="folder" size={16} />
                        </button>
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
    </div>
  );
};
