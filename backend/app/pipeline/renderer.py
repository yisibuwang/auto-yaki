"""Headless FFmpeg hard-subtitle renderer with NVENC -> libx264 automatic fallback."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from ..system.process import hidden_subprocess_kwargs

_TIME_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})")


class RenderCancelledError(RuntimeError):
    """Raised when an active FFmpeg render is cancelled by the user or app shutdown."""


def escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a Windows/POSIX path for FFmpeg's libass `ass=` filter option."""
    raw = str(path.resolve()).replace("\\", "/")
    raw = raw.replace(":", r"\:")
    raw = raw.replace("'", r"\'")
    raw = raw.replace("[", r"\[").replace("]", r"\]")
    return raw


def _nvenc_preset(x264_preset: str) -> str:
    mapping = {
        "ultrafast": "p1",
        "superfast": "p1",
        "veryfast": "p2",
        "faster": "p3",
        "fast": "p4",
        "medium": "p5",
        "slow": "p6",
        "slower": "p7",
        "veryslow": "p7",
    }
    return mapping.get(x264_preset, "p5")


class RenderConfig(BaseModel):
    ffmpeg_bin: str = "ffmpeg"
    prefer_nvenc: bool = True
    crf: int = 21
    preset: str = "medium"
    audio_bitrate: str = "192k"
    scale_height: int = 0  # 0 = original height
    max_bitrate_kbps: int = 0  # 0 = uncapped VBR/CRF
    timeout_sec: int = 21600  # 0 = unlimited total duration (default 6h)
    stall_timeout_sec: int = 900  # 0 = disable stall check (default 15m without output)


def parse_audio_bitrate_kbps(raw: str) -> float:
    text = (raw or "192k").strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([km]?)", text)
    if not m:
        return 192.0
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "m":
        return val * 1000.0
    if unit == "k":
        return val
    return val / 1000.0 if val > 2000 else val


def estimate_output_size(
    *,
    duration_sec: float,
    source_height: int = 1080,
    scale_height: int = 0,
    fps: float = 30.0,
    crf: int = 21,
    prefer_nvenc: bool = True,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    max_bitrate_kbps: int = 0,
    complexity: str = "medium",
    source_size_bytes: int = 0,
) -> dict[str, object]:
    """Estimate hard-subtitled MP4 output size & bitrate under FFmpeg NVENC/libx264."""
    dur = max(1.0, float(duration_sec or 0))
    src_h = max(240, min(4320, int(source_height or 1080)))
    eff_h = min(src_h, int(scale_height)) if scale_height and int(scale_height) > 0 else src_h
    eff_fps = max(15.0, min(120.0, float(fps or 30.0)))
    eff_crf = max(12, min(36, int(crf or 21)))

    # Empirical 1080p@30fps CRF/CQ=21 baseline (NVENC VBR runs higher than x264 at same CQ)
    base_kbps = 4500.0 if prefer_nvenc else 3200.0
    res_factor = (eff_h / 1080.0) ** 1.55
    fps_factor = (eff_fps / 30.0) ** 0.45
    crf_factor = 2.0 ** ((21.0 - eff_crf) / 6.0)
    complexity_map = {"low": 0.62, "medium": 1.0, "high": 1.65}
    comp_factor = complexity_map.get((complexity or "medium").lower(), 1.0)
    preset_map = {
        "ultrafast": 1.25,
        "superfast": 1.20,
        "veryfast": 1.15,
        "faster": 1.10,
        "fast": 1.06,
        "medium": 1.0,
        "slow": 0.90,
        "slower": 0.86,
        "veryslow": 0.82,
    }
    preset_factor = preset_map.get((preset or "medium").lower(), 1.0)

    video_kbps = max(250.0, base_kbps * res_factor * fps_factor * crf_factor * comp_factor * preset_factor)
    if max_bitrate_kbps and int(max_bitrate_kbps) > 0:
        cap = float(int(max_bitrate_kbps))
        video_kbps = min(video_kbps, cap * 0.92)

    audio_kbps = max(48.0, min(512.0, parse_audio_bitrate_kbps(audio_bitrate)))
    total_kbps = video_kbps + audio_kbps
    # Include ~1.5% MP4 container mux overhead
    estimated_bytes = int(round((total_kbps * 1000.0 / 8.0) * dur * 1.015))
    min_bytes = int(round(estimated_bytes * 0.72))
    max_bytes = int(round(estimated_bytes * 1.32))

    # Upload time estimates at 5 MB/s (~40 Mbps) and 10 MB/s (~80 Mbps)
    upload_min_5mbs = round((estimated_bytes / (5.0 * 1024 * 1024)) / 60.0, 1)
    upload_min_10mbs = round((estimated_bytes / (10.0 * 1024 * 1024)) / 60.0, 1)

    warning = ""
    if estimated_bytes >= 4 * (1024**3):
        warning = "预估体积超过 4 GB，上传耗时较长；可适当调高 CRF（如 24～26）或设置视频码率上限以压缩体积。"

    return {
        "duration_sec": round(dur, 1),
        "effective_height": eff_h,
        "encoder": "h264_nvenc" if prefer_nvenc else "libx264",
        "video_kbps": round(video_kbps, 1),
        "audio_kbps": round(audio_kbps, 1),
        "total_kbps": round(total_kbps, 1),
        "estimated_bytes": estimated_bytes,
        "min_bytes": min_bytes,
        "max_bytes": max_bytes,
        "upload_minutes_5mbs": upload_min_5mbs,
        "upload_minutes_10mbs": upload_min_10mbs,
        "source_size_bytes": max(0, int(source_size_bytes or 0)),
        "warning": warning,
    }


class RenderResult(BaseModel):
    output_path: Path
    encoder_used: str
    size_bytes: int


class VideoRenderer:
    """Burns ASS subtitles into MP4 using Nonoka-aligned FFmpeg encoding profiles."""

    def __init__(self, config: RenderConfig | None = None) -> None:
        self.config = config or RenderConfig()

    def build_command(
        self,
        input_video: Path,
        ass_path: Path,
        output_video: Path,
        *,
        use_nvenc: bool,
    ) -> list[str]:
        ass_filter = f"ass='{escape_ffmpeg_filter_path(ass_path)}'"
        vf = (
            f"scale=-2:{self.config.scale_height},{ass_filter}"
            if self.config.scale_height > 0
            else ass_filter
        )
        cmd = [
            self.config.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-i",
            str(input_video),
            "-vf",
            vf,
        ]
        if use_nvenc:
            cmd.extend(
                [
                    "-c:v",
                    "h264_nvenc",
                    "-preset",
                    _nvenc_preset(self.config.preset),
                    "-tune",
                    "hq",
                    "-rc",
                    "vbr",
                    "-cq",
                    str(max(1, self.config.crf)),
                    "-b:v",
                    "0",
                    "-spatial-aq",
                    "1",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    self.config.preset,
                    "-crf",
                    str(self.config.crf),
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        if self.config.max_bitrate_kbps and self.config.max_bitrate_kbps > 0:
            cap = max(300, int(self.config.max_bitrate_kbps))
            cmd.extend(["-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"])
        cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                self.config.audio_bitrate,
                "-movflags",
                "+faststart",
                str(output_video),
            ]
        )
        return cmd

    def _run_once(
        self,
        cmd: list[str],
        *,
        duration_sec: float,
        on_progress: Callable[[float, str], None] | None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, list[str]]:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **hidden_subprocess_kwargs(),
        )
        started_mono = time.monotonic()
        max_sec = max(0, int(self.config.timeout_sec))
        stall_sec = max(0, int(self.config.stall_timeout_sec))
        deadline = (started_mono + max(60, max_sec)) if max_sec > 0 else None
        watch_lock = threading.Lock()
        watch_state: dict[str, Any] = {"last_activity": started_mono, "timeout_reason": ""}

        def _watch() -> None:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return
                now_m = time.monotonic()
                with watch_lock:
                    idle = now_m - float(watch_state["last_activity"])
                if stall_sec > 0 and idle > stall_sec:
                    with watch_lock:
                        watch_state["timeout_reason"] = "stall"
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return
                if deadline is not None and now_m > deadline:
                    with watch_lock:
                        watch_state["timeout_reason"] = "total"
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return
                time.sleep(0.25)

        threading.Thread(target=_watch, name="ffmpeg-watch", daemon=True).start()

        tail: list[str] = []
        assert proc.stderr is not None
        try:
            for raw_line in proc.stderr:
                with watch_lock:
                    watch_state["last_activity"] = time.monotonic()
                line = raw_line.strip()
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 40:
                    tail = tail[-40:]
                if on_progress is not None and duration_sec > 0:
                    m = _TIME_RE.search(line)
                    if m:
                        elapsed = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 100.0
                        pct = min(99.9, max(0.0, (elapsed / duration_sec) * 100.0))
                        on_progress(pct, line)
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass
            rc = proc.wait(timeout=15)
        if cancel_event is not None and cancel_event.is_set():
            raise RenderCancelledError("FFmpeg 硬字幕压制已由用户取消")
        reason = str(watch_state["timeout_reason"])
        if reason == "stall" and rc != 0:
            raise TimeoutError(f"FFmpeg 连续 {max(1, stall_sec // 60)} 分钟无进度输出，已判定压制卡死超时")
        if reason == "total" and rc != 0:
            raise TimeoutError(f"FFmpeg 压制总耗时超过上限（{max(1, max_sec // 60)} 分钟）")
        return rc, tail

    def render(
        self,
        input_video: Path,
        ass_path: Path,
        output_video: Path,
        *,
        duration_sec: float = 0.0,
        on_progress: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RenderResult:
        if not input_video.is_file():
            raise FileNotFoundError(f"Input video not found: {input_video}")
        if not ass_path.is_file():
            raise FileNotFoundError(f"ASS subtitle file not found: {ass_path}")
        output_video.parent.mkdir(parents=True, exist_ok=True)

        attempts = [True, False] if self.config.prefer_nvenc else [False]
        last_err = ""
        for use_nvenc in attempts:
            if cancel_event is not None and cancel_event.is_set():
                raise RenderCancelledError("FFmpeg 硬字幕压制已由用户取消")
            encoder_label = "h264_nvenc" if use_nvenc else "libx264"
            tmp_out = output_video.with_suffix(".tmp.mp4")
            tmp_out.unlink(missing_ok=True)
            cmd = self.build_command(input_video, ass_path, tmp_out, use_nvenc=use_nvenc)
            try:
                rc, tail = self._run_once(
                    cmd,
                    duration_sec=duration_sec,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                )
            except RenderCancelledError:
                tmp_out.unlink(missing_ok=True)
                raise
            if rc == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                tmp_out.replace(output_video)
                return RenderResult(
                    output_path=output_video,
                    encoder_used=encoder_label,
                    size_bytes=output_video.stat().st_size,
                )
            tmp_out.unlink(missing_ok=True)
            last_err = f"{encoder_label} failed (exit {rc}): " + "\n".join(tail[-10:])
        raise RuntimeError(f"FFmpeg hard-subtitle render failed. {last_err}")
