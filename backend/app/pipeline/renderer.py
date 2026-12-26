"""Headless FFmpeg hard-subtitle renderer with NVENC -> libx264 automatic fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from pydantic import BaseModel

from ..system.process import hidden_subprocess_kwargs, terminate_process_tree
from .nonoka_sync import JOIN_FADE_SEC, pieces_duration

_TIME_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})")


def _fmt_num(val: float) -> str:
    return f"{float(val):.3f}".rstrip("0").rstrip(".") or "0"


def _piece_expr(variable: str, ends: Sequence[str], values: Sequence[str]) -> str:
    """Balanced binary-tree FFmpeg expression selecting the piece containing `variable`."""
    if len(values) == 1:
        return values[0]
    half = len(values) // 2
    return (
        f"if(lt({variable},{ends[half - 1]}),"
        f"{_piece_expr(variable, ends[:half], values[:half])},"
        f"{_piece_expr(variable, ends[half:], values[half:])})"
    )


def probe_has_audio(input_video: Path, ffprobe_bin: str = "ffprobe") -> bool:
    """Return True if `input_video` contains at least one audio stream (defaults True if ffprobe unavailable)."""
    resolved = shutil.which(ffprobe_bin) or (ffprobe_bin if Path(ffprobe_bin).is_file() else "")
    if not resolved or not input_video.is_file():
        return True
    try:
        completed = subprocess.run(
            [
                resolved,
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index",
                "-of",
                "json",
                str(input_video),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return True
        data = json.loads(completed.stdout)
        return bool(data.get("streams"))
    except Exception:  # noqa: BLE001
        return True


def build_pieces_filter_graph(
    pieces: Sequence[tuple[float, float]],
    *,
    ass_filter: str,
    scale_height: int = 0,
    has_audio: bool = True,
) -> str:
    """Build an FFmpeg `-filter_complex` graph cutting/joining `pieces` and burning `ass_filter`.

    Aligns with Nonoka Sub X `internal/library/video_edit.go` `piecesFilterGraph`:
    - Video frames shift directly via `select` + `setpts` to avoid concat rounding drift.
    - Audio segments trim, reset PTS, pad holes via `apad`, and apply 10ms anti-click fades.
    """
    keep: list[str] = []
    shift: list[str] = []
    ends: list[str] = []
    total = 0.0
    for t0, t1 in pieces:
        start = round(max(0.0, float(t0)), 3)
        end = round(max(start, float(t1)), 3)
        s_str = _fmt_num(start)
        e_str = _fmt_num(end)
        keep.append(f"gte(t,{s_str})*lt(t,{e_str})")
        shift.append(f"T-{_fmt_num(round(start - total, 3))}")
        ends.append(e_str)
        total = round(total + (end - start), 3)

    v_parts = [
        f"[0:v]setpts=PTS-STARTPTS,select='{_piece_expr('t', ends, keep)}',setpts='({_piece_expr('T', ends, shift)})/TB'"
    ]
    if scale_height > 0:
        v_parts.append(f"scale=-2:{scale_height}")
    else:
        v_parts.append("scale='trunc(iw/2)*2':'trunc(ih/2)*2'")
    v_parts.append(ass_filter)
    graph = ",".join(v_parts) + "[vo]"

    if not has_audio:
        return graph

    a_chains: list[str] = []
    a_labels: list[str] = []
    for idx, (t0, t1) in enumerate(pieces):
        start = round(max(0.0, float(t0)), 3)
        end = round(max(start, float(t1)), 3)
        length = round(max(0.05, end - start), 3)
        fade = min(JOIN_FADE_SEC, length / 4.0)
        out_label = "[ac]" if len(pieces) == 1 else f"[a{idx}]"
        a_chains.append(
            f"[0:a]atrim=start={_fmt_num(start)}:end={_fmt_num(end)},"
            f"asetpts=PTS-STARTPTS,"
            f"apad=whole_dur={_fmt_num(length)},"
            f"afade=t=in:d={_fmt_num(fade)},"
            f"afade=t=out:st={_fmt_num(max(0.0, length - fade))}:d={_fmt_num(fade)}"
            f"{out_label}"
        )
        a_labels.append(out_label)

    if len(pieces) > 1:
        a_chains.append(f"{''.join(a_labels)}concat=n={len(pieces)}:v=0:a=1[ac]")
    return graph + ";" + ";".join(a_chains)


class RenderCancelledError(RuntimeError):
    """Raised when an active FFmpeg render is cancelled by the user or app shutdown."""


def escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a Windows/POSIX path for FFmpeg's libass `ass=` filter option."""
    raw = str(path.resolve()).replace("\\", "/")
    raw = raw.replace(":", r"\:")
    raw = raw.replace("'", r"'\\\''")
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
        pieces: Sequence[tuple[float, float]] | None = None,
        has_audio: bool = True,
    ) -> list[str]:
        ass_filter = f"ass=filename='{escape_ffmpeg_filter_path(ass_path)}'"
        active_pieces = [(float(a), float(b)) for a, b in (pieces or ()) if float(b) > float(a) + 0.01]
        cmd = [
            self.config.ffmpeg_bin,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-i",
            str(input_video),
        ]
        if active_pieces:
            graph = build_pieces_filter_graph(
                active_pieces,
                ass_filter=ass_filter,
                scale_height=self.config.scale_height,
                has_audio=has_audio,
            )
            cmd.extend(["-filter_complex", graph, "-map", "[vo]"])
            if has_audio:
                cmd.extend(["-map", "[ac]"])
            cmd.append("-sn")
        else:
            vf = (
                f"scale=-2:{self.config.scale_height},{ass_filter}"
                if self.config.scale_height > 0
                else f"scale='trunc(iw/2)*2':'trunc(ih/2)*2',{ass_filter}"
            )
            cmd.extend(["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-vf", vf])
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
        if not active_pieces or has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", self.config.audio_bitrate])
        else:
            cmd.append("-an")
        cmd.extend(["-movflags", "+faststart", str(output_video)])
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
            stdin=subprocess.DEVNULL,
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
                stop_watch.wait(0.25)

        watcher = threading.Thread(target=_watch, name="ffmpeg-watch", daemon=True)
        watcher.start()

        tail: list[str] = []
        rc = -1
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
            stop_watch.set()
            try:
                proc.stderr.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _stop_proc(timeout_sec=1.0)
                try:
                    rc = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rc = -1
            watcher.join(timeout=2.0)
        if cancel_event is not None and cancel_event.is_set():
            raise RenderCancelledError("FFmpeg 硬字幕压制已由用户取消")
        reason = str(watch_state["timeout_reason"])
        if reason == "stall" and rc != 0:
            raise TimeoutError(f"FFmpeg 连续 {max(1, stall_sec // 60)} 分钟无进度输出，已判定压制卡死超时")
        if reason == "total" and rc != 0:
            raise TimeoutError(f"FFmpeg 压制总耗时超过上限（{max(1, max_sec // 60)} 分钟）")
        return rc, tail

    @staticmethod
    def _safe_replace(tmp_out: Path, output_video: Path) -> None:
        last_exc: OSError | None = None
        for attempt in range(6):
            try:
                tmp_out.replace(output_video)
                return
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.08 * (attempt + 1))
        if last_exc is not None:
            raise last_exc

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def render(
        self,
        input_video: Path,
        ass_path: Path,
        output_video: Path,
        *,
        duration_sec: float = 0.0,
        on_progress: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        pieces: Sequence[tuple[float, float]] | None = None,
        has_audio: bool = True,
    ) -> RenderResult:
        if not input_video.is_file():
            raise FileNotFoundError(f"Input video not found: {input_video}")
        if not ass_path.is_file():
            raise FileNotFoundError(f"ASS subtitle file not found: {ass_path}")
        output_video.parent.mkdir(parents=True, exist_ok=True)

        active_pieces = [(float(a), float(b)) for a, b in (pieces or ()) if float(b) > float(a) + 0.01]
        effective_dur = pieces_duration(active_pieces) if active_pieces else duration_sec

        attempts = [True, False] if self.config.prefer_nvenc else [False]
        last_err = ""
        cur_has_audio = bool(has_audio)
        for idx, use_nvenc in enumerate(attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise RenderCancelledError("FFmpeg 硬字幕压制已由用户取消")
            encoder_label = "h264_nvenc" if use_nvenc else "libx264"
            has_software_fallback = use_nvenc and (idx + 1 < len(attempts))

            # Retry once with has_audio=False if cut filter graph fails because input has no audio stream
            for audio_try in range(2):
                tmp_out = output_video.with_name(
                    f".{output_video.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.mp4"
                )
                self._safe_unlink(tmp_out)
                cmd = self.build_command(
                    input_video,
                    ass_path,
                    tmp_out,
                    use_nvenc=use_nvenc,
                    pieces=active_pieces or None,
                    has_audio=cur_has_audio,
                )
                try:
                    rc, tail = self._run_once(
                        cmd,
                        duration_sec=effective_dur,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                    )
                except TimeoutError as exc:
                    self._safe_unlink(tmp_out)
                    if has_software_fallback:
                        last_err = f"{encoder_label} timed out ({exc}); falling back to libx264"
                        break
                    raise
                except BaseException:
                    self._safe_unlink(tmp_out)
                    raise

                if rc == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                    self._safe_replace(tmp_out, output_video)
                    return RenderResult(
                        output_path=output_video,
                        encoder_used=encoder_label,
                        size_bytes=output_video.stat().st_size,
                    )
                self._safe_unlink(tmp_out)
                tail_text = "\n".join(tail[-10:])
                last_err = f"{encoder_label} failed (exit {rc}): {tail_text}"
                tail_low = tail_text.lower()
                if (
                    audio_try == 0
                    and active_pieces
                    and cur_has_audio
                    and ("matches no streams" in tail_low or "does not contain any stream" in tail_low)
                ):
                    cur_has_audio = False
                    continue
                break
        raise RuntimeError(f"FFmpeg hard-subtitle render failed. {last_err}")
