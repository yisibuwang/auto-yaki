"""Application paths and environment configuration."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from pydantic import BaseModel, Field


def default_data_dir() -> Path:
    env_dir = os.environ.get("AUTO_YAKI_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return (Path(sys.executable).resolve().parent / "data").resolve()
    return (Path(__file__).resolve().parents[2] / "data").resolve()


class AppConfig(BaseModel):
    """Runtime filesystem layout and server bind settings."""

    host: str = Field(default="127.0.0.1")
    port: int = Field(default=18920)
    data_dir: Path = Field(default_factory=default_data_dir)
    poll_interval_minutes: int = Field(default=15, ge=1)
    post_stream_cooldown_minutes: int = Field(default=20, ge=0)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "auto_yaki.db"

    @property
    def videos_dir(self) -> Path:
        return self.data_dir / "videos"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def cookies_dir(self) -> Path:
        return self.data_dir / "cookies"

    @property
    def voiceprints_dir(self) -> Path:
        return self.data_dir / "voiceprints"

    @property
    def tools_dir(self) -> Path:
        return self.data_dir / "tools"

    @property
    def avatars_dir(self) -> Path:
        return self.data_dir / "avatars"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.videos_dir,
            self.logs_dir,
            self.cookies_dir,
            self.voiceprints_dir,
            self.tools_dir,
            self.avatars_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
