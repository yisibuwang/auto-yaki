"""Headless FFmpeg hard-subtitle renderer with NVENC -> libx264 automatic fallback."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable

from pydantic import BaseModel

from ..system.process import hidden_subprocess_kwargs

_TIME_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})")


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
    timeout_sec: int = 7200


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
        tail: list[str] = []
        assert proc.stderr is not None
        for raw_line in proc.stderr:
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
        rc = proc.wait(timeout=self.config.timeout_sec)
        return rc, tail

    def render(
        self,
        input_video: Path,
        ass_path: Path,
        output_video: Path,
        *,
        duration_sec: float = 0.0,
        on_progress: Callable[[float, str], None] | None = None,
    ) -> RenderResult:
        if not input_video.is_file():
            raise FileNotFoundError(f"Input video not found: {input_video}")
        if not ass_path.is_file():
            raise FileNotFoundError(f"ASS subtitle file not found: {ass_path}")
        output_video.parent.mkdir(parents=True, exist_ok=True)

        attempts = [True, False] if self.config.prefer_nvenc else [False]
        last_err = ""
        for use_nvenc in attempts:
            encoder_label = "h264_nvenc" if use_nvenc else "libx264"
            tmp_out = output_video.with_suffix(".tmp.mp4")
            tmp_out.unlink(missing_ok=True)
            cmd = self.build_command(input_video, ass_path, tmp_out, use_nvenc=use_nvenc)
            rc, tail = self._run_once(cmd, duration_sec=duration_sec, on_progress=on_progress)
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
