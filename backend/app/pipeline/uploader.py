"""biliup-rs upload wrapper enforcing repost compliance and review buffers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, Field, field_validator

from ..db.models import PublishMode
from ..system.process import hidden_subprocess_kwargs, terminate_process_tree

_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_BYTES_RATIO_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(KiB|MiB|GiB|KB|MB|GB|B)\s*/\s*(\d+(?:\.\d+)?)\s*(KiB|MiB|GiB|KB|MB|GB|B)",
    re.IGNORECASE,
)
_SPEED_RE = re.compile(r"(\d+(?:\.\d+)?\s*(?:KiB|MiB|GiB|KB|MB|GB|B)/s)", re.IGNORECASE)
_UNIT_MULT = {
    "b": 1.0,
    "kb": 1000.0,
    "mb": 1000.0**2,
    "gb": 1000.0**3,
    "kib": 1024.0,
    "mib": 1024.0**2,
    "gib": 1024.0**3,
}


class UploadCancelledError(RuntimeError):
    """Raised when an active Bilibili upload is cancelled by the user."""


def parse_biliup_progress(raw_line: str, file_size_bytes: int = 0) -> tuple[float | None, str]:
    """Extract upload percentage and clean status detail from a biliup-rs console/progress line."""
    clean = _ANSI_RE.sub("", raw_line or "").strip()
    if not clean:
        return None, ""

    pct: float | None = None
    m_ratio = _BYTES_RATIO_RE.search(clean)
    if m_ratio:
        try:
            done = float(m_ratio.group(1)) * _UNIT_MULT.get(m_ratio.group(2).lower(), 1.0)
            total = float(m_ratio.group(3)) * _UNIT_MULT.get(m_ratio.group(4).lower(), 1.0)
            if total > 0:
                pct = max(0.0, min(99.9, (done / total) * 100.0))
        except ValueError:
            pct = None

    if pct is None:
        m_pct = _PCT_RE.search(clean)
        if m_pct:
            try:
                pct = max(0.0, min(99.9, float(m_pct.group(1))))
            except ValueError:
                pct = None

    m_speed = _SPEED_RE.search(clean)
    if m_ratio:
        ratio_txt = f"{m_ratio.group(1)} {m_ratio.group(2)} / {m_ratio.group(3)} {m_ratio.group(4)}"
        speed_txt = f" · {m_speed.group(1)}" if m_speed else ""
        return pct, f"{ratio_txt}{speed_txt}"
    if pct is not None:
        speed_txt = f" · {m_speed.group(1)}" if m_speed else ""
        return pct, f"上传中 {pct:.1f}%{speed_txt}"
    if "投稿成功" in clean or _BVID_RE.search(clean):
        return 99.9, clean[:180]
    if file_size_bytes > 0 and any(k in clean.lower() for k in ("upload", "chunk", "preupload", "line", "上传")):
        return None, clean[:180]
    return None, clean[:180]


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
    limit: int = Field(default=3, ge=1, le=12)

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("B 站强制转载投稿需要有效的 http(s) 原视频链接（本地测试视频请在导入时填写模拟链接）")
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
        if req.limit and req.limit != 3:
            cmd.extend(["--limit", str(req.limit)])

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
        elif req.publish_mode == PublishMode.PRIVATE:
            # Private / self-only buffer mode where supported via biliup open_elec / delay;
            # biliup-rs supports `--extra-fields '{"is_only_self": 1}'` for self-only visibility.
            cmd.extend(["--extra-fields", '{"is_only_self":1}'])
        # PublishMode.PUBLIC: omit both --dtime and is_only_self so Bilibili publishes immediately.

        cmd.append(str(req.video_path))
        return cmd

    def upload(
        self,
        req: UploadRequest,
        *,
        dry_run: bool = False,
        timeout_sec: int = 21600,
        on_progress: Callable[[float, str], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> UploadResult:
        cmd = self.build_command(req)
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry_run", command=cmd, dry_run=True)

        if not self.is_available():
            raise FileNotFoundError(f"biliup executable not found: {self.biliup_bin}")
        if not req.video_path.is_file():
            raise FileNotFoundError(f"Video file not found: {req.video_path}")

        file_size = req.video_path.stat().st_size
        file_gb = file_size / (1024**3)
        if on_progress is not None:
            on_progress(1.0, f"正在连接 B 站上传线路（文件 {file_gb:.2f} GB）...")

        child_env = dict(os.environ)
        child_env.setdefault("RUST_LOG", "info")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=child_env,
            **hidden_subprocess_kwargs(),
        )
        assert proc.stdout is not None

        collected: list[str] = []
        state_lock = threading.Lock()
        started_mono = time.monotonic()
        max_sec = max(0, int(timeout_sec))
        progress_state = {"pct": 1.0, "last_emit": started_mono}
        deadline = (started_mono + max(60, max_sec)) if max_sec > 0 else None

        def _watch_cancel_and_timeout() -> None:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    terminate_process_tree(proc)
                    return
                now_m = time.monotonic()
                if deadline is not None and now_m > deadline:
                    terminate_process_tree(proc)
                    return
                if on_progress is not None:
                    emit_hb = False
                    cur_pct = 1.0
                    with state_lock:
                        if now_m - progress_state["last_emit"] >= 10.0:
                            progress_state["last_emit"] = now_m
                            cur_pct = progress_state["pct"]
                            emit_hb = True
                    if emit_hb:
                        elapsed_s = int(now_m - started_mono)
                        mm, ss = divmod(elapsed_s, 60)
                        on_progress(
                            cur_pct,
                            f"biliup 正在后台分片传输（已耗时 {mm:02d}:{ss:02d} · 文件 {file_gb:.2f} GB）",
                        )
                time.sleep(0.35)

        watcher = threading.Thread(target=_watch_cancel_and_timeout, name="biliup-watch", daemon=True)
        watcher.start()

        buf = bytearray()
        try:
            while True:
                chunk = proc.stdout.read(256)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx_r = buf.find(b"\r")
                    idx_n = buf.find(b"\n")
                    split_at = -1
                    if idx_r != -1 and idx_n != -1:
                        split_at = min(idx_r, idx_n)
                    elif idx_r != -1:
                        split_at = idx_r
                    elif idx_n != -1:
                        split_at = idx_n
                    if split_at == -1:
                        break
                    raw_seg = bytes(buf[:split_at])
                    del buf[: split_at + 1]
                    text = raw_seg.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    clean_text = _ANSI_RE.sub("", text).strip()
                    if not clean_text:
                        continue
                    collected.append(clean_text)
                    if len(collected) > 200:
                        collected = collected[-200:]
                    pct, detail = parse_biliup_progress(clean_text, file_size_bytes=file_size)
                    now_ts = time.monotonic()
                    if pct is not None:
                        should_emit = False
                        with state_lock:
                            progress_state["pct"] = max(progress_state["pct"], pct)
                            cur_pct = progress_state["pct"]
                            if now_ts - progress_state["last_emit"] >= 0.8 or pct >= 99.0:
                                progress_state["last_emit"] = now_ts
                                should_emit = True
                        if on_progress is not None and should_emit:
                            on_progress(cur_pct, detail)
                    elif on_log is not None and detail:
                        on_log(detail)
                        should_emit = False
                        with state_lock:
                            cur_pct = progress_state["pct"]
                            if now_ts - progress_state["last_emit"] >= 3.0:
                                progress_state["last_emit"] = now_ts
                                should_emit = True
                        if on_progress is not None and should_emit:
                            on_progress(cur_pct, detail)

            if buf:
                tail_text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                if tail_text:
                    collected.append(tail_text)
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                terminate_process_tree(proc, timeout_sec=1.0)
                rc = proc.wait(timeout=5)

        if cancel_event is not None and cancel_event.is_set():
            raise UploadCancelledError("投稿上传已由用户取消")
        if deadline is not None and time.monotonic() > deadline and rc != 0:
            raise TimeoutError(f"biliup 投稿上传超时（超过 {max(1, max_sec // 60)} 分钟）")

        output = "\n".join(collected)
        if rc != 0:
            raise RuntimeError(f"biliup upload failed (exit {rc}):\n{output[-2000:]}")

        match = _BVID_RE.search(output)
        if on_progress is not None:
            on_progress(100.0, f"投稿成功{f'：{match.group(1)}' if match else ''}")
        return UploadResult(
            bvid=match.group(1) if match else "",
            stdout_tail=output[-1000:].strip(),
            command=cmd,
            dry_run=False,
        )
