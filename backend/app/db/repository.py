"""Data access repository for vtubers, videos, task runs, and settings."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .database import Database
from .models import (
    DEFAULT_DESC_TEMPLATE,
    DEFAULT_TITLE_TEMPLATE,
    PublishMode,
    PublishTemplateCreate,
    PublishTemplateRecord,
    PublishTemplateUpdate,
    SubtitlePresetCreate,
    SubtitlePresetRecord,
    SubtitlePresetUpdate,
    TaskRunRecord,
    VideoRecord,
    VideoStatus,
    VoiceprintRecord,
    VtuberCreate,
    VtuberRecord,
    VtuberUpdate,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._ensure_default_publish_template()
        self._ensure_default_subtitle_preset()

    def _ensure_default_publish_template(self) -> None:
        with self.db.read() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM publish_templates").fetchone()[0]
        if cnt == 0:
            self.create_publish_template(
                PublishTemplateCreate(
                    name="标准 AI 熟肉搬运模板",
                    title_prefix="【AI熟肉】",
                    title_template=DEFAULT_TITLE_TEMPLATE,
                    desc_template=DEFAULT_DESC_TEMPLATE,
                    bili_tid=21,
                    bili_tags=["VTuber", "AI熟肉"],
                    publish_mode=PublishMode.PRIVATE,
                    delay_hours=8,
                    is_default=True,
                )
            )

    def _ensure_default_subtitle_preset(self) -> None:
        with self.db.read() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM subtitle_presets").fetchone()[0]
        if cnt == 0:
            from ..pipeline.ass_colorizer import default_ja_lane, default_zh_lane

            self.create_subtitle_preset(
                SubtitlePresetCreate(
                    name="默认双语字幕",
                    style={
                        "zh": default_zh_lane().model_dump(),
                        "ja": default_ja_lane().model_dump(),
                    },
                    is_default=True,
                )
            )

    # ------------------------------------------------------------------
    # VTubers
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_vtuber(row: Any) -> VtuberRecord:
        keys = set(row.keys())
        return VtuberRecord(
            id=row["id"],
            name=row["name"],
            channel_id=row["channel_id"],
            channel_url=row["channel_url"],
            platform=row["platform"],
            primary_color=row["primary_color"],
            secondary_color=row["secondary_color"],
            knowledge_subject=row["knowledge_subject"],
            badge_text=row["badge_text"],
            bili_tid=row["bili_tid"],
            bili_tags=json.loads(row["bili_tags_json"] or "[]") or [],
            bili_season_id=row["bili_season_id"] if "bili_season_id" in keys else None,
            bili_section_id=row["bili_section_id"] if "bili_section_id" in keys else None,
            max_auto_duration_sec=row["max_auto_duration_sec"],
            min_auto_duration_sec=int(row["min_auto_duration_sec"]) if "min_auto_duration_sec" in keys else 0,
            skip_shorts=bool(row["skip_shorts"]) if "skip_shorts" in keys else False,
            title_include_keywords=row["title_include_keywords"] if "title_include_keywords" in keys else "",
            title_exclude_keywords=row["title_exclude_keywords"] if "title_exclude_keywords" in keys else "",
            long_video_policy=row["long_video_policy"],
            allow_repost_confirmed=bool(row["allow_repost_confirmed"]),
            keep_forever=bool(row["keep_forever"]),
            enabled=bool(row["enabled"]),
            publish_template_id=row["publish_template_id"],
            avatar_url=row["avatar_url"] if "avatar_url" in keys else "",
            auto_upload=bool(row["auto_upload"]) if "auto_upload" in keys else False,
            aliases=row["aliases"] if "aliases" in keys else "",
            last_poll_at=row["last_poll_at"] if "last_poll_at" in keys else "",
            last_poll_status=row["last_poll_status"] if "last_poll_status" in keys else "",
            last_poll_error=row["last_poll_error"] if "last_poll_error" in keys else "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_vtuber(self, data: VtuberCreate) -> VtuberRecord:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO vtubers (
                    name, channel_id, channel_url, platform, primary_color, secondary_color,
                    knowledge_subject, badge_text, bili_tid, bili_tags_json,
                    bili_season_id, bili_section_id,
                    max_auto_duration_sec, min_auto_duration_sec, skip_shorts,
                    title_include_keywords, title_exclude_keywords,
                    long_video_policy, allow_repost_confirmed,
                    keep_forever, enabled, publish_template_id, avatar_url, auto_upload,
                    aliases, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.name,
                    data.channel_id,
                    data.channel_url,
                    data.platform,
                    data.primary_color,
                    data.secondary_color,
                    data.knowledge_subject,
                    data.badge_text,
                    data.bili_tid,
                    json.dumps(data.bili_tags, ensure_ascii=False),
                    data.bili_season_id,
                    data.bili_section_id,
                    data.max_auto_duration_sec,
                    data.min_auto_duration_sec,
                    int(data.skip_shorts),
                    data.title_include_keywords,
                    data.title_exclude_keywords,
                    data.long_video_policy,
                    int(data.allow_repost_confirmed),
                    int(data.keep_forever),
                    int(data.enabled),
                    data.publish_template_id,
                    data.avatar_url,
                    int(data.auto_upload),
                    data.aliases,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM vtubers WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_vtuber(row)

    def list_vtubers(self, enabled_only: bool = False) -> list[VtuberRecord]:
        sql = "SELECT * FROM vtubers"
        params: tuple[Any, ...] = ()
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self.db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_vtuber(r) for r in rows]

    def get_vtuber(self, vtuber_id: int) -> VtuberRecord | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM vtubers WHERE id = ?", (vtuber_id,)).fetchone()
        return self._row_to_vtuber(row) if row else None

    def update_vtuber(self, vtuber_id: int, patch: VtuberUpdate) -> VtuberRecord | None:
        fields = patch.model_dump(exclude_unset=True)
        if not fields:
            return self.get_vtuber(vtuber_id)
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if value is None and key not in {"publish_template_id", "bili_season_id", "bili_section_id"}:
                continue
            if key == "bili_tags":
                assignments.append("bili_tags_json = ?")
                values.append(json.dumps(value, ensure_ascii=False))
            elif key in {"allow_repost_confirmed", "keep_forever", "enabled", "auto_upload", "skip_shorts"}:
                assignments.append(f"{key} = ?")
                values.append(int(bool(value)))
            else:
                assignments.append(f"{key} = ?")
                values.append(value)
        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(vtuber_id)
        with self.db.transaction() as conn:
            cur_row = conn.execute(
                "SELECT min_auto_duration_sec, max_auto_duration_sec FROM vtubers WHERE id = ?",
                (vtuber_id,),
            ).fetchone()
            if cur_row is None:
                return None
            eff_min = int(
                fields["min_auto_duration_sec"]
                if fields.get("min_auto_duration_sec") is not None
                else cur_row["min_auto_duration_sec"]
            )
            eff_max = int(
                fields["max_auto_duration_sec"]
                if fields.get("max_auto_duration_sec") is not None
                else cur_row["max_auto_duration_sec"]
            )
            if eff_min > 0 and eff_min > eff_max:
                raise ValueError("最短自动收录时长（秒）不能大于自动压制时长上限（秒）")
            conn.execute(f"UPDATE vtubers SET {', '.join(assignments)} WHERE id = ?", tuple(values))
            row = conn.execute("SELECT * FROM vtubers WHERE id = ?", (vtuber_id,)).fetchone()
        return self._row_to_vtuber(row) if row else None

    def update_vtuber_poll_health(self, vtuber_id: int, *, status: str, error: str = "") -> None:
        """Record per-channel YouTube polling health without bumping user-facing updated_at."""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE vtubers
                SET last_poll_at = ?, last_poll_status = ?, last_poll_error = ?
                WHERE id = ?
                """,
                (now, status.strip()[:32], (error or "").strip()[:400], vtuber_id),
            )

    def delete_vtuber(self, vtuber_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM vtubers WHERE id = ?", (vtuber_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Videos (platform + video_id deduplication)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_video(row: Any) -> VideoRecord:
        keys = set(row.keys())
        raw_tags_json = str(row["bili_tags_json"] or "") if "bili_tags_json" in keys else ""
        parsed_tags: list[str] | None = None
        if raw_tags_json.strip():
            try:
                loaded = json.loads(raw_tags_json)
                if isinstance(loaded, list):
                    parsed_tags = [str(x) for x in loaded]
            except json.JSONDecodeError:
                parsed_tags = None
        raw_collab_json = str(row["collab_vtuber_ids_json"] or "") if "collab_vtuber_ids_json" in keys else ""
        parsed_collab: list[int] | None = None
        if raw_collab_json.strip():
            try:
                loaded_collab = json.loads(raw_collab_json)
                if isinstance(loaded_collab, list):
                    parsed_collab = [int(x) for x in loaded_collab if str(x).isdigit() or isinstance(x, int)]
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed_collab = None
        raw_pub_mode = str(row["publish_mode"] or "").strip() if "publish_mode" in keys else ""
        parsed_pub_mode: PublishMode | None = None
        if raw_pub_mode:
            try:
                parsed_pub_mode = PublishMode(raw_pub_mode)
            except ValueError:
                parsed_pub_mode = None
        return VideoRecord(
            id=row["id"],
            platform=row["platform"],
            video_id=row["video_id"],
            vtuber_id=row["vtuber_id"],
            title_orig=row["title_orig"],
            title_zh=row["title_zh"],
            title_zh_raw=row["title_zh_raw"] if "title_zh_raw" in keys else "",
            desc_orig=row["desc_orig"],
            desc_zh=row["desc_zh"],
            summary_zh_raw=row["summary_zh_raw"] if "summary_zh_raw" in keys else "",
            publish_template_id=row["publish_template_id"] if "publish_template_id" in keys else None,
            bili_tid=row["bili_tid"] if "bili_tid" in keys else None,
            bili_tags=parsed_tags,
            bili_season_id=row["bili_season_id"] if "bili_season_id" in keys else None,
            bili_section_id=row["bili_section_id"] if "bili_section_id" in keys else None,
            collab_vtuber_ids=parsed_collab,
            publish_mode=parsed_pub_mode,
            delay_hours=row["delay_hours"] if "delay_hours" in keys else None,
            source_url=row["source_url"],
            published_at=row["published_at"],
            duration_sec=row["duration_sec"],
            live_status=row["live_status"],
            status=VideoStatus(row["status"]),
            work_dir=row["work_dir"],
            nonoka_video_id=row["nonoka_video_id"],
            nonoka_task_id=row["nonoka_task_id"] if "nonoka_task_id" in keys else "",
            nonoka_task_sig=row["nonoka_task_sig"] if "nonoka_task_sig" in keys else "",
            bvid=row["bvid"],
            keep_forever=bool(row["keep_forever"]),
            priority=int(row["priority"]) if "priority" in keys else 0,
            cooldown_until=row["cooldown_until"],
            retry_count=int(row["retry_count"]) if "retry_count" in keys else 0,
            next_retry_at=row["next_retry_at"] if "next_retry_at" in keys else "",
            error_msg=row["error_msg"],
            timeline_comment_status=row["timeline_comment_status"] if "timeline_comment_status" in keys else "",
            timeline_comment_rpid=row["timeline_comment_rpid"] if "timeline_comment_rpid" in keys else "",
            timeline_comment_reply_rpid=row["timeline_comment_reply_rpid"] if "timeline_comment_reply_rpid" in keys else "",
            timeline_comment_error=row["timeline_comment_error"] if "timeline_comment_error" in keys else "",
            timeline_chapters_status=row["timeline_chapters_status"] if "timeline_chapters_status" in keys else "",
            timeline_chapters_error=row["timeline_chapters_error"] if "timeline_chapters_error" in keys else "",
            timeline_queued_at=row["timeline_queued_at"] if "timeline_queued_at" in keys else "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_video_by_external_id(self, platform: str, video_id: str) -> VideoRecord | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM videos WHERE platform = ? AND video_id = ?",
                (platform, video_id),
            ).fetchone()
        return self._row_to_video(row) if row else None

    def get_video(self, row_id: int) -> VideoRecord | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_video(row) if row else None

    def upsert_discovered_video(
        self,
        *,
        platform: str,
        video_id: str,
        source_url: str,
        vtuber_id: int | None,
        title_orig: str = "",
        desc_orig: str = "",
        published_at: str = "",
        duration_sec: int = 0,
        live_status: str = "",
        status: VideoStatus = VideoStatus.DISCOVERED,
        cooldown_until: str = "",
        keep_forever: bool = False,
        error_msg: str = "",
    ) -> tuple[VideoRecord, bool]:
        """Insert a video if not already tracked; returns (record, created)."""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            existing_row = conn.execute(
                "SELECT * FROM videos WHERE platform = ? AND video_id = ?",
                (platform, video_id),
            ).fetchone()
            if existing_row is not None:
                return self._row_to_video(existing_row), False
            cur = conn.execute(
                """
                INSERT INTO videos (
                    platform, video_id, vtuber_id, title_orig, desc_orig, source_url,
                    published_at, duration_sec, live_status, status, cooldown_until,
                    keep_forever, error_msg, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    video_id,
                    vtuber_id,
                    title_orig,
                    desc_orig,
                    source_url,
                    published_at,
                    duration_sec,
                    live_status,
                    status.value,
                    cooldown_until,
                    int(keep_forever),
                    error_msg,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_video(row), True

    def list_videos(self, status: VideoStatus | None = None, limit: int = 500) -> list[VideoRecord]:
        sql = "SELECT * FROM videos"
        params: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status.value)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.db.read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_video(r) for r in rows]

    def next_queued_video(self, statuses: tuple[VideoStatus, ...]) -> VideoRecord | None:
        placeholders = ",".join("?" for _ in statuses)
        with self.db.read() as conn:
            row = conn.execute(
                f"SELECT * FROM videos WHERE status IN ({placeholders}) ORDER BY priority DESC, id ASC LIMIT 1",
                tuple(s.value for s in statuses),
            ).fetchone()
        return self._row_to_video(row) if row else None

    def set_video_priority(self, row_id: int, *, pinned: bool = True) -> VideoRecord | None:
        """Promote a queued video ahead of other queued tasks (`pinned=True`) or clear its boost."""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM videos WHERE id = ?", (row_id,)).fetchone()
            if exists is None:
                return None
            if pinned:
                max_row = conn.execute("SELECT COALESCE(MAX(priority), 0) AS mp FROM videos").fetchone()
                next_prio = int(max_row["mp"] or 0) + 1
            else:
                next_prio = 0
            conn.execute(
                "UPDATE videos SET priority = ?, updated_at = ? WHERE id = ?",
                (next_prio, now, row_id),
            )
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_video(row) if row else None

    def promote_ready_cooldowns(self, now_iso: str | None = None) -> int:
        now = now_iso or utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE videos
                SET status = ?, updated_at = ?
                WHERE status = ? AND cooldown_until != '' AND cooldown_until <= ?
                """,
                (VideoStatus.QUEUED_DOWNLOAD.value, now, VideoStatus.WAITING_COOLDOWN.value, now),
            )
            return cur.rowcount

    def list_ready_retries(self, now_iso: str | None = None) -> list[VideoRecord]:
        now = now_iso or utc_now_iso()
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM videos
                WHERE status = ? AND next_retry_at != '' AND next_retry_at <= ?
                ORDER BY id ASC
                """,
                (VideoStatus.FAILED.value, now),
            ).fetchall()
        return [self._row_to_video(r) for r in rows]

    def update_video(self, row_id: int, **fields: Any) -> VideoRecord | None:
        if not fields:
            return self.get_video(row_id)
        allowed = {
            "vtuber_id",
            "title_orig",
            "title_zh",
            "title_zh_raw",
            "desc_orig",
            "desc_zh",
            "summary_zh_raw",
            "publish_template_id",
            "bili_tid",
            "bili_tags",
            "bili_season_id",
            "bili_section_id",
            "collab_vtuber_ids",
            "publish_mode",
            "delay_hours",
            "published_at",
            "duration_sec",
            "live_status",
            "status",
            "work_dir",
            "nonoka_video_id",
            "nonoka_task_id",
            "nonoka_task_sig",
            "bvid",
            "keep_forever",
            "priority",
            "cooldown_until",
            "retry_count",
            "next_retry_at",
            "error_msg",
            "timeline_comment_status",
            "timeline_comment_rpid",
            "timeline_comment_reply_rpid",
            "timeline_comment_error",
            "timeline_chapters_status",
            "timeline_chapters_error",
            "timeline_queued_at",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Unsupported video field: {key}")
            if key == "status" and isinstance(value, VideoStatus):
                value = value.value
            elif key == "keep_forever":
                value = int(bool(value))
            elif key == "bili_tags":
                assignments.append("bili_tags_json = ?")
                values.append("" if value is None else json.dumps(list(value), ensure_ascii=False))
                continue
            elif key == "collab_vtuber_ids":
                assignments.append("collab_vtuber_ids_json = ?")
                if value is None:
                    values.append("")
                else:
                    dedup: list[int] = []
                    for item in value:
                        iv = int(item)
                        if iv > 0 and iv not in dedup:
                            dedup.append(iv)
                    values.append(json.dumps(dedup))
                continue
            elif key == "publish_mode":
                assignments.append("publish_mode = ?")
                if value is None or value == "":
                    values.append("")
                elif isinstance(value, PublishMode):
                    values.append(value.value)
                else:
                    values.append(str(value))
                continue
            assignments.append(f"{key} = ?")
            values.append(value)
        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(row_id)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE videos SET {', '.join(assignments)} WHERE id = ?", tuple(values))
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_video(row) if row else None

    def list_pending_timeline_videos(self, limit: int = 20) -> list[VideoRecord]:
        """List uploaded videos waiting for delayed Bilibili timeline comment or chapter publishing."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM videos
                WHERE status = ?
                  AND bvid != ''
                  AND (timeline_comment_status IN ('pending', 'posted') OR timeline_chapters_status = 'pending')
                ORDER BY id ASC
                LIMIT ?
                """,
                (VideoStatus.UPLOADED.value, max(1, int(limit))),
            ).fetchall()
        return [self._row_to_video(r) for r in rows]

    def delete_video(self, row_id: int) -> bool:
        """Delete a video record and its associated task run history."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM task_runs WHERE video_row_id = ?", (row_id,))
            cur = conn.execute("DELETE FROM videos WHERE id = ?", (row_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Task Runs
    # ------------------------------------------------------------------
    def create_task_run(self, video_row_id: int, stage: str, log_path: str = "") -> TaskRunRecord:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO task_runs (video_row_id, stage, status, progress_pct, started_at, log_path)
                VALUES (?, ?, 'running', 0.0, ?, ?)
                """,
                (video_row_id, stage, now, log_path),
            )
            row = conn.execute("SELECT * FROM task_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return TaskRunRecord(**dict(row))

    def set_task_run_nonoka_id(self, run_id: int, nonoka_task_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE task_runs SET nonoka_task_id = ? WHERE id = ?",
                (nonoka_task_id, run_id),
            )

    def finish_task_run(
        self,
        run_id: int,
        *,
        status: str,
        progress_pct: float = 100.0,
        nonoka_task_id: str | None = None,
        error_detail: str = "",
    ) -> None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if nonoka_task_id is not None:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET status = ?, progress_pct = ?, nonoka_task_id = ?, finished_at = ?, error_detail = ?
                    WHERE id = ?
                    """,
                    (status, progress_pct, nonoka_task_id, now, error_detail, run_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET status = ?, progress_pct = ?, finished_at = ?, error_detail = ?
                    WHERE id = ?
                    """,
                    (status, progress_pct, now, error_detail, run_id),
                )

    def list_task_runs(self, video_row_id: int) -> list[TaskRunRecord]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM task_runs WHERE video_row_id = ? ORDER BY id DESC",
                (video_row_id,),
            ).fetchall()
        return [TaskRunRecord(**dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # App Settings (Key-Value JSON)
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.db.read() as conn:
            row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return json.loads(row["value_json"])

    def set_setting(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        encoded = json.dumps(value, ensure_ascii=False)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, encoded, now),
            )

    def get_all_settings(self) -> dict[str, Any]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings ORDER BY key ASC").fetchall()
        return {r["key"]: json.loads(r["value_json"]) for r in rows}

    # ------------------------------------------------------------------
    # Voiceprints (256-dim WeSpeaker ResNet34 float32 BLOBs)
    # ------------------------------------------------------------------
    def create_voiceprint(
        self,
        *,
        vtuber_id: int,
        sample_path: str,
        embedding_blob: bytes,
        model_version: str = "wespeaker-resnet34",
    ) -> VoiceprintRecord:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO voiceprints (vtuber_id, sample_path, embedding_blob, model_version, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (vtuber_id, sample_path, embedding_blob, model_version, now),
            )
            row = conn.execute("SELECT * FROM voiceprints WHERE id = ?", (cur.lastrowid,)).fetchone()
        return VoiceprintRecord(
            id=row["id"],
            vtuber_id=row["vtuber_id"],
            sample_path=row["sample_path"],
            model_version=row["model_version"],
            dim=len(row["embedding_blob"]) // 4,
            created_at=row["created_at"],
        )

    def list_voiceprints(self, vtuber_id: int | None = None) -> list[VoiceprintRecord]:
        sql = "SELECT id, vtuber_id, sample_path, length(embedding_blob) AS blob_len, model_version, created_at FROM voiceprints"
        params: tuple[Any, ...] = ()
        if vtuber_id is not None:
            sql += " WHERE vtuber_id = ?"
            params = (vtuber_id,)
        sql += " ORDER BY id DESC"
        with self.db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            VoiceprintRecord(
                id=r["id"],
                vtuber_id=r["vtuber_id"],
                sample_path=r["sample_path"],
                model_version=r["model_version"],
                dim=int(r["blob_len"] or 0) // 4,
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def get_voiceprint(self, voiceprint_id: int) -> VoiceprintRecord | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, vtuber_id, sample_path, length(embedding_blob) AS blob_len, model_version, created_at "
                "FROM voiceprints WHERE id = ?",
                (voiceprint_id,),
            ).fetchone()
        if row is None:
            return None
        return VoiceprintRecord(
            id=row["id"],
            vtuber_id=row["vtuber_id"],
            sample_path=row["sample_path"],
            model_version=row["model_version"],
            dim=int(row["blob_len"] or 0) // 4,
            created_at=row["created_at"],
        )

    def delete_voiceprint(self, voiceprint_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM voiceprints WHERE id = ?", (voiceprint_id,))
            return cur.rowcount > 0

    def load_voiceprint_rows(self) -> list[dict[str, Any]]:
        """Load voiceprint BLOBs joined with VTuber names, aliases & primary colors."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT vp.vtuber_id, v.name AS vtuber_name, v.aliases AS vtuber_aliases,
                       v.primary_color, vp.embedding_blob
                FROM voiceprints vp
                JOIN vtubers v ON v.id = vp.vtuber_id
                ORDER BY vp.id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Bilibili Publish Templates
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_template(row: Any) -> PublishTemplateRecord:
        keys = set(row.keys())
        raw_tl = str(row["timeline_override_json"] or "") if "timeline_override_json" in keys else ""
        parsed_tl: dict[str, Any] | None = None
        if raw_tl.strip():
            try:
                loaded_tl = json.loads(raw_tl)
                if isinstance(loaded_tl, dict):
                    parsed_tl = loaded_tl
            except json.JSONDecodeError:
                parsed_tl = None
        return PublishTemplateRecord(
            id=row["id"],
            name=row["name"],
            title_prefix=row["title_prefix"],
            title_template=row["title_template"] if "title_template" in keys else DEFAULT_TITLE_TEMPLATE,
            desc_template=row["desc_template"],
            bili_tid=row["bili_tid"],
            bili_tags=json.loads(row["bili_tags_json"] or "[]") or [],
            bili_season_id=row["bili_season_id"] if "bili_season_id" in keys else None,
            bili_section_id=row["bili_section_id"] if "bili_section_id" in keys else None,
            publish_mode=PublishMode(row["publish_mode"]),
            delay_hours=row["delay_hours"],
            is_default=bool(row["is_default"]),
            timeline_override=parsed_tl,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_publish_template(self, data: PublishTemplateCreate) -> PublishTemplateRecord:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if data.is_default:
                conn.execute("UPDATE publish_templates SET is_default = 0")
            cur = conn.execute(
                """
                INSERT INTO publish_templates (
                    name, title_prefix, title_template, desc_template, bili_tid, bili_tags_json,
                    bili_season_id, bili_section_id,
                    publish_mode, delay_hours, is_default, timeline_override_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.name,
                    data.title_prefix,
                    data.title_template,
                    data.desc_template,
                    data.bili_tid,
                    json.dumps(data.bili_tags, ensure_ascii=False),
                    data.bili_season_id,
                    data.bili_section_id,
                    data.publish_mode.value,
                    data.delay_hours,
                    int(data.is_default),
                    json.dumps(data.timeline_override, ensure_ascii=False) if data.timeline_override is not None else "",
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM publish_templates WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_template(row)

    def list_publish_templates(self) -> list[PublishTemplateRecord]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM publish_templates ORDER BY is_default DESC, id ASC").fetchall()
        return [self._row_to_template(r) for r in rows]

    def get_publish_template(self, template_id: int) -> PublishTemplateRecord | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM publish_templates WHERE id = ?", (template_id,)).fetchone()
        return self._row_to_template(row) if row else None

    def get_default_publish_template(self) -> PublishTemplateRecord | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM publish_templates ORDER BY is_default DESC, id ASC LIMIT 1").fetchone()
        return self._row_to_template(row) if row else None

    def update_publish_template(self, template_id: int, patch: PublishTemplateUpdate) -> PublishTemplateRecord | None:
        allowed_keys = {
            "name",
            "title_prefix",
            "title_template",
            "desc_template",
            "bili_tid",
            "bili_tags",
            "bili_season_id",
            "bili_section_id",
            "publish_mode",
            "delay_hours",
            "is_default",
            "timeline_override",
        }
        raw_fields = patch.model_dump(exclude_unset=True)
        fields = {
            k: v
            for k, v in raw_fields.items()
            if k in allowed_keys
            and (v is not None or k in {"bili_season_id", "bili_section_id", "timeline_override"})
        }
        if not fields:
            return self.get_publish_template(template_id)
        assignments: list[str] = []
        values: list[Any] = []
        with self.db.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM publish_templates WHERE id = ?", (template_id,)).fetchone()
            if exists is None:
                return None
            if fields.get("is_default"):
                conn.execute("UPDATE publish_templates SET is_default = 0")
            for key, value in fields.items():
                if key == "bili_tags":
                    assignments.append("bili_tags_json = ?")
                    values.append(json.dumps(value, ensure_ascii=False))
                elif key == "publish_mode":
                    assignments.append("publish_mode = ?")
                    values.append(value.value if isinstance(value, PublishMode) else str(value))
                elif key == "is_default":
                    assignments.append("is_default = ?")
                    values.append(int(bool(value)))
                elif key == "timeline_override":
                    assignments.append("timeline_override_json = ?")
                    values.append("" if value is None else json.dumps(value, ensure_ascii=False))
                else:
                    assignments.append(f"{key} = ?")
                    values.append(value)
            assignments.append("updated_at = ?")
            values.append(utc_now_iso())
            values.append(template_id)
            conn.execute(f"UPDATE publish_templates SET {', '.join(assignments)} WHERE id = ?", tuple(values))
            row = conn.execute("SELECT * FROM publish_templates WHERE id = ?", (template_id,)).fetchone()
        return self._row_to_template(row) if row else None

    def delete_publish_template(self, template_id: int) -> bool:
        with self.db.transaction() as conn:
            conn.execute("UPDATE vtubers SET publish_template_id = NULL WHERE publish_template_id = ?", (template_id,))
            conn.execute("UPDATE videos SET publish_template_id = NULL WHERE publish_template_id = ?", (template_id,))
            cur = conn.execute("DELETE FROM publish_templates WHERE id = ?", (template_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Subtitle Style Presets
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_subtitle_preset(row: Any) -> SubtitlePresetRecord:
        return SubtitlePresetRecord(
            id=row["id"],
            name=row["name"],
            style=json.loads(row["style_json"] or "{}"),
            is_default=bool(row["is_default"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_subtitle_presets(self) -> list[SubtitlePresetRecord]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM subtitle_presets ORDER BY is_default DESC, id ASC").fetchall()
        return [self._row_to_subtitle_preset(r) for r in rows]

    def get_subtitle_preset(self, preset_id: int) -> SubtitlePresetRecord | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM subtitle_presets WHERE id = ?", (preset_id,)).fetchone()
        return self._row_to_subtitle_preset(row) if row else None

    def create_subtitle_preset(self, data: SubtitlePresetCreate) -> SubtitlePresetRecord:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if data.is_default:
                conn.execute("UPDATE subtitle_presets SET is_default = 0")
            cur = conn.execute(
                """
                INSERT INTO subtitle_presets (name, style_json, is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (data.name, json.dumps(data.style, ensure_ascii=False), int(data.is_default), now, now),
            )
            row = conn.execute("SELECT * FROM subtitle_presets WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_subtitle_preset(row)

    def update_subtitle_preset(self, preset_id: int, patch: SubtitlePresetUpdate) -> SubtitlePresetRecord | None:
        fields = patch.model_dump(exclude_none=True)
        if not fields:
            return self.get_subtitle_preset(preset_id)
        assignments: list[str] = []
        values: list[Any] = []
        with self.db.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM subtitle_presets WHERE id = ?", (preset_id,)).fetchone()
            if exists is None:
                return None
            if fields.get("is_default"):
                conn.execute("UPDATE subtitle_presets SET is_default = 0")
            for key, value in fields.items():
                if key == "style":
                    assignments.append("style_json = ?")
                    values.append(json.dumps(value, ensure_ascii=False))
                elif key == "is_default":
                    assignments.append("is_default = ?")
                    values.append(int(bool(value)))
                elif key == "timeline_override":
                    assignments.append("timeline_override_json = ?")
                    values.append("" if value is None else json.dumps(value, ensure_ascii=False))
                else:
                    assignments.append(f"{key} = ?")
                    values.append(value)
            assignments.append("updated_at = ?")
            values.append(utc_now_iso())
            values.append(preset_id)
            conn.execute(f"UPDATE subtitle_presets SET {', '.join(assignments)} WHERE id = ?", tuple(values))
            row = conn.execute("SELECT * FROM subtitle_presets WHERE id = ?", (preset_id,)).fetchone()
        return self._row_to_subtitle_preset(row) if row else None

    def delete_subtitle_preset(self, preset_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM subtitle_presets WHERE id = ?", (preset_id,))
            return cur.rowcount > 0
