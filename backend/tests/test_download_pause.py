"""Regression tests for immediate download pause, process-tree cleanup, and resume."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.models import VideoStatus
from app.main import create_app
from app.pipeline.downloader import DownloadConfig, DownloadPausedError, YouTubeDownloader
from app.pipeline.upload_orchestrator import compute_smart_retry_status
from app.system.process import hidden_subprocess_kwargs, terminate_process_tree


def _wait_until(predicate: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _pid_is_alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def test_terminate_process_tree_kills_grandchild_and_closes_pipe(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "child.py"
    parent_script = tmp_path / "parent.py"

    child_script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        f"Path({str(child_pid_file)!r}).write_text(str(__import__('os').getpid()), encoding='utf-8')\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    parent_script.write_text(
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        "p.wait()\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, str(parent_script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        **hidden_subprocess_kwargs(),
    )
    try:
        assert _wait_until(lambda: child_pid_file.is_file() and child_pid_file.read_text(encoding="utf-8").strip().isdigit())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _pid_is_alive(proc.pid)
        assert _pid_is_alive(child_pid)

        assert proc.stdout is not None
        first_line = proc.stdout.readline().strip()
        assert first_line == "tick"

        terminate_process_tree(proc, timeout_sec=3.0)
        rc = proc.wait(timeout=5.0)
        assert rc is not None

        # Reading remaining stdout must finish promptly (no leaked grandchild holding pipe open).
        _ = proc.stdout.read()

        assert _wait_until(lambda: not _pid_is_alive(proc.pid), timeout=3.0)
        assert _wait_until(lambda: not _pid_is_alive(child_pid), timeout=3.0)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.poll() is None:
            terminate_process_tree(proc, timeout_sec=1.0)
            proc.wait(timeout=5.0)


def test_downloader_pause_kills_process_tree_preserves_part_and_cleans_partial_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    child_pid_file = tmp_path / "dl_child.pid"
    child_script = tmp_path / "fake_ytdlp_child.py"
    parent_script = tmp_path / "fake_ytdlp_parent.py"

    child_script.write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        f"work = Path({str(work_dir)!r})\n"
        f"Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "part = work / 'source.f137.mp4.part'\n"
        "inter = work / 'source.f137.mp4'\n"
        "merged = work / 'source.mp4'\n"
        "temp = work / 'source.temp.mp4'\n"
        "inter.write_bytes(b'video-stream')\n"
        "merged.write_bytes(b'half-merged')\n"
        "temp.write_bytes(b'temp-file')\n"
        "print('[download]  35.0% of 100.00MiB at 5.00MiB/s ETA 00:13', flush=True)\n"
        "while True:\n"
        "    with open(part, 'ab') as fh:\n"
        "        fh.write(b'x' * 64)\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    parent_script.write_text(
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        "raise SystemExit(p.wait())\n",
        encoding="utf-8",
    )

    dl = YouTubeDownloader(DownloadConfig())
    built_cmd, _, _ = dl.build_command("https://www.youtube.com/watch?v=test123", work_dir)
    assert "--continue" in built_cmd

    monkeypatch.setattr(
        dl,
        "build_command",
        lambda _url, _wd: ([sys.executable, str(parent_script)], dict(), False),
    )

    pause_evt = threading.Event()
    progress_seen: list[float] = []
    err_holder: list[BaseException] = []

    def _run() -> None:
        try:
            dl.download(
                "https://www.youtube.com/watch?v=test123",
                work_dir,
                on_progress=lambda pct, _line: progress_seen.append(pct),
                pause_event=pause_evt,
            )
        except BaseException as exc:  # noqa: BLE001
            err_holder.append(exc)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    assert _wait_until(
        lambda: child_pid_file.is_file()
        and (work_dir / "source.f137.mp4.part").is_file()
        and bool(progress_seen)
    )
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert _pid_is_alive(child_pid)

    pause_evt.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert len(err_holder) == 1
    assert isinstance(err_holder[0], DownloadPausedError)

    assert _wait_until(lambda: not _pid_is_alive(child_pid), timeout=3.0)

    part_path = work_dir / "source.f137.mp4.part"
    size_after_pause = part_path.stat().st_size
    time.sleep(0.25)
    assert part_path.stat().st_size == size_after_pause

    # Resumable intermediates are kept; partial merge & temp files are cleaned up.
    assert (work_dir / "source.f137.mp4").is_file()
    assert not (work_dir / "source.mp4").exists()
    assert not (work_dir / "source.temp.mp4").exists()


def test_worker_pause_and_resume_during_download_via_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    worker = app.state.worker
    events = app.state.events
    worker._poll_sleep_sec = 0.05
    client = TestClient(app)

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="pause_demo",
        source_url="https://www.youtube.com/watch?v=pause_demo",
        vtuber_id=None,
        title_orig="Pause Demo",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    work_dir = cfg.videos_dir / "youtube_pause_demo"
    work_dir.mkdir(parents=True, exist_ok=True)
    run_count_file = tmp_path / "runs.txt"
    child_pid_file = tmp_path / "worker_child.pid"
    child_script = tmp_path / "worker_dl_child.py"
    parent_script = tmp_path / "worker_dl_parent.py"

    child_script.write_text(
        "import json, os, time\n"
        "from pathlib import Path\n"
        f"work = Path({str(work_dir)!r})\n"
        f"runs_file = Path({str(run_count_file)!r})\n"
        f"pid_file = Path({str(child_pid_file)!r})\n"
        "runs = int(runs_file.read_text(encoding='utf-8')) if runs_file.is_file() else 0\n"
        "runs += 1\n"
        "runs_file.write_text(str(runs), encoding='utf-8')\n"
        "pid_file.write_text(str(os.getpid()), encoding='utf-8')\n"
        "part = work / 'source.f137.mp4.part'\n"
        "if runs == 1:\n"
        "    print('[download]  22.5% of 80.00MiB at 4.00MiB/s ETA 00:15', flush=True)\n"
        "    while True:\n"
        "        with open(part, 'ab') as fh:\n"
        "            fh.write(b'a' * 64)\n"
        "        time.sleep(0.05)\n"
        "else:\n"
        "    assert part.is_file(), 'expected .part file on resume'\n"
        "    (work / 'source.mp4').write_bytes(b'completed-mp4')\n"
        "    (work / 'source.info.json').write_text(json.dumps({'title': 'Resumed Title', 'duration': 12}), encoding='utf-8')\n"
        "    print('[download] 100.0% of 80.00MiB in 00:01', flush=True)\n",
        encoding="utf-8",
    )
    parent_script.write_text(
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        "raise SystemExit(p.wait())\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        YouTubeDownloader,
        "build_command",
        lambda self, _url, _wd: ([sys.executable, str(parent_script)], dict(), False),
    )

    worker.start()
    try:
        assert _wait_until(
            lambda: repo.get_video(rec.id).status == VideoStatus.DOWNLOADING
            and child_pid_file.is_file()
            and (work_dir / "source.f137.mp4.part").is_file()
        )
        first_child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _pid_is_alive(first_child_pid)

        r_pause = client.post("/api/queue/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["paused"] is True

        assert _wait_until(lambda: not _pid_is_alive(first_child_pid), timeout=3.0)
        assert _wait_until(lambda: repo.get_video(rec.id).status == VideoStatus.QUEUED_DOWNLOAD, timeout=3.0)

        paused_vid = repo.get_video(rec.id)
        assert paused_vid is not None
        assert paused_vid.status == VideoStatus.QUEUED_DOWNLOAD
        assert paused_vid.error_msg == ""

        runs = repo.list_task_runs(rec.id)
        assert any(r.stage == "download" and r.status == "paused" for r in runs)
        assert any(ev["type"] == "task.paused" and ev["payload"]["video_id"] == rec.id for ev in events.recent_events())

        # Ensure .part stops growing and worker does not restart while paused.
        part_size = (work_dir / "source.f137.mp4.part").stat().st_size
        time.sleep(0.3)
        assert (work_dir / "source.f137.mp4.part").stat().st_size == part_size
        assert run_count_file.read_text(encoding="utf-8").strip() == "1"

        # Resume immediately -> worker picks up .part and advances to QUEUED_AI.
        r_resume = client.post("/api/queue/resume")
        assert r_resume.status_code == 200
        assert r_resume.json()["paused"] is False

        assert _wait_until(lambda: repo.get_video(rec.id).status == VideoStatus.QUEUED_AI, timeout=5.0)
        assert run_count_file.read_text(encoding="utf-8").strip() == "2"
        assert (work_dir / "source.mp4").is_file()
    finally:
        worker.stop()


def test_worker_pause_then_immediate_resume_race_and_pause_then_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    worker = app.state.worker
    worker._poll_sleep_sec = 0.05

    # 1) Pause followed immediately by resume while download is tearing down must NOT fail.
    rec1, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="race_resume",
        source_url="https://www.youtube.com/watch?v=race_resume",
        vtuber_id=None,
        title_orig="Race Resume",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    entered_1 = threading.Event()
    release_1 = threading.Event()
    call_idx = {"n": 0}

    def _fake_download_race(
        self: Any,
        url: str,
        work_dir: Path,
        *,
        on_progress: Any = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> Any:
        from app.pipeline.downloader import DownloadResult

        call_idx["n"] += 1
        if call_idx["n"] == 1:
            entered_1.set()
            assert pause_event is not None
            assert pause_event.wait(timeout=3.0)
            # Simulate slow teardown after pause while caller calls resume()
            release_1.wait(timeout=3.0)
            raise DownloadPausedError("视频下载已暂停")
        work_dir.mkdir(parents=True, exist_ok=True)
        mp4 = work_dir / "source.mp4"
        mp4.write_bytes(b"ok")
        info = work_dir / "source.info.json"
        info.write_text(json.dumps({"title": "Race OK", "duration": 5}), encoding="utf-8")
        return DownloadResult(video_path=mp4, info_json_path=info)

    monkeypatch.setattr(YouTubeDownloader, "download", _fake_download_race)
    t1 = threading.Thread(target=worker._run_download, args=(repo.get_video(rec1.id),), daemon=True)
    t1.start()
    assert entered_1.wait(timeout=3.0)

    p_thread = threading.Thread(target=worker.pause, daemon=True)
    p_thread.start()
    time.sleep(0.05)
    worker.resume()
    release_1.set()
    t1.join(timeout=5.0)
    p_thread.join(timeout=5.0)

    after1 = repo.get_video(rec1.id)
    assert after1 is not None
    assert after1.status == VideoStatus.QUEUED_DOWNLOAD
    assert after1.error_msg == ""

    # 2) Cancel during paused download teardown takes precedence -> SKIPPED.
    rec2, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="race_cancel",
        source_url="https://www.youtube.com/watch?v=race_cancel",
        vtuber_id=None,
        title_orig="Race Cancel",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    entered_2 = threading.Event()
    release_2 = threading.Event()

    def _fake_download_cancel(
        self: Any,
        url: str,
        work_dir: Path,
        *,
        on_progress: Any = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> Any:
        entered_2.set()
        assert pause_event is not None
        assert pause_event.wait(timeout=3.0)
        release_2.wait(timeout=3.0)
        raise DownloadPausedError("视频下载已暂停")

    monkeypatch.setattr(YouTubeDownloader, "download", _fake_download_cancel)
    t2 = threading.Thread(target=worker._run_download, args=(repo.get_video(rec2.id),), daemon=True)
    t2.start()
    assert entered_2.wait(timeout=3.0)

    p2_thread = threading.Thread(target=worker.pause, daemon=True)
    p2_thread.start()
    time.sleep(0.05)
    worker.cancel_video(rec2.id)
    release_2.set()
    t2.join(timeout=5.0)
    p2_thread.join(timeout=5.0)

    after2 = repo.get_video(rec2.id)
    assert after2 is not None
    assert after2.status == VideoStatus.SKIPPED


def test_compute_smart_retry_ignores_ytdlp_format_intermediates(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo

    work_dir = cfg.videos_dir / "youtube_inter"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.f137.mp4").write_bytes(b"incomplete-video-stream")

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="inter",
        source_url="https://www.youtube.com/watch?v=inter",
        vtuber_id=None,
        title_orig="Intermediate Test",
        status=VideoStatus.FAILED,
    )
    repo.update_video(rec.id, work_dir=str(work_dir), nonoka_task_id="task_prev")

    assert compute_smart_retry_status(repo, repo.get_video(rec.id), work_dir) == VideoStatus.QUEUED_DOWNLOAD

    (work_dir / "source.mp4").write_bytes(b"merged-video")
    assert compute_smart_retry_status(repo, repo.get_video(rec.id), work_dir) == VideoStatus.QUEUED_AI
