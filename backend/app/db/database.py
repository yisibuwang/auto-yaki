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
    max_auto_duration_sec INTEGER NOT NULL DEFAULT 2700,
    long_video_policy TEXT NOT NULL DEFAULT 'subtitle_only',
    allow_repost_confirmed INTEGER NOT NULL DEFAULT 0,
    keep_forever INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(platform, channel_id)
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
    desc_orig TEXT NOT NULL DEFAULT '',
    desc_zh TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    duration_sec INTEGER NOT NULL DEFAULT 0,
    live_status TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'DISCOVERED',
    work_dir TEXT NOT NULL DEFAULT '',
    nonoka_video_id TEXT NOT NULL DEFAULT '',
    bvid TEXT NOT NULL DEFAULT '',
    keep_forever INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT NOT NULL DEFAULT '',
    error_msg TEXT NOT NULL DEFAULT '',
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
