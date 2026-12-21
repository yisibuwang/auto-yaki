import React, { useEffect, useState } from "react";
import { api } from "../api/client";
import type { CleanupMode, CleanupPolicy, StorageSummary } from "../api/types";
import { useDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icon";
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
  });
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    const data = await api.getStorage();
    setSummary(data);
    setPolicy(data.policy);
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

  const cleanSelected = async () => {
    if (selectedIds.length === 0) return;
    const ok = await dialog.confirm({
      title: "清理选中视频缓存",
      message: `确认清理选中的 ${selectedIds.length} 条视频大体积缓存吗？`,
      details: ["原片与压制成品会被清理以释放空间，字幕与元数据将永久保留"],
      confirmLabel: "确认清理",
      tone: "danger",
      icon: "delete",
    });
    if (!ok) return;
    setBusy(true);
    try {
      const rep = await api.runCleanup(selectedIds);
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

  const total = Math.max(1, summary?.total_bytes || 0);
  const rawPct = ((summary?.raw_media_bytes || 0) / total) * 100;
  const rendPct = ((summary?.rendered_bytes || 0) / total) * 100;
  const archPct = ((summary?.archive_bytes || 0) / total) * 100;

  return (
    <div className="md-page-inner">
      <div>
        <h2 style={{ margin: 0, fontSize: 22 }}>存储与灵活磁盘回收</h2>
        <p className="md-card-subtitle">
          自由设定「永久保留」或「自定义体积上限（GB）FIFO 自动回收」，清理时始终保留 ASS/SRT 字幕、封面与元数据。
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
            ● 原片与中间音视频：{formatBytes(summary?.raw_media_bytes || 0)}
          </span>
          <span className="md-card-subtitle tabular-nums">
            ● 成品硬压 MP4：{formatBytes(summary?.rendered_bytes || 0)}
          </span>
          <span className="md-card-subtitle tabular-nums">
            ● 永久保留归档（字幕/JSON/封面）：{formatBytes(summary?.archive_bytes || 0)}
          </span>
        </div>
      </div>

      {/* Policy Card */}
      <div className="md-card outlined" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <h3 className="md-card-title">自动清理策略配置</h3>
        <div className="md-segmented" style={{ flexWrap: "wrap", borderRadius: 16, alignSelf: "flex-start" }}>
          {MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              className={`md-segmented-item ${policy.mode === m.id ? "active" : ""}`}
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
      <div className="md-card outlined" style={{ padding: 0, overflowX: "auto" }}>
        <div className="md-row-between" style={{ padding: "16px 20px", borderBottom: "1px solid var(--md-sys-color-outline-variant)" }}>
          <h3 className="md-card-title" style={{ margin: 0 }}>
            视频缓存明细与防删锁定
          </h3>
          <button
            className="md-btn danger sm"
            disabled={busy || selectedIds.length === 0}
            onClick={cleanSelected}
          >
            <Icon name="delete" size={16} />
            释放已选 ({selectedIds.length})
          </button>
        </div>
        {!summary || summary.items.length === 0 ? (
          <div style={{ padding: 36, textAlign: "center" }} className="md-card-subtitle">
            暂无本地视频缓存记录。
          </div>
        ) : (
          <table className="md-table">
            <thead>
              <tr>
                <th style={{ width: 36 }} />
                <th>视频</th>
                <th>状态</th>
                <th>大体积缓存</th>
                <th>归档字幕</th>
                <th>永久锁定</th>
              </tr>
            </thead>
            <tbody>
              {summary.items.map((item) => {
                const pinned = item.keep_forever || item.vtuber_keep_forever;
                const isBusyStatus = [
                  "DOWNLOADING",
                  "PROCESSING_AI",
                  "COLORING_ASS",
                  "RENDERING",
                  "POST_PROCESSING",
                  "UPLOADING",
                ].includes(item.status);
                return (
                  <tr key={item.video_row_id}>
                    <td>
                      <input
                        type="checkbox"
                        disabled={item.reclaimable_bytes === 0 || isBusyStatus}
                        title={isBusyStatus ? "该任务正在处理或上传中，暂不可清理缓存" : undefined}
                        checked={selectedIds.includes(item.video_row_id)}
                        onChange={() => toggleSelect(item.video_row_id)}
                      />
                    </td>
                    <td style={{ fontWeight: 500 }}>{item.title}</td>
                    <td>
                      <VideoStatusPill status={item.status} />
                    </td>
                    <td className="tabular-nums">{formatBytes(item.reclaimable_bytes)}</td>
                    <td className="tabular-nums">{formatBytes(item.archive_bytes)}</td>
                    <td>
                      <button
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
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};
