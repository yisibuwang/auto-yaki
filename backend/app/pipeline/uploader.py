"""biliup-rs upload wrapper enforcing repost compliance and review buffers."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, Field, field_validator

from ..db.models import PublishMode
from ..system.process import hidden_subprocess_kwargs, terminate_process_tree

_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_STRUCTURED_BVID_RE = re.compile(r'"bvid"\s*:\s*"(BV[0-9A-Za-z]{10})"')
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_METADATA_ECHO_HINTS = ('"title":', '"desc":', "studio {", '"tag":', '"source":')
_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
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


def _format_bytes(num_bytes: float) -> str:
    val = max(0.0, float(num_bytes))
    if val >= 1024**3:
        return f"{val / (1024**3):.2f} GB"
    if val >= 1024**2:
        return f"{val / (1024**2):.1f} MB"
    if val >= 1024:
        return f"{val / 1024:.1f} KB"
    return f"{int(val)} B"


def _format_speed(bps: float) -> str:
    val = max(0.0, float(bps))
    if val >= 1024**2:
        return f"{val / (1024**2):.2f} MB/s"
    if val >= 1024:
        return f"{val / 1024:.1f} KB/s"
    return f"{int(val)} B/s"


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh > 0:
        return f"{hh}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def _read_process_tree_read_bytes(pid: int) -> int | None:
    """Return total file/I/O bytes read by `pid` and its live descendants (Windows & POSIX)."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        root = psutil.Process(int(pid))
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, OSError):
        return None

    procs = [root]
    try:
        procs.extend(root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        pass

    seen: set[int] = set()
    total = 0
    got_any = False
    for proc in procs:
        if proc.pid in seen:
            continue
        seen.add(proc.pid)
        try:
            io = proc.io_counters()
        except (AttributeError, NotImplementedError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        # On Windows, GetProcessIoCounters.ReadTransferCount (`read_bytes`) includes cached file reads;
        # on Linux, `read_chars` (rchar) includes page-cache reads while `read_bytes` is storage-only.
        r_bytes = int(getattr(io, "read_bytes", 0) or 0)
        r_chars = int(getattr(io, "read_chars", 0) or 0)
        total += max(r_bytes, r_chars)
        got_any = True
    return total if got_any else None


def _read_system_net_bytes_sent() -> int | None:
    """Return cumulative system-wide outbound network bytes via psutil."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        counters = psutil.net_io_counters()
    except (AttributeError, NotImplementedError, OSError, RuntimeError):
        return None
    if counters is None:
        return None
    return int(getattr(counters, "bytes_sent", 0) or 0)


@dataclass(frozen=True)
class _TrafficSample:
    t: float
    effective: int
    proc_read: int
    net_sent: int


@dataclass(frozen=True)
class UploadTrafficSnapshot:
    """Point-in-time upload progress estimate derived from process I/O and network egress counters."""

    available: bool
    pct: float
    transferred_bytes: int
    speed_bps: float
    eta_sec: float | None
    stalled: bool
    stall_sec: float
    stall_reason: str
    finalizing: bool
    detail: str


class UploadProgressEstimator:
    """Estimate chunked biliup upload progress, throughput, ETA, and stall state via psutil.

    Why combine process `read_bytes` with system `net_io_counters().bytes_sent`?
    - When `biliup-rs` runs with piped stdout/stderr, `indicatif` suppresses its TTY progress bar.
    - On Windows, `psutil.Process.io_counters().write_bytes` does NOT count Winsock TCP sends,
      whereas `read_bytes` accurately tracks the video chunks `biliup` reads from disk on demand
      (`--limit` concurrent chunks ahead), and `psutil.net_io_counters().bytes_sent` tracks real
      outbound NIC bytes smoothly every second.
    - Taking `min(proc_read, net_sent)` prevents both initial pre-read jumps on small files and
      inflation from unrelated background upload traffic on the machine.
    """

    def __init__(
        self,
        *,
        pid: int,
        file_size_bytes: int,
        started_mono: float,
        limit: int = 3,
        initial_net_sent: int | None = None,
        stall_warn_sec: float = 60.0,
        read_stall_warn_sec: float = 180.0,
        finalize_warn_sec: float = 300.0,
        net_active_bps_threshold: float = 8192.0,
        activity_bytes_threshold: int = 65536,
        net_liveness_window_sec: float = 5.0,
        speed_window_sec: float = 45.0,
        long_speed_window_sec: float = 180.0,
        quiet_speed_zero_sec: float = 10.0,
        read_proc_bytes_fn: Callable[[int], int | None] | None = None,
        read_net_sent_fn: Callable[[], int | None] | None = None,
    ) -> None:
        self.pid = int(pid)
        self.file_size_bytes = max(0, int(file_size_bytes))
        self.started_mono = float(started_mono)
        self.limit = max(1, int(limit))
        self.stall_warn_sec = max(5.0, float(stall_warn_sec))
        self.read_stall_warn_sec = max(self.stall_warn_sec, float(read_stall_warn_sec))
        self.finalize_warn_sec = max(30.0, float(finalize_warn_sec))
        self.net_active_bps_threshold = max(1.0, float(net_active_bps_threshold))
        self.activity_bytes_threshold = max(1, int(activity_bytes_threshold))
        self.net_liveness_window_sec = max(1.0, float(net_liveness_window_sec))
        self.speed_window_sec = max(5.0, float(speed_window_sec))
        self.long_speed_window_sec = max(self.speed_window_sec, float(long_speed_window_sec))
        self.quiet_speed_zero_sec = max(2.0, float(quiet_speed_zero_sec))
        self._read_proc_bytes_fn = read_proc_bytes_fn or _read_process_tree_read_bytes
        self._read_net_sent_fn = read_net_sent_fn or _read_system_net_bytes_sent

        self._proc_baseline: int | None = None
        self._proc_read_total: int = 0
        self._has_proc: bool = False

        self._last_raw_net: int | None = initial_net_sent
        self._net_sent_total: int = 0
        self._has_net: bool = initial_net_sent is not None

        self._effective_bytes: int = 0
        self._last_active_proc_read: int = 0
        self._last_active_effective: int = 0
        self._last_proc_read_mono: float = self.started_mono
        self._last_effective_mono: float = self.started_mono
        self._last_net_active_mono: float = self.started_mono

        self._samples: deque[_TrafficSample] = deque(
            [_TrafficSample(t=self.started_mono, effective=0, proc_read=0, net_sent=0)]
        )

        # Capture immediate baseline so startup reads / pre-existing NIC counts are excluded.
        init_proc = self._read_proc_bytes_fn(self.pid)
        if init_proc is not None:
            self._proc_baseline = init_proc
            self._has_proc = True
        if self._last_raw_net is None:
            init_net = self._read_net_sent_fn()
            if init_net is not None:
                self._last_raw_net = init_net
                self._has_net = True

    def _window_deltas(self, now_mono: float, window_sec: float) -> tuple[float, int, int, int]:
        if not self._samples:
            return 0.0, 0, 0, 0
        cutoff = now_mono - window_sec
        anchor = self._samples[0]
        if anchor.t <= cutoff:
            for item in self._samples:
                if item.t <= cutoff:
                    anchor = item
                else:
                    break
        dt = max(0.0, now_mono - anchor.t)
        return (
            dt,
            max(0, self._effective_bytes - anchor.effective),
            max(0, self._proc_read_total - anchor.proc_read),
            max(0, self._net_sent_total - anchor.net_sent),
        )

    def sample(
        self,
        now_mono: float,
        *,
        last_stdout_mono: float | None = None,
    ) -> UploadTrafficSnapshot:
        now = max(self.started_mono, float(now_mono))
        elapsed = max(0.0, now - self.started_mono)
        elapsed_str = _format_duration(elapsed)
        total_str = _format_bytes(self.file_size_bytes)

        raw_proc = self._read_proc_bytes_fn(self.pid)
        if raw_proc is not None:
            if self._proc_baseline is None:
                self._proc_baseline = raw_proc
            delta_from_base = max(0, raw_proc - self._proc_baseline)
            if delta_from_base > self._proc_read_total:
                self._proc_read_total = delta_from_base
            self._has_proc = True

        raw_net = self._read_net_sent_fn()
        if raw_net is not None:
            if self._last_raw_net is None:
                self._last_raw_net = raw_net
            else:
                delta_net = raw_net - self._last_raw_net
                self._last_raw_net = raw_net
                if delta_net > 0:
                    self._net_sent_total += delta_net
            self._has_net = True

        if not self._has_proc and not self._has_net:
            return UploadTrafficSnapshot(
                available=False,
                pct=1.0,
                transferred_bytes=0,
                speed_bps=0.0,
                eta_sec=None,
                stalled=False,
                stall_sec=0.0,
                stall_reason="",
                finalizing=False,
                detail=f"biliup 正在后台分片传输（已耗时 {elapsed_str} · 文件 {total_str}）",
            )

        # Fallback if NIC counters cannot observe an exotic tunnel/loopback interface while
        # biliup has already read well past its concurrent in-flight pre-read buffer.
        preread_ceiling = max(64 * 1024 * 1024, (self.limit + 1) * 10 * 1024 * 1024)
        net_blind = (
            self._has_proc
            and self._has_net
            and self._proc_read_total > preread_ceiling
            and self._net_sent_total < 64 * 1024
        )
        use_net = self._has_net and not net_blind

        if self._has_proc and use_net:
            raw_eff = min(self._proc_read_total, self._net_sent_total)
        elif self._has_proc:
            raw_eff = self._proc_read_total
        else:
            raw_eff = self._net_sent_total

        clamped_eff = min(raw_eff, self.file_size_bytes) if self.file_size_bytes > 0 else raw_eff
        if clamped_eff > self._effective_bytes:
            self._effective_bytes = clamped_eff

        self._samples.append(
            _TrafficSample(
                t=now,
                effective=self._effective_bytes,
                proc_read=self._proc_read_total,
                net_sent=self._net_sent_total,
            )
        )
        keep_after = now - max(self.long_speed_window_sec, 200.0) - 5.0
        while len(self._samples) > 2 and self._samples[1].t < keep_after:
            self._samples.popleft()

        stdout_ts = max(self.started_mono, float(last_stdout_mono)) if last_stdout_mono is not None else self.started_mono

        if self._has_proc and (self._proc_read_total - self._last_active_proc_read) >= self.activity_bytes_threshold:
            self._last_active_proc_read = self._proc_read_total
            self._last_proc_read_mono = now
        if (self._effective_bytes - self._last_active_effective) >= self.activity_bytes_threshold:
            self._last_active_effective = self._effective_bytes
            self._last_effective_mono = now
        if use_net:
            dt_live, _, _, d_net_live = self._window_deltas(now, self.net_liveness_window_sec)
            if dt_live >= 1.0 and (d_net_live / dt_live) >= self.net_active_bps_threshold:
                self._last_net_active_mono = now

        since_stdout = max(0.0, now - stdout_ts)
        since_proc_read = max(0.0, now - max(self._last_proc_read_mono, stdout_ts))
        since_net_active = max(0.0, now - max(self._last_net_active_mono, stdout_ts))
        since_effective = max(0.0, now - max(self._last_effective_mono, stdout_ts))

        if use_net:
            recent_idle = min(since_net_active, since_proc_read) if self._has_proc else since_net_active
            is_quiet_now = recent_idle >= self.quiet_speed_zero_sec
        elif self._has_proc:
            is_quiet_now = since_proc_read >= self.quiet_speed_zero_sec
        else:
            is_quiet_now = False

        if is_quiet_now:
            speed_bps = 0.0
        else:
            dt_s, d_eff_s, _, _ = self._window_deltas(now, self.speed_window_sec)
            if dt_s > 0.0 and d_eff_s > 0:
                speed_bps = d_eff_s / dt_s
            else:
                dt_l, d_eff_l, _, _ = self._window_deltas(now, self.long_speed_window_sec)
                if dt_l > 0.0 and d_eff_l > 0:
                    speed_bps = d_eff_l / dt_l
                else:
                    speed_bps = 0.0

        if self.file_size_bytes > 0:
            pct = max(1.0, min(99.0, (self._effective_bytes / self.file_size_bytes) * 100.0))
        else:
            pct = 1.0

        near_done = self.file_size_bytes > 0 and self._effective_bytes >= int(self.file_size_bytes * 0.98)
        proc_read_near_done = self.file_size_bytes > 0 and self._proc_read_total >= int(self.file_size_bytes * 0.98)
        finalizing = False
        stalled = False
        stall_sec = 0.0
        stall_reason = ""

        if near_done:
            finalizing = is_quiet_now or since_effective >= self.quiet_speed_zero_sec
            wait_sec = min(since_net_active, since_stdout) if use_net else since_stdout
            if finalizing and wait_sec >= self.finalize_warn_sec:
                stalled = True
                stall_sec = wait_sec
                stall_reason = "finalize_wait"
        else:
            if use_net:
                zero_idle = min(since_net_active, since_proc_read) if self._has_proc else since_net_active
                if zero_idle >= self.stall_warn_sec:
                    stalled = True
                    stall_sec = zero_idle
                    stall_reason = "zero_net"
            elif self._has_proc and not proc_read_near_done and since_proc_read >= self.read_stall_warn_sec:
                stalled = True
                stall_sec = since_proc_read
                stall_reason = "no_chunk_read"

            if not stalled and self._has_proc and not proc_read_near_done and since_proc_read >= self.read_stall_warn_sec:
                stalled = True
                stall_sec = since_proc_read
                stall_reason = "no_chunk_read"

        if stalled:
            speed_bps = 0.0

        remaining_bytes = max(0, self.file_size_bytes - self._effective_bytes)
        eta_sec = (
            remaining_bytes / speed_bps
            if (speed_bps >= self.net_active_bps_threshold and remaining_bytes > 0 and not stalled)
            else None
        )

        done_str = _format_bytes(self._effective_bytes)
        if stalled:
            stall_str = _format_duration(stall_sec)
            if stall_reason == "zero_net":
                detail = (
                    f"⚠ 上行速度为 0（已持续 {stall_str}，可能网络卡顿或线路异常）· "
                    f"估算 {pct:.1f}%（{done_str} / {total_str} · 已耗时 {elapsed_str}）"
                )
            elif stall_reason == "no_chunk_read":
                detail = (
                    f"⚠ 已连续 {stall_str} 未读取新分片（可能线路卡死或连接中断）· "
                    f"估算 {pct:.1f}%（{done_str} / {total_str} · 已耗时 {elapsed_str}）"
                )
            else:
                detail = (
                    f"⚠ 分片已传完但已等待 {stall_str} 未收到投稿确认"
                    f"（估算 {pct:.1f}% · 已耗时 {elapsed_str}）"
                )
        elif finalizing:
            detail = (
                f"分片传输接近完成（估算 {pct:.1f}% · {done_str} / {total_str}）· "
                f"正在等待 B 站合并分片与提交稿件（已耗时 {elapsed_str}）"
            )
        elif self._effective_bytes < self.activity_bytes_threshold and speed_bps < self.net_active_bps_threshold:
            detail = f"biliup 正在建立连接与分片传输（已耗时 {elapsed_str} · 文件 {total_str}）"
        else:
            speed_str = _format_speed(speed_bps)
            eta_part = f" · 预计剩余 {_format_duration(eta_sec)}" if eta_sec is not None else ""
            detail = f"分片上传估算 {pct:.1f}% · {done_str} / {total_str} · {speed_str}{eta_part}（已耗时 {elapsed_str}）"

        return UploadTrafficSnapshot(
            available=True,
            pct=pct,
            transferred_bytes=self._effective_bytes,
            speed_bps=speed_bps,
            eta_sec=eta_sec,
            stalled=stalled,
            stall_sec=stall_sec,
            stall_reason=stall_reason,
            finalizing=finalizing,
            detail=detail,
        )


def _extract_confirmed_bvid(output: str) -> str:
    """Extract BVID only from structured submission responses or explicit success/bvid lines."""
    if not output:
        return ""
    structured = _STRUCTURED_BVID_RE.findall(output)
    if structured:
        return structured[-1]
    for line in reversed(output.splitlines()):
        low = line.lower()
        if "投稿成功" in line or "bvid" in low:
            matches = _BVID_RE.findall(line)
            if matches:
                return matches[-1]
    return ""


def extract_bvid_from_output(output: str) -> str:
    """Extract the submitted BVID from biliup output without being hijacked by echoed metadata."""
    confirmed = _extract_confirmed_bvid(output)
    if confirmed:
        return confirmed
    all_matches = _BVID_RE.findall(output or "")
    return all_matches[-1] if all_matches else ""


def parse_biliup_progress(raw_line: str, file_size_bytes: int = 0) -> tuple[float | None, str]:
    """Extract upload percentage and clean status detail from a biliup-rs console/progress line."""
    clean = _ANSI_RE.sub("", raw_line or "").strip()
    if not clean:
        return None, ""
    low_clean = clean.lower()
    is_metadata_echo = any(hint in low_clean for hint in _METADATA_ECHO_HINTS)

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

    if pct is None and not is_metadata_echo:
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
    if "投稿成功" in clean or _STRUCTURED_BVID_RE.search(clean):
        return 99.9, clean[:180]
    if file_size_bytes > 0 and any(k in low_clean for k in ("upload", "chunk", "preupload", "line", "上传")):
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
    season_id: int | None = Field(default=None)
    section_id: int | None = Field(default=None)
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

        def _append_opt(flag: str, value: str) -> None:
            # clap rejects `--opt -leading-dash` unless passed as `--opt=-leading-dash`;
            # keep standard two-token form for normal values to preserve CLI & test compatibility.
            if value.startswith("-"):
                cmd.append(f"{flag}={value}")
            else:
                cmd.extend([flag, value])

        if req.line:
            _append_opt("--line", req.line)
        if req.limit and req.limit != 3:
            cmd.extend(["--limit", str(req.limit)])

        # Mandatory compliance: copyright=2 (repost) + original source URL
        cmd.extend(["--copyright", "2"])
        _append_opt("--source", req.source_url)
        cmd.extend(["--tid", str(req.tid)])
        _append_opt("--title", req.title)
        if req.desc:
            _append_opt("--desc", req.desc)
        if req.tags:
            _append_opt("--tag", ",".join(req.tags[:10]))
        if req.cover_path is not None and req.cover_path.is_file():
            cmd.extend(["--cover", str(req.cover_path)])

        extra_fields: dict[str, int] = {}
        if req.publish_mode == PublishMode.SCHEDULED:
            base = now_ts if now_ts is not None else int(time.time())
            dtime = base + req.delay_hours * 3600
            cmd.extend(["--dtime", str(dtime)])
        elif req.publish_mode == PublishMode.PRIVATE:
            # Private / self-only buffer mode via biliup-rs `--extra-fields`.
            extra_fields["is_only_self"] = 1
        # PublishMode.PUBLIC: omit both --dtime and is_only_self so Bilibili publishes immediately.

        # Pass season_id directly at submit time when targeting the collection's default section;
        # specific non-default sections (section_id) are attached via Creator Center episodes/add right after upload.
        if req.season_id and int(req.season_id) > 0 and not (req.section_id and int(req.section_id) > 0):
            extra_fields["season_id"] = int(req.season_id)

        if extra_fields:
            cmd.extend(["--extra-fields", json.dumps(extra_fields, separators=(",", ":"))])

        video_arg = str(req.video_path)
        if video_arg.startswith("-"):
            cmd.append("--")
        cmd.append(video_arg)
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
        proxy: str = "direct",
    ) -> UploadResult:
        cmd = self.build_command(req)
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry_run", command=cmd, dry_run=True)

        if not self.is_available():
            raise FileNotFoundError(f"biliup executable not found: {self.biliup_bin}")
        if not req.video_path.is_file():
            raise FileNotFoundError(f"Video file not found: {req.video_path}")

        file_size = req.video_path.stat().st_size
        file_size_str = _format_bytes(file_size)
        if on_progress is not None:
            on_progress(1.0, f"正在连接 B 站上传线路（文件 {file_size_str}）...")

        child_env = dict(os.environ)
        child_env.setdefault("RUST_LOG", "info")
        child_env.setdefault("PYTHONUTF8", "1")
        child_env.setdefault("PYTHONIOENCODING", "utf-8")
        proxy_clean = (proxy or "").strip()
        if proxy_clean.lower() == "direct":
            for key in _PROXY_ENV_KEYS:
                child_env.pop(key, None)
        elif proxy_clean and proxy_clean.lower() != "inherit":
            for key in _PROXY_ENV_KEYS:
                child_env[key] = proxy_clean
        initial_net_sent = _read_system_net_bytes_sent()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=child_env,
            **hidden_subprocess_kwargs(),
        )
        assert proc.stdout is not None

        collected: list[str] = []
        state_lock = threading.Lock()
        stop_watcher = threading.Event()
        started_mono = time.monotonic()
        max_sec = max(0, int(timeout_sec))
        progress_state: dict[str, float] = {
            "pct": 1.0,
            "last_emit": started_mono,
            "last_emitted_pct": 1.0,
            "last_stdout_ts": started_mono,
            "last_stdout_pct_ts": 0.0,
        }
        deadline = (started_mono + max(60, max_sec)) if max_sec > 0 else None
        estimator = UploadProgressEstimator(
            pid=proc.pid,
            file_size_bytes=file_size,
            started_mono=started_mono,
            limit=req.limit,
            initial_net_sent=initial_net_sent,
        )

        def _watch_cancel_and_timeout() -> None:
            last_sample_mono = started_mono
            prev_stalled = False
            while not stop_watcher.is_set() and proc.poll() is None:
                try:
                    if cancel_event is not None and cancel_event.is_set():
                        terminate_process_tree(proc)
                        return
                    now_m = time.monotonic()
                    if deadline is not None and now_m > deadline:
                        terminate_process_tree(proc)
                        return
                    if (on_progress is not None or on_log is not None) and (now_m - last_sample_mono) >= 1.0:
                        last_sample_mono = now_m
                        with state_lock:
                            last_stdout_ts = progress_state["last_stdout_ts"]
                            last_stdout_pct_ts = progress_state["last_stdout_pct_ts"]
                        stdout_progress_active = last_stdout_pct_ts > 0.0 and (now_m - last_stdout_pct_ts) < 15.0
                        snapshot = estimator.sample(now_m, last_stdout_mono=last_stdout_ts)
                        if not stdout_progress_active:
                            stall_changed = snapshot.stalled != prev_stalled
                            prev_stalled = snapshot.stalled
                            emit_now = False
                            cur_pct = 1.0
                            with state_lock:
                                if snapshot.available:
                                    progress_state["pct"] = max(progress_state["pct"], snapshot.pct)
                                cur_pct = progress_state["pct"]
                                since_emit = now_m - progress_state["last_emit"]
                                pct_jumped = abs(cur_pct - progress_state["last_emitted_pct"]) >= 1.0
                                emit_interval = 5.0 if snapshot.available else 10.0
                                if stall_changed or since_emit >= emit_interval or (pct_jumped and since_emit >= 2.0):
                                    progress_state["last_emit"] = now_m
                                    progress_state["last_emitted_pct"] = cur_pct
                                    emit_now = True
                            if emit_now and on_progress is not None:
                                on_progress(cur_pct, snapshot.detail)
                            if stall_changed and on_log is not None:
                                if snapshot.stalled:
                                    on_log(snapshot.detail)
                                else:
                                    on_log(f"上传流量已恢复：{snapshot.detail}")
                except Exception:  # noqa: BLE001 - never let estimator/callback error disable cancel watcher
                    pass
                time.sleep(0.35)

        watcher = threading.Thread(target=_watch_cancel_and_timeout, name="biliup-watch", daemon=True)
        watcher.start()

        buf = bytearray()
        rc = -1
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
                    with state_lock:
                        progress_state["last_stdout_ts"] = now_ts
                    if pct is not None:
                        should_emit = False
                        with state_lock:
                            progress_state["pct"] = max(progress_state["pct"], pct)
                            progress_state["last_stdout_pct_ts"] = now_ts
                            cur_pct = progress_state["pct"]
                            if now_ts - progress_state["last_emit"] >= 0.8 or pct >= 99.0:
                                progress_state["last_emit"] = now_ts
                                progress_state["last_emitted_pct"] = cur_pct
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
                                progress_state["last_emitted_pct"] = cur_pct
                                should_emit = True
                        if on_progress is not None and should_emit:
                            on_progress(cur_pct, detail)

            if buf:
                tail_text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                if tail_text:
                    collected.append(tail_text)
        finally:
            stop_watcher.set()
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                terminate_process_tree(proc, timeout_sec=1.0)
                try:
                    rc = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rc = -1
            watcher.join(timeout=1.5)

        output = "\n".join(collected)
        confirmed_bvid = _extract_confirmed_bvid(output)
        # Preserve a confirmed BVID even if cancellation/timeout fired right as biliup finished submitting.
        if rc == 0 and confirmed_bvid:
            if on_progress is not None:
                on_progress(100.0, f"投稿成功：{confirmed_bvid}")
            return UploadResult(
                bvid=confirmed_bvid,
                stdout_tail=output[-1000:].strip(),
                command=cmd,
                dry_run=False,
            )

        if cancel_event is not None and cancel_event.is_set():
            raise UploadCancelledError("投稿上传已由用户取消")
        if deadline is not None and time.monotonic() > deadline and rc != 0:
            raise TimeoutError(f"biliup 投稿上传超时（超过 {max(1, max_sec // 60)} 分钟）")

        if rc != 0:
            raise RuntimeError(f"biliup upload failed (exit {rc}):\n{output[-2000:]}")

        bvid = extract_bvid_from_output(output)
        if on_progress is not None:
            on_progress(100.0, f"投稿成功{f'：{bvid}' if bvid else ''}")
        return UploadResult(
            bvid=bvid,
            stdout_tail=output[-1000:].strip(),
            command=cmd,
            dry_run=False,
        )
