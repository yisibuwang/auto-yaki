"""yt-dlp download wrapper incorporating YouTube 4-gate anti-SABR support."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from ..system.process import hidden_subprocess_kwargs, terminate_process_tree
from ..system.proxy import ytdlp_proxy_args

_PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_FORMAT_INTERMEDIATE_RE = re.compile(r"^source\.f[A-Za-z0-9_-]+\.", re.IGNORECASE)


class DownloadCancelledError(RuntimeError):
    """Raised when an active yt-dlp download is cancelled by the user or app shutdown."""


class DownloadPausedError(RuntimeError):
    """Raised when an active yt-dlp download is paused by the user."""


def _cleanup_partial_merge_output(work_dir: Path) -> None:
    """Remove incomplete temp/merge outputs while preserving `.part`/`.ytdl`/`source.f*` for `--continue`."""
    if not work_dir.is_dir():
        return
    has_format_intermediate = False
    for entry in work_dir.iterdir():
        if not entry.is_file():
            continue
        name_low = entry.name.lower()
        if name_low.startswith("source.temp."):
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if _FORMAT_INTERMEDIATE_RE.match(entry.name):
            has_format_intermediate = True
    if has_format_intermediate:
        for merged_name in ("source.mp4", "source.mkv", "source.webm"):
            target = work_dir / merged_name
            if target.is_file():
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass


class DownloadConfig(BaseModel):
    yt_dlp_bin: str = "yt-dlp"
    ffmpeg_bin: str = ""
    proxy: str = ""
    cookies_file: str = ""
    pot_server_home: str = ""
    pot_plugin_dir: str = ""
    node_bin: str = ""
    max_height: int = 1080
    concurrent_fragments: int = 4
    timeout_sec: int = 14400  # 0 = unlimited total duration (default 4h)
    stall_timeout_sec: int = 900  # 0 = disable stall check (default 15m without output)


class DownloadResult(BaseModel):
    video_path: Path
    info_json_path: Path | None = None
    thumbnail_path: Path | None = None
    used_four_gates: bool = False


class YouTubeDownloader:
    """Downloads video, thumbnail, and info.json into an isolated work directory."""

    def __init__(self, config: DownloadConfig) -> None:
        self.config = config

    def _has_four_gates(self) -> tuple[bool, str]:
        """Check whether YouTube's 4 gates are all satisfied (cookies + PO token + Node + mweb,default)."""
        has_cookies = bool(self.config.cookies_file and Path(self.config.cookies_file).is_file())
        has_pot = bool(
            self.config.pot_server_home
            and (Path(self.config.pot_server_home) / "build" / "generate_once.js").is_file()
        )
        node_exec = self.config.node_bin or shutil.which("node") or ""
        has_node = bool(node_exec and Path(node_exec).is_file())
        return (has_cookies and has_pot and has_node), node_exec

    def build_command(self, url: str, work_dir: Path) -> tuple[list[str], dict[str, str], bool]:
        output_template = str(work_dir / "source.%(ext)s")
        cmd = [
            self.config.yt_dlp_bin,
            "--no-playlist",
            "--newline",
            "--continue",
            "--write-info-json",
            "--write-thumbnail",
            "--convert-thumbnails",
            "jpg",
            "--merge-output-format",
            "mp4",
            "-f",
            "bv*+ba/b",
            "-S",
            f"res:{self.config.max_height}",
            "-N",
            str(self.config.concurrent_fragments),
            "-o",
            output_template,
        ]
        cmd.extend(ytdlp_proxy_args(self.config.proxy))
        if self.config.ffmpeg_bin and Path(self.config.ffmpeg_bin).is_file():
            cmd.extend(["--ffmpeg-location", str(Path(self.config.ffmpeg_bin).parent)])

        env = dict(os.environ)
        has_cookies = bool(self.config.cookies_file and Path(self.config.cookies_file).is_file())
        four_gates_ready, node_exec = self._has_four_gates()

        # Always apply configured YouTube cookies and Node.js runtime even without bgutil PO token
        if has_cookies:
            cmd.extend(["--cookies", self.config.cookies_file])
        if node_exec and Path(node_exec).is_file():
            cmd.extend(["--js-runtimes", f"node:{node_exec}"])

        if four_gates_ready:
            cmd.extend(["--remote-components", "ejs:github"])
            cmd.extend(
                [
                    "--extractor-args",
                    f"youtube:player_client=mweb,default;youtubepot-bgutilscript:server_home={self.config.pot_server_home}",
                ]
            )
            if self.config.pot_plugin_dir:
                existing_pp = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = (
                    f"{self.config.pot_plugin_dir}{os.pathsep}{existing_pp}"
                    if existing_pp
                    else self.config.pot_plugin_dir
                )

        cmd.append(url)
        return cmd, env, four_gates_ready

    def download(
        self,
        url: str,
        work_dir: Path,
        *,
        on_progress: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> DownloadResult:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("视频下载已由用户取消")
        if pause_event is not None and pause_event.is_set():
            raise DownloadPausedError("视频下载已暂停")
        work_dir.mkdir(parents=True, exist_ok=True)
        cmd, env, four_gates = self.build_command(url, work_dir)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **hidden_subprocess_kwargs(),
        )
        started_mono = time.monotonic()
        max_sec = max(0, int(self.config.timeout_sec))
        stall_sec = max(0, int(self.config.stall_timeout_sec))
        deadline = (started_mono + max(60, max_sec)) if max_sec > 0 else None
        watch_lock = threading.Lock()
        watch_state: dict[str, Any] = {"last_activity": started_mono, "timeout_reason": ""}
        stop_watch = threading.Event()
        term_lock = threading.Lock()

        def _stop_proc(timeout_sec: float = 3.0) -> None:
            with term_lock:
                terminate_process_tree(proc, timeout_sec=timeout_sec)

        def _watch() -> None:
            while proc.poll() is None and not stop_watch.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    _stop_proc()
                    return
                if pause_event is not None and pause_event.is_set():
                    _stop_proc()
                    return
                now_m = time.monotonic()
                with watch_lock:
                    idle = now_m - float(watch_state["last_activity"])
                if stall_sec > 0 and idle > stall_sec:
                    with watch_lock:
                        watch_state["timeout_reason"] = "stall"
                    _stop_proc()
                    return
                if deadline is not None and now_m > deadline:
                    with watch_lock:
                        watch_state["timeout_reason"] = "total"
                    _stop_proc()
                    return
                stop_watch.wait(0.1)

        watcher = threading.Thread(target=_watch, name="ytdlp-watch", daemon=True)
        watcher.start()

        lines: list[str] = []
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                if (cancel_event is not None and cancel_event.is_set()) or (
                    pause_event is not None and pause_event.is_set()
                ):
                    _stop_proc()
                    break
                with watch_lock:
                    watch_state["last_activity"] = time.monotonic()
                line = raw_line.rstrip()
                lines.append(line)
                if len(lines) > 200:
                    lines = lines[-200:]
                if on_progress is not None:
                    match = _PROGRESS_RE.search(line)
                    if match:
                        on_progress(float(match.group(1)), line)
        finally:
            stop_watch.set()
            if (cancel_event is not None and cancel_event.is_set()) or (
                pause_event is not None and pause_event.is_set()
            ):
                _stop_proc()
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                returncode = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _stop_proc(timeout_sec=1.0)
                returncode = proc.wait(timeout=5)
            watcher.join(timeout=2.0)

        if cancel_event is not None and cancel_event.is_set():
            _cleanup_partial_merge_output(work_dir)
            raise DownloadCancelledError("视频下载已由用户取消")
        if pause_event is not None and pause_event.is_set():
            _cleanup_partial_merge_output(work_dir)
            raise DownloadPausedError("视频下载已暂停")
        reason = str(watch_state["timeout_reason"])
        if reason == "stall" and returncode != 0:
            raise TimeoutError(f"yt-dlp 连续 {max(1, stall_sec // 60)} 分钟无进度输出，已判定下载卡死超时")
        if reason == "total" and returncode != 0:
            raise TimeoutError(f"yt-dlp 下载总耗时超过上限（{max(1, max_sec // 60)} 分钟）")
        if returncode != 0:
            tail = "\n".join(lines[-15:])
            raise RuntimeError(f"yt-dlp failed (exit {returncode}):\n{tail}")

        video_path = work_dir / "source.mp4"
        if not video_path.is_file():
            candidates = sorted(work_dir.glob("source.*"))
            media = [p for p in candidates if p.suffix.lower() in {".mp4", ".mkv", ".webm"}]
            if not media:
                raise FileNotFoundError(f"Downloaded video file not found in {work_dir}")
            video_path = media[0]

        info_json = work_dir / "source.info.json"
        thumb = work_dir / "source.jpg"
        if not thumb.is_file():
            thumbs = [p for p in work_dir.glob("source.*") if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
            thumb = thumbs[0] if thumbs else None  # type: ignore[assignment]

        return DownloadResult(
            video_path=video_path,
            info_json_path=info_json if info_json.is_file() else None,
            thumbnail_path=thumb if thumb and thumb.is_file() else None,
            used_four_gates=four_gates,
        )
