"""yt-dlp download wrapper incorporating YouTube 4-gate anti-SABR support."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from ..system.process import hidden_subprocess_kwargs, terminate_process_tree
from ..system.proxy import ytdlp_proxy_args
from .yt_cookies import isolated_youtube_cookies_copy, replace_cookies_arg

_PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_FORMAT_INTERMEDIATE_RE = re.compile(r"^source\.f[A-Za-z0-9_-]+\.", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(r"^(\d+(?:\.\d+)?)([KMGkmg]?)$")
_SOURCE_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts")
_SOURCE_THUMB_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
_BLOCKED_YTDLP_VALUE_FLAGS = {
    "--exec",
    "--exec-before-download",
    "-o",
    "--output",
    "--paths",
    "-P",
    "--config-location",
    "--config-locations",
    "--plugin-dirs",
    "--batch-file",
    "-a",
    "--print-to-file",
    "--download-archive",
}
_BLOCKED_YTDLP_BOOL_FLAGS = {
    "-s",
    "--simulate",
    "--skip-download",
    "--dump-json",
    "--dump-single-json",
}
_BLOCKED_ATTACHED_SHORT_PREFIXES = ("-o", "-P", "-a")


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def sanitize_ytdlp_extra_args(raw: str) -> list[str]:
    """Parse user-supplied extra yt-dlp flags safely while preserving Windows backslashes."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        # Use posix=False so Windows paths like `D:\yt\cache` keep backslashes intact,
        # then unwrap one layer of matching outer quotes per token.
        raw_tokens = shlex.split(text, posix=False)
    except ValueError as exc:
        raise ValueError(f"自定义 yt-dlp 参数引号不匹配：{exc}") from exc
    tokens = [_strip_outer_quotes(tok) for tok in raw_tokens]
    cleaned: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        flag = tok.split("=", 1)[0].strip()
        if flag in _BLOCKED_YTDLP_VALUE_FLAGS:
            if "=" not in tok:
                skip_next = True
            continue
        if flag in _BLOCKED_YTDLP_BOOL_FLAGS:
            continue
        if len(flag) > 2 and flag[:2] in _BLOCKED_ATTACHED_SHORT_PREFIXES:
            continue
        cleaned.append(tok)
    return cleaned


def normalize_rate_limit(raw: str) -> str:
    """Validate and normalize yt-dlp `--limit-rate` value (e.g. '5M', '800K', '' = unlimited)."""
    val = (raw or "").strip().replace(" ", "")
    if not val:
        return ""
    # Strip optional trailing '/s' or 'B/s'
    val = re.sub(r"[bB]?/[sS]$", "", val)
    m = _RATE_LIMIT_RE.match(val)
    if not m or float(m.group(1)) <= 0:
        raise ValueError("下载限速格式无效，请填写大于 0 的速率如 5M、10M、800K 或留空不限")
    return val.upper()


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
    max_height: int = 1080  # 0 = unlimited
    max_fps: int = 0  # 0 = unlimited, e.g. 30 / 60
    codec_preference: str = "auto"  # auto | compact | h264 | vp9 | av1
    audio_quality: str = "best"  # best | 128k
    max_filesize_mb: int = 0  # 0 = unlimited; auto-steps down format to stay under cap
    concurrent_fragments: int = 4  # 1..16
    limit_rate: str = ""  # e.g. "5M", "10M", "" = unlimited
    extra_args: str = ""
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
        max_h = max(0, int(self.config.max_height or 0))
        max_fps = max(0, int(self.config.max_fps or 0))
        max_mb = max(0, int(self.config.max_filesize_mb or 0))
        codec_pref = (self.config.codec_preference or "auto").strip().lower()
        audio_q = (self.config.audio_quality or "best").strip().lower()
        fragments = max(1, min(16, int(self.config.concurrent_fragments or 4)))

        video_filters: list[str] = []
        if max_h > 0:
            video_filters.append(f"[height<={max_h}]")
        if max_fps > 0:
            video_filters.append(f"[fps<={max_fps}]")
        vf = "".join(video_filters)
        af = "ba[abr<=140]/ba" if audio_q == "128k" else "ba"

        if max_mb > 0:
            # Reserve ~15% for audio when picking video stream under the target filesize cap,
            # with graceful fallback to filesize_approx and smallest available stream.
            v_mb = max(1, min(max_mb, int(round(max_mb * 0.85))))
            fmt_expr = (
                f"bv*{vf}[filesize<={v_mb}M]+{af}"
                f"/bv*{vf}[filesize_approx<={v_mb}M]+{af}"
                f"/b{vf}[filesize<={max_mb}M]"
                f"/b{vf}[filesize_approx<={max_mb}M]"
                f"/wv*{vf}+{af}/b"
            )
        else:
            fmt_expr = f"bv*{vf}+{af}/b{vf}/bv*+ba/b" if (vf or audio_q == "128k") else "bv*+ba/b"

        sort_parts: list[str] = []
        if max_h > 0:
            sort_parts.append(f"res:{max_h}")
        elif codec_pref == "compact":
            sort_parts.append("res")
        if max_fps > 0:
            sort_parts.append(f"fps:{max_fps}")
        if codec_pref == "compact":
            # Prefer compact video codecs (AV1/VP9) and lower video bitrate (+vbr)
            # without downgrading resolution or audio-only bitrate (ba).
            sort_parts.extend(["vcodec:av01,vp9", "+vbr"])
        elif codec_pref == "h264":
            sort_parts.append("vcodec:h264")
        elif codec_pref == "vp9":
            sort_parts.append("vcodec:vp9")
        elif codec_pref == "av1":
            sort_parts.append("vcodec:av01")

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
            fmt_expr,
        ]
        if sort_parts:
            cmd.extend(["-S", ",".join(sort_parts)])
        cmd.extend(["-N", str(fragments)])
        rate = normalize_rate_limit(self.config.limit_rate)
        if rate:
            cmd.extend(["--limit-rate", rate])
        cmd.extend(["-o", output_template])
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

        if self.config.extra_args:
            cmd.extend(sanitize_ytdlp_extra_args(self.config.extra_args))

        cmd.append(url)
        return cmd, env, four_gates_ready

    @staticmethod
    def _purge_part_files(work_dir: Path) -> None:
        if not work_dir.is_dir():
            return
        for entry in work_dir.iterdir():
            if not entry.is_file():
                continue
            low = entry.name.lower()
            if ".part" in low or low.endswith(".ytdl") or low.startswith("source.temp."):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass

    def _run_download_once(
        self,
        cmd: list[str],
        env: dict[str, str],
        work_dir: Path,
        *,
        on_progress: Callable[[float, str], None] | None,
        cancel_event: threading.Event | None,
        pause_event: threading.Event | None,
    ) -> tuple[int, list[str], str]:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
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
        returncode = -1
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
                try:
                    returncode = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    returncode = -1
            watcher.join(timeout=2.0)

        return returncode, lines, str(watch_state["timeout_reason"])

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
        _cleanup_partial_merge_output(work_dir)
        max_sec = max(0, int(self.config.timeout_sec))
        stall_sec = max(0, int(self.config.stall_timeout_sec))

        with isolated_youtube_cookies_copy(self.config.cookies_file) as isolated_cookies:
            cmd, env, four_gates = self.build_command(url, work_dir)
            if isolated_cookies:
                cmd = replace_cookies_arg(cmd, isolated_cookies)

            returncode, lines, reason = self._run_download_once(
                cmd,
                env,
                work_dir,
                on_progress=on_progress,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )

            # Retry once cleanly if `--continue` hits HTTP 416 Range Not Satisfiable due to a stale `.part` file
            if (
                returncode != 0
                and not reason
                and not (cancel_event is not None and cancel_event.is_set())
                and not (pause_event is not None and pause_event.is_set())
            ):
                tail_low = "\n".join(lines[-20:]).lower()
                if "http error 416" in tail_low or "requested range not satisfiable" in tail_low:
                    self._purge_part_files(work_dir)
                    _cleanup_partial_merge_output(work_dir)
                    returncode, lines, reason = self._run_download_once(
                        cmd,
                        env,
                        work_dir,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                        pause_event=pause_event,
                    )

        if cancel_event is not None and cancel_event.is_set():
            _cleanup_partial_merge_output(work_dir)
            raise DownloadCancelledError("视频下载已由用户取消")
        if pause_event is not None and pause_event.is_set():
            _cleanup_partial_merge_output(work_dir)
            raise DownloadPausedError("视频下载已暂停")
        if reason == "stall" and returncode != 0:
            _cleanup_partial_merge_output(work_dir)
            raise TimeoutError(f"yt-dlp 连续 {max(1, stall_sec // 60)} 分钟无进度输出，已判定下载卡死超时")
        if reason == "total" and returncode != 0:
            _cleanup_partial_merge_output(work_dir)
            raise TimeoutError(f"yt-dlp 下载总耗时超过上限（{max(1, max_sec // 60)} 分钟）")
        if returncode != 0:
            _cleanup_partial_merge_output(work_dir)
            tail = "\n".join(lines[-15:])
            raise RuntimeError(f"yt-dlp failed (exit {returncode}):\n{tail}")

        video_path: Path | None = None
        for ext in _SOURCE_VIDEO_SUFFIXES:
            cand = work_dir / f"source{ext}"
            if cand.is_file() and cand.stat().st_size > 0:
                video_path = cand
                break
        if video_path is None:
            media = [
                p
                for p in sorted(work_dir.glob("source.*"))
                if p.is_file()
                and p.stem == "source"
                and p.suffix.lower() in _SOURCE_VIDEO_SUFFIXES
                and p.stat().st_size > 0
            ]
            if not media:
                raise FileNotFoundError(f"Downloaded video file not found in {work_dir}")
            video_path = media[0]

        info_json = work_dir / "source.info.json"
        thumb: Path | None = None
        for ext in _SOURCE_THUMB_SUFFIXES:
            cand_t = work_dir / f"source{ext}"
            if cand_t.is_file() and cand_t.stat().st_size > 0:
                thumb = cand_t
                break

        return DownloadResult(
            video_path=video_path,
            info_json_path=info_json if info_json.is_file() else None,
            thumbnail_path=thumb,
            used_four_gates=four_gates,
        )
