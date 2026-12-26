"""Tests for psutil-backed biliup upload progress estimation and stall alerting."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from app.pipeline.uploader import (
    BiliupUploader,
    UploadProgressEstimator,
    UploadRequest,
)


def test_estimator_tracks_large_chunked_upload_and_caps_preread_burst() -> None:
    file_size = int(3.32 * 1024**3)  # ~3.32 GiB
    state = {"proc": 1_000_000, "net": 50_000_000}

    est = UploadProgressEstimator(
        pid=12345,
        file_size_bytes=file_size,
        started_mono=1000.0,
        limit=3,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # t+2s: biliup pre-reads 3 concurrent chunks (30 MiB), but only 1 MiB sent on wire
    state["proc"] += 30 * 1024**2
    state["net"] += 1 * 1024**2
    snap1 = est.sample(1002.0)
    assert snap1.available is True
    assert snap1.transferred_bytes == 1 * 1024**2
    assert snap1.pct == 1.0  # clamped at 1.0% minimum, NOT jumped by 30 MiB pre-read
    assert snap1.stalled is False

    # Simulate steady 2 MiB/s upload for 600s (~1.2 GiB)
    for sec in range(3, 603):
        state["net"] += 2 * 1024**2
        if sec % 5 == 0:
            state["proc"] += 10 * 1024**2
        snap = est.sample(1000.0 + sec)

    expected_pct = (snap.transferred_bytes / file_size) * 100.0
    assert 33.0 < snap.pct < 38.0
    assert abs(snap.pct - expected_pct) < 0.05
    assert 1.8 * 1024**2 < snap.speed_bps < 2.2 * 1024**2
    assert snap.eta_sec is not None and snap.eta_sec > 800
    assert snap.stalled is False
    assert "分片上传估算" in snap.detail
    assert "MB/s" in snap.detail
    assert "预计剩余" in snap.detail

    # Even if bytes exceed file_size, pct stays capped at 99.0% until process exits
    state["proc"] += file_size
    state["net"] += file_size
    snap_end = est.sample(1605.0)
    assert snap_end.pct == 99.0
    assert snap_end.transferred_bytes == file_size


def test_estimator_isolates_unrelated_background_upload_traffic() -> None:
    file_size = 1000 * 1024**2  # 1000 MiB
    state = {"proc": 0, "net": 0}

    est = UploadProgressEstimator(
        pid=222,
        file_size_bytes=file_size,
        started_mono=0.0,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # Another app blasts 10 MiB/s out the NIC, while biliup only reads 1 MiB/s
    for sec in range(1, 101):
        state["proc"] += 1 * 1024**2
        state["net"] += 10 * 1024**2
        snap = est.sample(float(sec))

    # Effective bytes must stay bounded by biliup's 100 MiB read (~10%), NOT 1000 MiB (99%)!
    assert snap.transferred_bytes == 100 * 1024**2
    assert abs(snap.pct - 10.0) < 0.2
    assert 0.9 * 1024**2 < snap.speed_bps < 1.1 * 1024**2
    assert snap.stalled is False


def test_estimator_smooth_progress_on_small_file_without_false_read_stall() -> None:
    file_size = 20 * 1024**2  # 20 MiB (< 3x10 MiB buffer)
    state = {"proc": 0, "net": 0}

    est = UploadProgressEstimator(
        pid=333,
        file_size_bytes=file_size,
        started_mono=0.0,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # At t=1s biliup reads the entire 20 MiB into RAM, then uploads at 100 KiB/s (~200s total)
    state["proc"] = file_size
    for sec in range(1, 195):
        state["net"] += 100 * 1024
        snap = est.sample(float(sec))
        assert snap.stalled is False

    # Progress climbed smoothly (~95%) with zero false "no_chunk_read" warning past 180s
    assert 90.0 < snap.pct < 98.0
    assert snap.stalled is False


def test_estimator_detects_zero_speed_stall_and_recovers() -> None:
    file_size = 500 * 1024**2
    state = {"proc": 0, "net": 0}

    est = UploadProgressEstimator(
        pid=444,
        file_size_bytes=file_size,
        started_mono=0.0,
        stall_warn_sec=60.0,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # Active for 30s at 2 MiB/s
    for sec in range(1, 31):
        state["proc"] += 2 * 1024**2
        state["net"] += 2 * 1024**2
        snap = est.sample(float(sec))
    assert snap.stalled is False
    assert snap.speed_bps > 1.5 * 1024**2

    # Network dies at t=30s (only tiny 1 KiB/s OS keepalive noise)
    for sec in range(31, 46):
        state["net"] += 1024
        snap_quiet = est.sample(float(sec))
    assert snap_quiet.speed_bps == 0.0
    assert snap_quiet.stalled is False

    # Keep stalled past 60s -> must raise zero_net warning
    for sec in range(46, 100):
        state["net"] += 1024
        snap_stalled = est.sample(float(sec))
    assert snap_stalled.stalled is True
    assert snap_stalled.stall_reason == "zero_net"
    assert snap_stalled.speed_bps == 0.0
    assert snap_stalled.eta_sec is None
    assert "上行速度为 0" in snap_stalled.detail

    # Network resumes at t=100s -> stall warning clears immediately
    state["proc"] += 2 * 1024**2
    state["net"] += 2 * 1024**2
    snap_recovered = est.sample(100.0)
    assert snap_recovered.stalled is False


def test_estimator_detects_read_stall_even_with_background_network_traffic() -> None:
    file_size = 1000 * 1024**2
    state = {"proc": 0, "net": 0}

    est = UploadProgressEstimator(
        pid=555,
        file_size_bytes=file_size,
        started_mono=0.0,
        stall_warn_sec=60.0,
        read_stall_warn_sec=180.0,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # Initial 20s upload (200 MiB)
    for sec in range(1, 21):
        state["proc"] += 10 * 1024**2
        state["net"] += 10 * 1024**2
        est.sample(float(sec))

    # biliup freezes (proc stops reading), while another app keeps sending 2 MiB/s
    for sec in range(21, 205):
        state["net"] += 2 * 1024**2
        snap = est.sample(float(sec))

    assert snap.stalled is True
    assert snap.stall_reason == "no_chunk_read"
    assert snap.speed_bps == 0.0
    assert "未读取新分片" in snap.detail


def test_estimator_finalizing_phase_and_nic_counter_reset_and_fallback() -> None:
    file_size = 100 * 1024**2
    state = {"proc": 0, "net": 1_000_000}

    est = UploadProgressEstimator(
        pid=666,
        file_size_bytes=file_size,
        started_mono=0.0,
        finalize_warn_sec=300.0,
        read_proc_bytes_fn=lambda _pid: state["proc"],
        read_net_sent_fn=lambda: state["net"],
    )

    # Upload 50 MiB, then simulate NIC counter reset back to 0 mid-upload
    state["proc"] = 50 * 1024**2
    state["net"] += 50 * 1024**2
    snap_mid = est.sample(10.0)
    assert abs(snap_mid.pct - 50.0) < 0.2

    # Counter drops to 0 (e.g. Wi-Fi reconnect) and then climbs another 50 MiB
    state["net"] = 0
    snap_reset = est.sample(11.0)
    assert snap_reset.transferred_bytes == 50 * 1024**2  # monotonic, never regresses

    state["proc"] = file_size
    state["net"] = 50 * 1024**2
    snap_done_tx = est.sample(20.0)
    assert snap_done_tx.pct == 99.0

    # Quiet for 90s while Bilibili merges chunks -> finalizing, NOT stalled
    for sec in range(21, 111):
        snap_merge = est.sample(float(sec))
    assert snap_merge.finalizing is True
    assert snap_merge.stalled is False
    assert "等待 B 站合并分片" in snap_merge.detail

    # Stuck in merge for >300s -> triggers finalize_wait warning
    snap_stuck = est.sample(350.0)
    assert snap_stuck.stalled is True
    assert snap_stuck.stall_reason == "finalize_wait"

    # Both psutil counters unavailable -> clean fallback heartbeat
    est_none = UploadProgressEstimator(
        pid=777,
        file_size_bytes=file_size,
        started_mono=0.0,
        read_proc_bytes_fn=lambda _pid: None,
        read_net_sent_fn=lambda: None,
    )
    snap_fb = est_none.sample(20.0)
    assert snap_fb.available is False
    assert snap_fb.pct == 1.0
    assert "后台分片传输" in snap_fb.detail


def test_biliup_uploader_real_subprocess_psutil_progress_and_stdout_precedence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"A" * (6 * 1024 * 1024))  # 6 MiB real file

    # Script that reads the file in 2 MiB chunks while staying completely silent on stdout
    # (mimicking piped biliup-cli 0.2.4 where indicatif hides the TTY progress bar).
    quiet_script = tmp_path / "fake_biliup_quiet.py"
    quiet_script.write_text(
        "import sys, time\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "path = sys.argv[-1]\n"
        "time.sleep(0.4)\n"
        "with open(path, 'rb') as f:\n"
        "    while f.read(2 * 1024 * 1024):\n"
        "        time.sleep(1.1)\n"
        "print('投稿成功 BV1RealPr123', flush=True)\n",
        encoding="utf-8",
    )

    uploader = BiliupUploader(biliup_bin=sys.executable, cookies_path=tmp_path / "cookies.json")
    monkeypatch.setattr(
        uploader,
        "build_command",
        lambda req, **kw: [sys.executable, str(quiet_script), str(req.video_path)],
    )
    # Simulate an active NIC sending bytes alongside the subprocess's real psutil read_bytes
    fake_net = {"sent": 0}

    def _bump_net() -> int:
        fake_net["sent"] += 4 * 1024 * 1024
        return fake_net["sent"]

    monkeypatch.setattr("app.pipeline.uploader._read_system_net_bytes_sent", _bump_net)

    events: list[tuple[float, str]] = []
    res = uploader.upload(
        UploadRequest(
            video_path=video,
            title="测试真实进度",
            source_url="https://www.youtube.com/watch?v=prog123",
        ),
        on_progress=lambda pct, line: events.append((pct, line)),
    )

    assert res.bvid == "BV1RealPr123"
    assert events[-1][0] == 100.0
    # Must have observed intermediate psutil-estimated progress between 1% and 99%
    mid_events = [(p, msg) for p, msg in events[:-1] if 1.0 < p <= 99.0 and "分片上传估算" in msg]
    assert len(mid_events) >= 1, f"Expected psutil progress events, got: {events}"

    # Verify explicit stdout progress still takes precedence when biliup prints percentages
    chatty_script = tmp_path / "fake_biliup_stdout.py"
    chatty_script.write_text(
        "import sys, time\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "time.sleep(0.9)\n"
        "print('Uploading chunk 55.5% 12.0 MB/s', flush=True)\n"
        "time.sleep(1.3)\n"
        "print('投稿成功 BV1StdOut123', flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        uploader,
        "build_command",
        lambda req, **kw: [sys.executable, str(chatty_script)],
    )
    stdout_events: list[tuple[float, str]] = []
    res2 = uploader.upload(
        UploadRequest(
            video_path=video,
            title="测试标准输出优先",
            source_url="https://www.youtube.com/watch?v=prog456",
        ),
        on_progress=lambda pct, line: stdout_events.append((pct, line)),
    )
    assert res2.bvid == "BV1StdOut123"
    assert any(abs(p - 55.5) < 0.1 and "12.0 MB/s" in msg for p, msg in stdout_events)
    assert not any("分片上传估算" in msg for _, msg in stdout_events)
    assert stdout_events[-1][0] == 100.0

    # Verify stall warning is emitted immediately via on_progress and on_log when speed stays 0
    orig_estimator_cls = UploadProgressEstimator

    class _FastStallEstimator(orig_estimator_cls):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["stall_warn_sec"] = 5.0
            kwargs["net_liveness_window_sec"] = 1.0
            super().__init__(**kwargs)
            self.stall_warn_sec = 1.5
            self.read_stall_warn_sec = 1.5

    stalled_script = tmp_path / "fake_biliup_stalled.py"
    stalled_script.write_text(
        "import sys, time\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "time.sleep(2.4)\n"
        "print('投稿成功 BV1StallW123', flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("app.pipeline.uploader.UploadProgressEstimator", _FastStallEstimator)
    monkeypatch.setattr("app.pipeline.uploader._read_system_net_bytes_sent", lambda: 1000)
    monkeypatch.setattr("app.pipeline.uploader._read_process_tree_read_bytes", lambda _pid: 1000)
    monkeypatch.setattr(
        uploader,
        "build_command",
        lambda req, **kw: [sys.executable, str(stalled_script)],
    )
    stall_progress: list[tuple[float, str]] = []
    stall_logs: list[str] = []
    res3 = uploader.upload(
        UploadRequest(
            video_path=video,
            title="测试卡住告警",
            source_url="https://www.youtube.com/watch?v=prog789",
        ),
        on_progress=lambda pct, line: stall_progress.append((pct, line)),
        on_log=lambda line: stall_logs.append(line),
    )
    assert res3.bvid == "BV1StallW123"
    assert any("上行速度为 0" in msg for _, msg in stall_progress), f"Got progress: {stall_progress}"
    assert any("上行速度为 0" in msg for msg in stall_logs), f"Got logs: {stall_logs}"
    assert stall_progress[-1][0] == 100.0
