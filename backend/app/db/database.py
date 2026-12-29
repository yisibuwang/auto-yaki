"""SQLite connection manager and schema initialization."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS vtubers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    channel_url TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'youtube',
    primary_color TEXT NOT NULL DEFAULT '#FF7EB6',
    secondary_color TEXT NOT NULL DEFAULT '#E0E0E0',
    knowledge_subject TEXT NOT NULL DEFAULT '',
    badge_text TEXT NOT NULL DEFAULT 'AI熟肉',
    bili_tid INTEGER NOT NULL DEFAULT 21,
    bili_tags_json TEXT NOT NULL DEFAULT '["VTuber","AI熟肉"]',
    bili_season_id INTEGER,
    bili_section_id INTEGER,
    max_auto_duration_sec INTEGER NOT NULL DEFAULT 2700,
    min_auto_duration_sec INTEGER NOT NULL DEFAULT 0,
    skip_shorts INTEGER NOT NULL DEFAULT 0,
    title_include_keywords TEXT NOT NULL DEFAULT '',
    title_exclude_keywords TEXT NOT NULL DEFAULT '',
    long_video_policy TEXT NOT NULL DEFAULT 'subtitle_only',
    allow_repost_confirmed INTEGER NOT NULL DEFAULT 0,
    keep_forever INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    publish_template_id INTEGER,
    avatar_url TEXT NOT NULL DEFAULT '',
    auto_upload INTEGER NOT NULL DEFAULT 0,
    aliases TEXT NOT NULL DEFAULT '',
    last_poll_at TEXT NOT NULL DEFAULT '',
    last_poll_status TEXT NOT NULL DEFAULT '',
    last_poll_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(platform, channel_id)
);

CREATE TABLE IF NOT EXISTS publish_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    title_prefix TEXT NOT NULL DEFAULT '【AI熟肉】',
    title_template TEXT NOT NULL DEFAULT '{prefix}{vtuber_name}｜{title_zh}',
    desc_template TEXT NOT NULL DEFAULT '',
    bili_tid INTEGER NOT NULL DEFAULT 21,
    bili_tags_json TEXT NOT NULL DEFAULT '["VTuber","AI熟肉"]',
    bili_season_id INTEGER,
    bili_section_id INTEGER,
    publish_mode TEXT NOT NULL DEFAULT 'private',
    delay_hours INTEGER NOT NULL DEFAULT 8,
    is_default INTEGER NOT NULL DEFAULT 0,
    timeline_override_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subtitle_presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    style_json TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voiceprints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vtuber_id INTEGER NOT NULL,
    sample_path TEXT NOT NULL,
    embedding_blob BLOB NOT NULL,
    model_version TEXT NOT NULL DEFAULT 'wespeaker-resnet34',
    created_at TEXT NOT NULL,
    FOREIGN KEY(vtuber_id) REFERENCES vtubers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    video_id TEXT NOT NULL,
    vtuber_id INTEGER,
    title_orig TEXT NOT NULL DEFAULT '',
    title_zh TEXT NOT NULL DEFAULT '',
    title_zh_raw TEXT NOT NULL DEFAULT '',
    desc_orig TEXT NOT NULL DEFAULT '',
    desc_zh TEXT NOT NULL DEFAULT '',
    summary_zh_raw TEXT NOT NULL DEFAULT '',
    publish_template_id INTEGER,
    bili_tid INTEGER,
    bili_tags_json TEXT NOT NULL DEFAULT '',
    bili_season_id INTEGER,
    bili_section_id INTEGER,
    collab_vtuber_ids_json TEXT NOT NULL DEFAULT '',
    publish_mode TEXT NOT NULL DEFAULT '',
    delay_hours INTEGER,
    source_url TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    duration_sec INTEGER NOT NULL DEFAULT 0,
    live_status TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'DISCOVERED',
    work_dir TEXT NOT NULL DEFAULT '',
    nonoka_video_id TEXT NOT NULL DEFAULT '',
    nonoka_task_id TEXT NOT NULL DEFAULT '',
    nonoka_task_sig TEXT NOT NULL DEFAULT '',
    bvid TEXT NOT NULL DEFAULT '',
    keep_forever INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT NOT NULL DEFAULT '',
    error_msg TEXT NOT NULL DEFAULT '',
    timeline_comment_status TEXT NOT NULL DEFAULT '',
    timeline_comment_rpid TEXT NOT NULL DEFAULT '',
    timeline_comment_reply_rpid TEXT NOT NULL DEFAULT '',
    timeline_comment_error TEXT NOT NULL DEFAULT '',
    timeline_chapters_status TEXT NOT NULL DEFAULT '',
    timeline_chapters_error TEXT NOT NULL DEFAULT '',
    timeline_queued_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(platform, video_id),
    FOREIGN KEY(vtuber_id) REFERENCES vtubers(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);
CREATE INDEX IF NOT EXISTS idx_videos_vtuber ON videos(vtuber_id);

CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_row_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    progress_pct REAL NOT NULL DEFAULT 0.0,
    nonoka_task_id TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(video_row_id) REFERENCES videos(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_task_runs_video ON task_runs(video_row_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class Database:
    """Thread-safe SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe migrations for existing databases
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(vtubers)").fetchall()}
            if "publish_template_id" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN publish_template_id INTEGER")
            if "avatar_url" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN avatar_url TEXT NOT NULL DEFAULT ''")
            if "auto_upload" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN auto_upload INTEGER NOT NULL DEFAULT 0")
            if "bili_season_id" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN bili_season_id INTEGER")
            if "bili_section_id" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN bili_section_id INTEGER")
            if "aliases" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN aliases TEXT NOT NULL DEFAULT ''")
            if "last_poll_at" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN last_poll_at TEXT NOT NULL DEFAULT ''")
            if "last_poll_status" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN last_poll_status TEXT NOT NULL DEFAULT ''")
            if "last_poll_error" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN last_poll_error TEXT NOT NULL DEFAULT ''")
            if "min_auto_duration_sec" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN min_auto_duration_sec INTEGER NOT NULL DEFAULT 0")
            if "skip_shorts" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN skip_shorts INTEGER NOT NULL DEFAULT 0")
            if "title_include_keywords" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN title_include_keywords TEXT NOT NULL DEFAULT ''")
            if "title_exclude_keywords" not in cols:
                conn.execute("ALTER TABLE vtubers ADD COLUMN title_exclude_keywords TEXT NOT NULL DEFAULT ''")
            tpl_cols = {row["name"] for row in conn.execute("PRAGMA table_info(publish_templates)").fetchall()}
            if "title_template" not in tpl_cols:
                conn.execute(
                    "ALTER TABLE publish_templates ADD COLUMN title_template TEXT NOT NULL DEFAULT '{prefix}{vtuber_name}｜{title_zh}'"
                )
            if "bili_season_id" not in tpl_cols:
                conn.execute("ALTER TABLE publish_templates ADD COLUMN bili_season_id INTEGER")
            if "bili_section_id" not in tpl_cols:
                conn.execute("ALTER TABLE publish_templates ADD COLUMN bili_section_id INTEGER")
            if "timeline_override_json" not in tpl_cols:
                conn.execute("ALTER TABLE publish_templates ADD COLUMN timeline_override_json TEXT NOT NULL DEFAULT ''")
            vid_cols = {row["name"] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
            if "nonoka_task_id" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN nonoka_task_id TEXT NOT NULL DEFAULT ''")
            if "nonoka_task_sig" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN nonoka_task_sig TEXT NOT NULL DEFAULT ''")
            if "retry_count" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            if "next_retry_at" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN next_retry_at TEXT NOT NULL DEFAULT ''")
            if "title_zh_raw" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN title_zh_raw TEXT NOT NULL DEFAULT ''")
            if "summary_zh_raw" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN summary_zh_raw TEXT NOT NULL DEFAULT ''")
            if "publish_template_id" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN publish_template_id INTEGER")
            if "bili_tid" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN bili_tid INTEGER")
            if "bili_tags_json" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN bili_tags_json TEXT NOT NULL DEFAULT ''")
            if "publish_mode" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN publish_mode TEXT NOT NULL DEFAULT ''")
            if "delay_hours" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN delay_hours INTEGER")
            if "bili_season_id" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN bili_season_id INTEGER")
            if "bili_section_id" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN bili_section_id INTEGER")
            if "collab_vtuber_ids_json" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN collab_vtuber_ids_json TEXT NOT NULL DEFAULT ''")
            if "priority" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
            if "timeline_comment_status" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_comment_status TEXT NOT NULL DEFAULT ''")
            if "timeline_comment_rpid" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_comment_rpid TEXT NOT NULL DEFAULT ''")
            if "timeline_comment_reply_rpid" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_comment_reply_rpid TEXT NOT NULL DEFAULT ''")
            if "timeline_comment_error" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_comment_error TEXT NOT NULL DEFAULT ''")
            if "timeline_chapters_status" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_chapters_status TEXT NOT NULL DEFAULT ''")
            if "timeline_chapters_error" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_chapters_error TEXT NOT NULL DEFAULT ''")
            if "timeline_queued_at" not in vid_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN timeline_queued_at TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
