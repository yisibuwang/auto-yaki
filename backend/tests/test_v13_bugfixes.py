"""Regression tests for Auto-Yaki V1.3 bugfixes across backend, pipeline, adapters, and desktop launcher."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.base import SubtitleTaskRequest
from app.adapters.finesub_adapter import FinesubDetector, FinesubExternalAdapter
from app.adapters.nonoka_library import register_in_nonoka_library
from app.config import AppConfig
from app.db.models import VideoStatus
from app.main import create_app
from app.pipeline.ass_colorizer import (
    StyleProfile,
    render_document_to_ass,
    render_document_to_srt,
)
from app.pipeline.cleaner import inspect_work_dir
from app.pipeline.metadata import build_compliant_description, parse_hex_rgb
from app.pipeline.monitor import YouTubeMonitor
from app.pipeline.tool_installer import (
    _atomic_replace_file,
    check_tool_latest_version,
    install_tool,
    is_tool_version_newer,
    resolve_tool_executable,
)
from app.pipeline.upload_orchestrator import UploadPreconditionError, start_bilibili_upload
from app.system.updater import APP_VERSION
from app.worker.runner import EventHub, SerialWorker, compute_ai_task_signature


def _make_app(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    return cfg, app, TestClient(app)


def test_v13_version_reporting(tmp_path: Path) -> None:
    _, app, client = _make_app(tmp_path)
    assert APP_VERSION == "V1.3"
    assert app.version == "1.3.0"
    assert client.get("/api/system/status").json()["app_version"] == "V1.3"


def test_tool_version_comparison_and_node_install_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Semver / CalVer comparison never falsely reports update when local is newer or equal
    assert is_tool_version_newer("2026.05.01", "2026.04.01") is True
    assert is_tool_version_newer("2026.04.01", "2026.04.01") is False
    assert is_tool_version_newer("2026.03.01", "2026.04.01") is False
    assert is_tool_version_newer("v22.14.0", "22.14.0") is False
    assert is_tool_version_newer("v22.15.0", "22.14.0") is True
    assert is_tool_version_newer("v22.9.0", "v22.14.0") is False

    # resolve_tool_executable picks highest version directory when multiple exist
    tools_dir = tmp_path / "tools"
    old_node = tools_dir / "node" / "node-v20.11.0-win-x64" / "node.exe"
    new_node = tools_dir / "node" / "node-v22.14.0-win-x64" / "node.exe"
    old_node.parent.mkdir(parents=True)
    new_node.parent.mkdir(parents=True)
    old_node.write_bytes(b"old")
    new_node.write_bytes(b"new")
    assert Path(resolve_tool_executable("node", tools_dir)) == new_node

    # install_tool("node") removes stale older node-* directories
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("node-v22.15.0-win-x64/node.exe", b"fresh-node")
    zip_bytes = buf.getvalue()

    class _FakeResp:
        def __init__(self, payload: Any = None, content: bytes = b"") -> None:
            self._payload = payload
            self._content = content
            self.status_code = 200
            self.headers = {"Content-Length": str(len(content))}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            return self._payload

        def iter_bytes(self, chunk_size: int = 131072):
            yield self._content

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str) -> _FakeResp:
            assert "nodejs.org/dist/index.json" in url
            return _FakeResp(payload=[{"version": "v22.15.0", "lts": "Jod"}])

        def stream(self, method: str, url: str, follow_redirects: bool = True) -> _FakeResp:
            assert "node-v22.15.0-win-x64.zip" in url
            return _FakeResp(content=zip_bytes)

    monkeypatch.setattr("app.pipeline.tool_installer.httpx.Client", _FakeClient)
    installed = Path(install_tool("node", tools_dir))
    assert installed.parent.name == "node-v22.15.0-win-x64"
    assert not (tools_dir / "node" / "node-v20.11.0-win-x64").exists()
    assert not (tools_dir / "node" / "node-v22.14.0-win-x64").exists()


def test_biliup_only_queries_biliup_rs_and_atomic_replace_busy_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested_urls: list[str] = []

    class _Fail404Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            requested_urls.append(url)
            return type("Resp", (), {"status_code": 404, "json": lambda self: {}})()

    monkeypatch.setattr("app.pipeline.tool_installer.httpx.Client", _Fail404Client)
    assert check_tool_latest_version("biliup") == ""
    assert requested_urls == ["https://api.github.com/repos/biliup/biliup-rs/releases/latest"]

    # Atomic replace surfaces friendly busy message on PermissionError
    src = tmp_path / "src.exe"
    dst = tmp_path / "dst.exe"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")

    def _raise_perm(self: Path, target: Path) -> Path:
        raise PermissionError("WinError 32")

    monkeypatch.setattr(Path, "replace", _raise_perm)
    with pytest.raises(RuntimeError, match="正被后台任务占用"):
        _atomic_replace_file(src, dst)
    assert not (tmp_path / "dst.exe.updating.tmp").exists()


def test_worker_graceful_shutdown_vs_cancel_and_task_signature(tmp_path: Path) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    events = EventHub()
    worker = SerialWorker(cfg, repo, events)

    # 1) cancel_video must NOT downgrade completed/review/cleaned videos to SKIPPED
    for status in (VideoStatus.PENDING_REVIEW, VideoStatus.UPLOADED, VideoStatus.CLEANED):
        rec, _ = repo.upsert_discovered_video(
            platform="youtube",
            video_id=f"vid_{status.value}",
            source_url=f"https://www.youtube.com/watch?v=vid_{status.value}",
            vtuber_id=None,
            title_orig="Test",
            status=status,
        )
        res = worker.cancel_video(rec.id)
        assert res["cancelled"] is False
        assert repo.get_video(rec.id).status == status

    # 2) Graceful shutdown (_stop_event) in _run_colorize preserves COLORING_ASS status (does not set SKIPPED)
    rec_col, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="vid_color_shutdown",
        source_url="https://www.youtube.com/watch?v=vid_color_shutdown",
        vtuber_id=None,
        title_orig="Shutdown Test",
        status=VideoStatus.COLORING_ASS,
    )
    work_dir = cfg.videos_dir / "youtube_vid_color_shutdown"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "nonoka_document.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "rev": 0,
                "subtitles": [{"t0": 0.0, "t1": 2.0, "ja": "テスト", "zh": "测试"}],
                "tracks": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    repo.update_video(rec_col.id, work_dir=str(work_dir))
    worker._stop_event.set()
    worker._run_colorize(repo.get_video(rec_col.id))
    after_col = repo.get_video(rec_col.id)
    assert after_col.status == VideoStatus.COLORING_ASS
    runs = repo.list_task_runs(rec_col.id)
    assert runs and runs[0].status == "interrupted"

    # 3) compute_ai_task_signature changes when llm_model / knowledge_subjects / correction_extra_style change
    base_req = SubtitleTaskRequest(
        video_id="v1",
        media_path=tmp_path / "a.mp4",
        transcription_engine="finesub",
        llm_model="gemini-2.5-flash",
        knowledge_subjects=["vtuber_a"],
        correction_extra_style="style1",
    )
    sig_base = compute_ai_task_signature("nonoka", base_req)
    assert sig_base != compute_ai_task_signature(
        "nonoka", base_req.model_copy(update={"llm_model": "gemini-2.5-pro"})
    )
    assert sig_base != compute_ai_task_signature(
        "nonoka", base_req.model_copy(update={"knowledge_subjects": ["vtuber_b"]})
    )
    assert sig_base != compute_ai_task_signature(
        "nonoka", base_req.model_copy(update={"correction_extra_style": "style2"})
    )


def test_upload_orchestrator_blocks_active_pipeline_and_warns_missing_bvid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    worker = app.state.worker
    events = app.state.events

    rec_render, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="vid_active_render",
        source_url="https://www.youtube.com/watch?v=vid_active_render",
        vtuber_id=None,
        title_orig="Rendering Video",
        status=VideoStatus.RENDERING,
    )
    with pytest.raises(UploadPreconditionError) as exc_info:
        start_bilibili_upload(
            config=cfg,
            repo=repo,
            worker=worker,
            events=events,
            video_row_id=rec_render.id,
            auto_triggered=False,
        )
    assert exc_info.value.status_code == 409

    # Missing BVID warning when season_id is configured
    rec_ok, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="vid_no_bvid_season",
        source_url="https://www.youtube.com/watch?v=vid_no_bvid_season",
        vtuber_id=None,
        title_orig="Season Warn Video",
        status=VideoStatus.PENDING_REVIEW,
    )
    vdir = cfg.videos_dir / "vid_no_bvid_season"
    vdir.mkdir(parents=True, exist_ok=True)
    out_mp4 = vdir / "output.mp4"
    out_mp4.write_bytes(b"mp4data")
    repo.update_video(rec_ok.id, work_dir=str(vdir), title_zh="测试稿件")
    (cfg.cookies_dir / "biliup_cookies.json").write_text("{}", encoding="utf-8")

    fake_biliup = cfg.tools_dir / "biliup" / "biliup.exe"
    fake_biliup.parent.mkdir(parents=True, exist_ok=True)
    fake_biliup.write_bytes(b"exe")

    done_evt = threading.Event()

    class _FakeUploader:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def is_available(self) -> bool:
            return True

        def has_cookies(self) -> bool:
            return True

        def build_command(self, req: Any) -> list[str]:
            return ["biliup", "upload"]

        def upload(self, req: Any, **kwargs: Any):
            return type("Res", (), {"bvid": "", "stdout_tail": "ok"})()

    orig_finish = worker.finish_upload_tracking

    def _wrapped_finish(vid: int) -> None:
        orig_finish(vid)
        done_evt.set()

    monkeypatch.setattr("app.pipeline.upload_orchestrator.BiliupUploader", _FakeUploader)
    monkeypatch.setattr(worker, "finish_upload_tracking", _wrapped_finish)

    resp = start_bilibili_upload(
        config=cfg,
        repo=repo,
        worker=worker,
        events=events,
        video_row_id=rec_ok.id,
        season_id=12345,
        auto_triggered=True,
    )
    assert resp["async_started"] is True
    assert done_evt.wait(timeout=5.0)
    time.sleep(0.05)
    final_rec = repo.get_video(rec_ok.id)
    assert final_rec.status == VideoStatus.UPLOADED
    assert final_rec.bili_season_id == 12345
    assert "未从 biliup 输出中解析到 BVID" in final_rec.error_msg


def test_monitor_poll_all_respects_live_cooldown_and_isolates_baseline_cache(tmp_path: Path) -> None:
    cfg1 = AppConfig(data_dir=tmp_path / "d1")
    app1 = create_app(cfg1, start_background=False)
    repo1 = app1.state.repo

    future_cd = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    past_cd = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

    rec_future, _ = repo1.upsert_discovered_video(
        platform="youtube",
        video_id="live_future1",
        source_url="https://www.youtube.com/watch?v=live_future1",
        vtuber_id=None,
        title_orig="Still Live Future CD",
        live_status="is_live",
        status=VideoStatus.WAITING_COOLDOWN,
        cooldown_until=future_cd,
    )
    rec_due, _ = repo1.upsert_discovered_video(
        platform="youtube",
        video_id="live_due0001",
        source_url="https://www.youtube.com/watch?v=live_due0001",
        vtuber_id=None,
        title_orig="Still Live Due CD",
        live_status="is_live",
        status=VideoStatus.WAITING_COOLDOWN,
        cooldown_until=past_cd,
    )

    probed_urls: list[str] = []

    class _StubMonitor(YouTubeMonitor):
        def probe_video_metadata(self, url: str) -> dict[str, Any]:
            probed_urls.append(url)
            # Still live -> should re-extend cooldown_until and stay WAITING_COOLDOWN, NOT get promoted
            return {"live_status": "is_live", "title": "Still Live"}

    mon = _StubMonitor(repo1, live_recheck_minutes=15)
    mon.poll_all(probe_metadata=True)

    # Future cooldown was NOT probed; due live video was probed BEFORE promote_ready_cooldowns so it stayed WAITING_COOLDOWN
    assert len(probed_urls) == 1
    assert "live_due0001" in probed_urls[0]
    assert repo1.get_video(rec_future.id).status == VideoStatus.WAITING_COOLDOWN
    assert repo1.get_video(rec_due.id).status == VideoStatus.WAITING_COOLDOWN


def test_metadata_hex_fallback_and_description_source_url_budget() -> None:
    assert parse_hex_rgb("#GGGGGG") == (255, 126, 182)
    assert parse_hex_rgb("#112233") == (17, 34, 51)

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    long_summary = "这是一段非常长的摘要内容。" * 300  # > 3600 chars
    desc_default = build_compliant_description(
        long_summary,
        source_url=url,
        author="TestVtb",
        published_at="2026-12-25",
        orig_title="Long Summary Test",
    )
    assert len(desc_default) <= 2000
    assert url in desc_default

    desc_custom = build_compliant_description(
        long_summary,
        source_url=url,
        author="TestVtb",
        published_at="2026-12-25",
        orig_title="Long Summary Test",
        desc_template="导语：{summary}\n出处：{source_url}",
    )
    assert len(desc_custom) <= 2000
    assert url in desc_custom


def test_cleaner_counts_flv_m4v_ts_and_ass_colorizer_fixes(tmp_path: Path) -> None:
    wdir = tmp_path / "work"
    wdir.mkdir()
    (wdir / "source.flv").write_bytes(b"a" * 100)
    (wdir / "clip.m4v").write_bytes(b"b" * 200)
    (wdir / "seg.ts").write_bytes(b"c" * 300)
    (wdir / "final.ass").write_bytes(b"d" * 50)
    raw_b, rendered_b, archive_b = inspect_work_dir(wdir)
    assert raw_b == 600
    assert rendered_b == 0
    assert archive_b == 50

    # StyleProfile.resolve_lanes(show_source_lane=False) hides ja
    prof = StyleProfile()
    _, ja_hidden = prof.resolve_lanes(show_source_lane=False)
    assert ja_hidden.visible is False
    _, ja_shown = prof.resolve_lanes(show_source_lane=True)
    assert ja_shown.visible is True

    # Sanitization in ASS and hidden/OCR track filtering in SRT
    doc = {
        "title": "Line1\nLine2",
        "track_meta": {"name": "Host,Name\nBad", "ja": {"hidden": True}, "zh": {"hidden": False}},
        "subtitles": [{"t0": 1.0, "t1": 3.0, "ja": "こんにちは", "zh": "你好"}],
        "tracks": [
            {
                "id": "ocr_1",
                "name": "OCR",
                "ja": {"hidden": False},
                "zh": {"hidden": False},
                "segs": [{"t0": 4.0, "t1": 6.0, "ja": "看板", "zh": "招牌"}],
            }
        ],
    }
    ass = render_document_to_ass(
        doc,
        title="Line1\nLine2",
        profile=StyleProfile(font_cn="Bad,Font\nName"),
    )
    assert "Title: Line1 Line2" in ass
    assert "Style: cn,Bad Font Name," in ass
    assert "Host Name Bad" in ass

    srt = render_document_to_srt(doc, bilingual=True)
    assert "你好" in srt
    assert "こんにちは" not in srt
    assert "招牌" not in srt


def test_nonoka_library_does_not_hijack_existing_document_and_finesub_tracks(tmp_path: Path) -> None:
    nonoka_dir = tmp_path / "nonoka"
    media = tmp_path / "same.mp4"
    media.write_bytes(b"identical-media-bytes-1234567890")
    old_id = "loc_111111111111"
    new_id = "loc_222222222222"

    # Seed existing project with its own document.json
    old_doc = nonoka_dir / "documents" / old_id / "document.json"
    old_doc.parent.mkdir(parents=True)
    old_doc.write_text('{"schema": 1}', encoding="utf-8")

    register_in_nonoka_library(
        nonoka_data_dir=nonoka_dir,
        media_path=media,
        media_id=old_id,
        title="Existing Project",
    )
    res = register_in_nonoka_library(
        nonoka_data_dir=nonoka_dir,
        media_path=media,
        media_id=new_id,
        title="New Project",
    )
    assert res["id"] == new_id
    entries = json.loads((nonoka_dir / "library.json").read_text(encoding="utf-8"))
    ids = {e["id"] for e in entries}
    assert {old_id, new_id} <= ids

    # FineSub adapter multi-speaker correction.json -> guest tracks + POSIX venv detection
    out_dir = tmp_path / "finesub_out"
    out_dir.mkdir()
    (out_dir / "sample_correction.json").write_text(
        json.dumps(
            {
                "lines": [
                    {"start": 0.0, "end": 2.0, "source": "やあ", "translation": "呀", "speaker": "Host"},
                    {"start": 2.0, "end": 4.0, "source": "はい", "translation": "好", "speaker": "Host"},
                    {"start": 4.0, "end": 6.0, "source": "おっす", "translation": "你好呀", "speaker": "GuestA"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    doc = FinesubExternalAdapter._load_output_document(out_dir, video_id="vid1", title="Test")
    assert len(doc["subtitles"]) == 2
    assert len(doc["tracks"]) == 1
    assert doc["tracks"][0]["name"] == "GuestA"
    assert doc["tracks"][0]["segs"][0]["zh"] == "你好呀"

    posix_dir = tmp_path / "finesub_posix"
    posix_bin = posix_dir / ".venv" / "bin" / "finesub"
    posix_bin.parent.mkdir(parents=True)
    posix_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    det = FinesubDetector(work_dir_override=str(posix_dir))
    assert det._resolve_command() == [str(posix_bin)]


def test_api_routes_bom_cookies_hex_duration_settings_and_batch_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, app, client = _make_app(tmp_path)
    repo = app.state.repo

    # 1) UTF-8 BOM stripped from YouTube cookies
    r_ck = client.put(
        "/api/settings/cookies/youtube",
        json={"content": "\ufeff# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"},
    )
    assert r_ck.status_code == 200
    saved_ck = (cfg.cookies_dir / "youtube_cookies.txt").read_text(encoding="utf-8")
    assert saved_ck.startswith("# Netscape HTTP Cookie File")

    # 2) Invalid cover accent_hex rejected with 422
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="vid_cover_hex",
        source_url="https://www.youtube.com/watch?v=vid_cover_hex",
        vtuber_id=None,
        title_orig="Cover Test",
        status=VideoStatus.PENDING_REVIEW,
    )
    r_hex = client.post(
        f"/api/videos/{rec.id}/cover",
        json={"mode": "badge", "badge_text": "中字", "accent_hex": "#ZZZZZZ", "position": "top-left"},
    )
    assert r_hex.status_code == 422

    # 3) min_auto_duration_sec > max_auto_duration_sec rejected on create and patch
    r_vtb_bad = client.post(
        "/api/vtubers",
        json={
            "name": "BadDur",
            "channel_id": "UC1234567890123456789012",
            "channel_url": "https://www.youtube.com/channel/UC1234567890123456789012",
            "min_auto_duration_sec": 600,
            "max_auto_duration_sec": 300,
        },
    )
    assert r_vtb_bad.status_code == 422

    r_vtb_ok = client.post(
        "/api/vtubers",
        json={
            "name": "GoodDur",
            "channel_id": "UC1234567890123456789012",
            "channel_url": "https://www.youtube.com/channel/UC1234567890123456789012",
            "min_auto_duration_sec": 60,
            "max_auto_duration_sec": 300,
        },
    )
    assert r_vtb_ok.status_code == 201
    vid = r_vtb_ok.json()["id"]
    r_patch_bad = client.patch(f"/api/vtubers/{vid}", json={"min_auto_duration_sec": 500})
    assert r_patch_bad.status_code == 400

    # 4) Atomic settings normalization for timeouts and retry
    r_set = client.put(
        "/api/settings",
        json={
            "values": {
                "timeouts": {"download_stall_minutes": 9999, "upload_max_minutes": -5},
                "retry": {"enabled": True, "max_attempts": 10, "base_delay_sec": 500, "max_delay_sec": 100},
            }
        },
    )
    assert r_set.status_code == 200
    st_vals = client.get("/api/settings").json()
    assert st_vals["timeouts"]["download_stall_minutes"] == 720
    assert st_vals["timeouts"]["upload_max_minutes"] == 0
    assert st_vals["retry"]["max_attempts"] == 5
    assert st_vals["retry"]["max_delay_sec"] == 500

    # 5) Batch enqueue reports truncated_count when > 50 URLs submitted
    monkeypatch.setattr(
        "app.api.routes.probe_single_video_url",
        lambda url, **kw: ({"id": url[-11:], "title": f"T-{url[-11:]}", "duration": 60}, ""),
    )
    urls = [f"https://www.youtube.com/watch?v=vidbatch{i:03d}" for i in range(53)]
    r_batch = client.post("/api/videos/enqueue-batch", json={"urls": urls})
    assert r_batch.status_code == 201
    body = r_batch.json()
    assert body["truncated_count"] == 3
    assert body["total_submitted"] == 50
    assert len(body["added"]) == 50


def test_desktop_launcher_runtime_port_and_window_state(tmp_path: Path) -> None:
    launcher_path = Path(__file__).resolve().parents[2] / "desktop" / "launcher.py"
    spec = importlib.util.spec_from_file_location("autoyaki_desktop_launcher", launcher_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    data_dir = tmp_path / "data"
    assert mod._read_running_port(data_dir, fallback=18920) == 18920
    mod._write_running_port(data_dir, 23456)
    assert mod._read_running_port(data_dir, fallback=18920) == 23456
    mod._clear_running_port(data_dir)
    assert mod._read_running_port(data_dir, fallback=18920) == 18920

    # Concurrent _save_window_state writes must never corrupt JSON
    state_path = data_dir / "window_state.json"
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            for j in range(15):
                mod._save_window_state(state_path, {"width": 1200 + idx, "height": 800 + j})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    assert loaded["width"] >= 1200 and loaded["height"] >= 800


def test_youtube_probe_flags_html_fallback_and_live_download_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.models import VtuberCreate
    from app.pipeline import monitor as monitor_mod
    from app.pipeline.downloader import DownloadResult, YouTubeDownloader

    # 1) probe_single_video_url passes --ignore-no-formats-error and --js-runtimes node:...
    fake_node = tmp_path / "node.exe"
    fake_node.write_bytes(b"node")
    captured_cmds: list[list[str]] = []

    def _fake_subproc_ok(cmd: list[str], **kwargs: Any):
        captured_cmds.append(cmd)
        payload = json.dumps({"id": "WREYh1iqc50", "title": "Real Title", "duration": 420, "channel_id": "UC1111111111111111111111"})
        return type("Done", (), {"returncode": 0, "stdout": payload, "stderr": ""})()

    monkeypatch.setattr(monitor_mod.subprocess, "run", _fake_subproc_ok)
    meta, err = monitor_mod.probe_single_video_url(
        "https://www.youtube.com/watch?v=WREYh1iqc50",
        yt_dlp_bin="yt-dlp",
        node_bin=str(fake_node),
    )
    assert err == ""
    assert meta["title"] == "Real Title"
    assert "--ignore-no-formats-error" in captured_cmds[0]
    assert "--js-runtimes" in captured_cmds[0]
    assert f"node:{fake_node}" in captured_cmds[0]

    # 2) When yt-dlp fails transiently without JSON, fallback parses ytInitialPlayerResponse from watch HTML
    def _fake_subproc_fail(cmd: list[str], **kwargs: Any):
        return type("Done", (), {"returncode": 1, "stdout": "", "stderr": "ERROR: nsig extraction failed"})()

    html_sample = (
        '<html><script>var ytInitialPlayerResponse = {'
        '"playabilityStatus":{"status":"OK"},'
        '"videoDetails":{"videoId":"WREYh1iqc50","title":"Fallback Stream Title","lengthSeconds":"735",'
        '"channelId":"UC2222222222222222222222","author":"TestVtb","shortDescription":"Hello world"},'
        '"microformat":{"playerMicroformatRenderer":{"publishDate":"2026-12-25"}}'
        '};</script></html>'
    )

    class _FakeHtmlClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            return type("Resp", (), {"status_code": 200, "text": html_sample, "json": lambda self: {}})()

    monkeypatch.setattr(monitor_mod.subprocess, "run", _fake_subproc_fail)
    monkeypatch.setattr(monitor_mod.httpx, "Client", _FakeHtmlClient)
    fb_meta, fb_err = monitor_mod.probe_single_video_url("https://www.youtube.com/watch?v=WREYh1iqc50")
    assert fb_err == ""
    assert fb_meta["title"] == "Fallback Stream Title"
    assert fb_meta["duration"] == 735
    assert fb_meta["channel_id"] == "UC2222222222222222222222"
    assert fb_meta["upload_date"] == "20261225"

    # 3) Live mid-download backfill updates title, duration, published_at, AND vtuber_id from source.info.json
    cfg, app, _ = _make_app(tmp_path / "app_dl")
    repo = app.state.repo
    events = EventHub()
    worker = SerialWorker(cfg, repo, events)
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="星街测试",
            channel_id="UC3333333333333333333333",
            channel_url="https://www.youtube.com/channel/UC3333333333333333333333",
        )
    )
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="WREYh1iqc50",
        source_url="https://www.youtube.com/watch?v=WREYh1iqc50",
        vtuber_id=None,
        title_orig="WREYh1iqc50",
        duration_sec=0,
        status=VideoStatus.QUEUED_DOWNLOAD,
    )

    mid_download_snapshot: dict[str, Any] = {}

    def _fake_download(self: Any, url: str, work_dir: Path, **kwargs: Any) -> DownloadResult:
        work_dir.mkdir(parents=True, exist_ok=True)
        info_path = work_dir / "source.info.json"
        info_path.write_text(
            json.dumps(
                {
                    "id": "WREYh1iqc50",
                    "title": "【歌枠】实时回填标题测试",
                    "description": "测试简介",
                    "duration": 1820,
                    "upload_date": "20261225",
                    "channel_id": "UC3333333333333333333333",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        on_prog = kwargs.get("on_progress")
        if on_prog:
            on_prog(12.5, "[download]  12.5% of 100MiB")
        # Verify DB was ALREADY updated mid-download before download finished!
        cur = repo.get_video(rec.id)
        assert cur is not None
        mid_download_snapshot["title_orig"] = cur.title_orig
        mid_download_snapshot["duration_sec"] = cur.duration_sec
        mid_download_snapshot["vtuber_id"] = cur.vtuber_id
        mid_download_snapshot["published_at"] = cur.published_at
        out_mp4 = work_dir / "source.mp4"
        out_mp4.write_bytes(b"mp4")
        return DownloadResult(video_path=out_mp4, info_json_path=info_path)

    monkeypatch.setattr(YouTubeDownloader, "download", _fake_download)
    assert worker._run_download(repo.get_video(rec.id)) is True
    assert mid_download_snapshot == {
        "title_orig": "【歌枠】实时回填标题测试",
        "duration_sec": 1820,
        "vtuber_id": vtb.id,
        "published_at": "2026-12-25",
    }
    assert any(ev["type"] == "video.metadata_updated" for ev in events.recent_events())
