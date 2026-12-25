import React from "react";
import type { BilibiliSeason } from "../api/types";
import { Icon } from "./Icon";

interface Props {
  label?: string;
  emptyLabel?: string;
  seasons: BilibiliSeason[];
  configured: boolean;
  loading: boolean;
  error: string;
  seasonId: number | null;
  sectionId: number | null;
  onChange: (nextSeasonId: number | null, nextSectionId: number | null) => void;
  onRefresh: () => void;
  actionSlot?: React.ReactNode;
}

export const BilibiliSeasonField: React.FC<Props> = ({
  label = "投稿合集（可选）",
  emptyLabel = "不加入合集",
  seasons,
  configured,
  loading,
  error,
  seasonId,
  sectionId,
  onChange,
  onRefresh,
  actionSlot,
}) => {
  const normalizedSeasonId = seasonId && seasonId > 0 ? seasonId : null;
  const selectedSeason =
    normalizedSeasonId != null ? seasons.find((s) => s.id === normalizedSeasonId) : undefined;
  const sections = selectedSeason?.sections || [];
  const hasMultiSections = sections.length > 1;
  const hasUnknownSavedSeason = normalizedSeasonId != null && !selectedSeason;

  return (
    <div className="md-field">
      <div className="md-row-between" style={{ gap: 8 }}>
        <span className="md-field-label">{label}</span>
        <button
          type="button"
          className="md-btn text sm"
          style={{ height: 24, padding: "0 8px", fontSize: 11.5 }}
          disabled={loading}
          onClick={onRefresh}
          title="从已登录的 B 站创作中心拉取最新合集列表"
        >
          <Icon name="refresh" size={13} className={loading ? "md-spin" : undefined} />
          {loading ? "拉取中..." : "刷新合集"}
        </button>
      </div>

      <div className="md-row" style={{ flexWrap: "wrap", gap: 8 }}>
        <select
          className="md-select"
          style={{ flex: 1, minWidth: 180 }}
          value={normalizedSeasonId ?? ""}
          onChange={(e) => {
            const nextSid = e.target.value ? Number(e.target.value) : null;
            onChange(nextSid, null);
          }}
        >
          <option value="">{emptyLabel}</option>
          {hasUnknownSavedSeason && (
            <option value={normalizedSeasonId}>合集 #{normalizedSeasonId}（待同步）</option>
          )}
          {seasons.map((s) => (
            <option key={s.id} value={s.id}>
              {s.title}
              {s.ep_count > 0 ? ` (${s.ep_count} 集)` : ""}
            </option>
          ))}
        </select>

        {hasMultiSections && (
          <select
            className="md-select"
            style={{ width: 170 }}
            value={sectionId ?? ""}
            onChange={(e) => {
              const nextSec = e.target.value ? Number(e.target.value) : null;
              onChange(normalizedSeasonId, nextSec);
            }}
            title="选择该合集内的具体小节"
          >
            <option value="">默认小节（{sections[0]?.title || "正片"}）</option>
            {sections.map((sec) => (
              <option key={sec.id} value={sec.id}>
                {sec.title}
                {sec.ep_count > 0 ? ` (${sec.ep_count})` : ""}
              </option>
            ))}
          </select>
        )}

        {actionSlot}
      </div>

      {error ? (
        <span className="md-card-subtitle" style={{ color: "var(--md-sys-color-error)" }}>
          {error}
        </span>
      ) : !configured ? (
        <span className="md-card-subtitle">登录 B 站账号后可自动拉取你的合集列表</span>
      ) : !loading && seasons.length === 0 ? (
        <span className="md-card-subtitle">
          当前账号暂无合集；在 B 站创作中心创建合集后点「刷新合集」即可选择
        </span>
      ) : null}
    </div>
  );
};
