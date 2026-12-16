"""biliup-rs upload wrapper enforcing repost compliance and review buffers."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from ..db.models import PublishMode
from ..system.process import hidden_subprocess_kwargs

_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")


class UploadRequest(BaseModel):
    video_path: Path
    cover_path: Path | None = None
    title: str = Field(min_length=1, max_length=80)
    desc: str = Field(default="", max_length=2000)
    source_url: str = Field(min_length=1)
    tid: int = Field(default=21)
    tags: list[str] = Field(default_factory=lambda: ["VTuber", "AI熟肉"])
    publish_mode: PublishMode = PublishMode.PRIVATE
    delay_hours: int = Field(default=8, ge=4, le=48)
    line: str = Field(default="")  # optional biliup line override e.g. bda2 / ws

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("source_url must be a valid HTTP(S) URL for repost compliance")
        return value


class UploadResult(BaseModel):
    bvid: str = ""
    stdout_tail: str = ""
    command: list[str] = Field(default_factory=list)
    dry_run: bool = False


class BiliupUploader:
    """Wraps biliup-rs CLI with mandatory copyright=2 (repost) and source attribution."""

    def __init__(self, biliup_bin: str = "biliup", cookies_path: Path | None = None) -> None:
        self.biliup_bin = biliup_bin
        self.cookies_path = cookies_path

    def is_available(self) -> bool:
        return bool(shutil.which(self.biliup_bin) or Path(self.biliup_bin).is_file())

    def has_cookies(self) -> bool:
        return bool(self.cookies_path and self.cookies_path.is_file())

    def build_command(self, req: UploadRequest, *, now_ts: int | None = None) -> list[str]:
        cmd = [self.biliup_bin]
        if self.cookies_path is not None:
            cmd.extend(["-u", str(self.cookies_path)])
        cmd.append("upload")
        if req.line:
            cmd.extend(["--line", req.line])

        # Mandatory compliance: copyright=2 (repost) + original source URL
        cmd.extend(["--copyright", "2"])
        cmd.extend(["--source", req.source_url])
        cmd.extend(["--tid", str(req.tid)])
        cmd.extend(["--title", req.title])
        if req.desc:
            cmd.extend(["--desc", req.desc])
        if req.tags:
            cmd.extend(["--tag", ",".join(req.tags[:12])])
        if req.cover_path is not None and req.cover_path.is_file():
            cmd.extend(["--cover", str(req.cover_path)])

        if req.publish_mode == PublishMode.SCHEDULED:
            base = now_ts if now_ts is not None else int(time.time())
            dtime = base + req.delay_hours * 3600
            cmd.extend(["--dtime", str(dtime)])
        else:
            # Private / self-only buffer mode where supported via biliup open_elec / delay;
            # biliup-rs supports `--extra-fields '{"is_only_self": 1}'` for self-only visibility.
            cmd.extend(["--extra-fields", '{"is_only_self":1}'])

        cmd.append(str(req.video_path))
        return cmd

    def upload(self, req: UploadRequest, *, dry_run: bool = False, timeout_sec: int = 3600) -> UploadResult:
        cmd = self.build_command(req)
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry_run", command=cmd, dry_run=True)

        if not self.is_available():
            raise FileNotFoundError(f"biliup executable not found: {self.biliup_bin}")
        if not req.video_path.is_file():
            raise FileNotFoundError(f"Video file not found: {req.video_path}")

        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        output = (completed.stdout or "") + "\n" + (completed.stderr or "")
        if completed.returncode != 0:
            raise RuntimeError(f"biliup upload failed (exit {completed.returncode}):\n{output[-2000:]}")

        match = _BVID_RE.search(output)
        return UploadResult(
            bvid=match.group(1) if match else "",
            stdout_tail=output[-1000:].strip(),
            command=cmd,
            dry_run=False,
        )
