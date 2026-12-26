"""End-to-end hardening regression tests covering Waves 1-5 P0/P1 safeguards."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.nonoka_library import register_in_nonoka_library
from app.config import AppConfig
from app.db.models import PublishMode, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline.ai_chunker import (
    check_span_has_audio_activity,
    consolidate_chunk_tracks,
)
from app.pipeline.ass_colorizer import StyleProfile, build_styles_section, render_document_to_ass
from app.pipeline.cleaner import DiskCleaner
from app.pipeline.downloader import (
    DownloadConfig,
    YouTubeDownloader,
    normalize_rate_limit,
    sanitize_ytdlp_extra_args,
)
from app.pipeline.monitor import (
    DiscoveredVideo,
    YouTubeMonitor,
    decide_initial_status,
)
from app.pipeline.notifier import NotificationConfig, Notifier
from app.pipeline.renderer import RenderConfig, VideoRenderer
from app.pipeline.upload_orchestrator import (
    UploadPreconditionError,
    sanitize_bili_tags,
    start_bilibili_upload,
)
from app.pipeline.uploader import (
    BiliupUploader,
    UploadRequest,
    UploadResult,
    extract_bvid_from_output,
)
from app.system.diagnostics import redact_text, redact_webhook_url
from app.system.updater import (
    _ps_quote,
    _sanitize_asset_name,
    build_windows_updater_script,
)


def _make_app(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    return cfg, app, TestClient(app)


# ---------------------------------------------------------------------------
# Wave 1: Updater, Nonoka library safety, DiskCleaner & Media path isolation
# ---------------------------------------------------------------------------


def test_updater_script_rollback_literalpath_and_asset_sanitization(tmp_path: Path) -> None:
    install_dir = tmp_path / "AutoYaki [V1.3] O\u2019Connor"
    payload_dir = tmp_path / "stage" / "payload"
    stage_root = tmp_path / "stage"
    log_path = tmp_path / "data" / "logs" / "updater.log"
    install_dir.mkdir(parents=True)
    payload_dir.mkdir(parents=True)

    script = build_windows_updater_script(
        parent_pid=4242,
        install_dir=install_dir,
        payload_dir=payload_dir,
        stage_root=stage_root,
        log_path=log_path,
    )

    # Smart right single quotation mark is escaped for PowerShell single-quoted literals
    assert "\u2019\u2019" in _ps_quote("O\u2019Connor")
    # Bracket paths require -LiteralPath across PowerShell filesystem cmdlets
    assert "Test-Path -LiteralPath" in script
    assert "Get-ChildItem -LiteralPath $InstallDir" in script
    assert "Move-Item -LiteralPath $item.FullName" in script
    assert "Copy-Item -LiteralPath $item.FullName" in script
    # Rollback only removes $copiedNew (never blindly wipes unbacked-up original files)
    assert "$copiedNew = @()" in script
    assert "foreach ($name in $copiedNew)" in script
    assert "Get-ChildItem -Path $InstallDir" not in script

    # Directory traversal attempts in GitHub release asset names are sanitized
    assert _sanitize_asset_name("../../evil.zip") == "evil.zip"
    assert _sanitize_asset_name(r"..\..\nested\AutoYaki-win64.zip") == "AutoYaki-win64.zip"
    assert _sanitize_asset_name("..") == "AutoYaki-update.zip"


def test_nonoka_library_refuses_to_wipe_corrupted_file_and_preserves_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.adapters.nonoka_library.time.sleep", lambda _s: None)
    nonoka_dir = tmp_path / "nonoka_data"
    nonoka_dir.mkdir(parents=True)
    media = tmp_path / "source.mp4"
    media.write_bytes(b"fake-media-content-123456")

    # 1. Corrupted non-empty library.json must raise RuntimeError and remain untouched on disk
    index_path = nonoka_dir / "library.json"
    corrupt_raw = "{corrupted json not closed"
    index_path.write_text(corrupt_raw, encoding="utf-8")

    with pytest.raises(RuntimeError, match="中止写入"):
        register_in_nonoka_library(
            nonoka_data_dir=nonoka_dir,
            media_path=media,
            media_id="loc_abcdef012345",
            title="Test Video",
            duration_sec=120.0,
        )
    assert index_path.read_text(encoding="utf-8") == corrupt_raw

    # 2. Valid existing entry preserves `cached: True` on update
    index_path.write_text(
        json.dumps(
            [
                {
                    "id": "loc_abcdef012345",
                    "title": "Old Title",
                    "cached": True,
                    "addedAt": 1700000000000,
                }
            ]
        ),
        encoding="utf-8",
    )
    entry = register_in_nonoka_library(
        nonoka_data_dir=nonoka_dir,
        media_path=media,
        media_id="loc_abcdef012345",
        title="New Title",
        duration_sec=120.0,
    )
    assert entry["cached"] is True
    assert entry["addedAt"] == 1700000000000
    assert entry["title"] == "New Title"


def test_cleaner_and_media_route_enforce_root_confinement_and_queue_protection(tmp_path: Path) -> None:
    cfg, app, client = _make_app(tmp_path)
    repo = app.state.repo

    # Outside-of-videos_dir folder must never be deleted or served via media API
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    outside_mp4 = outside_dir / "source.mp4"
    outside_mp4.write_bytes(b"X" * 2048)

    v_out, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="out00000001",
        source_url="https://www.youtube.com/watch?v=out00000001",
        vtuber_id=None,
        title_orig="Outside Video",
        status=VideoStatus.UPLOADED,
    )
    repo.update_video(v_out.id, work_dir=str(outside_dir))

    cleaner = DiskCleaner(repo, cfg.videos_dir)
    freed = cleaner.clean_video(repo.get_video(v_out.id), force=True, delete_media=True, delete_archives=True)
    assert freed == 0
    assert outside_mp4.is_file()

    media_resp = client.get(f"/api/videos/{v_out.id}/media/source.mp4")
    assert media_resp.status_code == 403

    # QUEUED_AI video inside videos_dir must be protected from cleanup even with force=True
    queued_dir = cfg.videos_dir / "youtube_queued00001"
    queued_dir.mkdir(parents=True)
    queued_mp4 = queued_dir / "source.mp4"
    queued_mp4.write_bytes(b"Y" * 2048)

    v_q, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="queued00001",
        source_url="https://www.youtube.com/watch?v=queued00001",
        vtuber_id=None,
        title_orig="Queued AI Video",
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(v_q.id, work_dir=str(queued_dir))
    assert cleaner.clean_video(repo.get_video(v_q.id), force=True, delete_media=True) == 0
    assert queued_mp4.is_file()


def test_resolve_channel_route_uses_default_ytdlp_not_node_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _app, client = _make_app(tmp_path)
    captured: dict[str, Any] = {}

    def _fake_resolve(raw_input: str, **kwargs: Any):
        captured["raw_input"] = raw_input
        captured.update(kwargs)
        return {
            "channel_id": "UC1234567890123456789012",
            "name": "Test VTB",
            "avatar_url": "",
            "canonical_url": "https://www.youtube.com/channel/UC1234567890123456789012",
        }

    monkeypatch.setattr("app.api.routes.resolve_youtube_channel", _fake_resolve)
    monkeypatch.setattr("app.api.routes.resolve_tool_executable", lambda *_args, **_kw: "")

    resp = client.post("/api/youtube/resolve-channel", json={"input": "@testvtb"})
    assert resp.status_code == 200
    assert captured["yt_dlp_bin"] == "yt-dlp"
    assert captured.get("node_bin", "") == ""


# ---------------------------------------------------------------------------
# Wave 3: Upload orchestrator, BVID extraction, raw upload & tag sanitization
# ---------------------------------------------------------------------------


def test_biliup_bvid_extraction_build_command_and_tags(tmp_path: Path) -> None:
    # Earlier BV mentioned inside echoed description must not hijack the submitted BVID
    # (Bilibili BVID is strictly 'BV' + 10 alphanumeric characters)
    sample_output = (
        "title: 联动回放 (参考 BV1AAAAAAAAA)\n"
        "desc: 上一期见 BV1BBBBBBBBB\n"
        'Response: {"code":0,"data":{"aid":123456,"bvid":"BV1REALSUB12"}}\n'
        "投稿成功"
    )
    assert extract_bvid_from_output(sample_output) == "BV1REALSUB12"

    # Tail match fallback when only unstructured BV lines exist
    unstructured = "echo desc BV1OLD000001\nuploading...\nresult BV1NEW000009\n"
    assert extract_bvid_from_output(unstructured) == "BV1NEW000009"

    # build_command uses --opt=val ONLY when value starts with '-', keeping 2-token form for normal text
    vid = tmp_path / "output.mp4"
    vid.write_bytes(b"video")
    uploader = BiliupUploader(biliup_bin="biliup", cookies_path=tmp_path / "cookies.json")

    req_dash = UploadRequest(
        video_path=vid,
        title="-Leading Dash Title",
        desc="-leading bullet line",
        source_url="https://www.youtube.com/watch?v=abc12345678",
        tags=[f"Tag{i}" for i in range(15)],
        publish_mode=PublishMode.PRIVATE,
    )
    cmd_dash = uploader.build_command(req_dash)
    assert "--title=-Leading Dash Title" in cmd_dash
    assert "--desc=-leading bullet line" in cmd_dash
    tag_idx = cmd_dash.index("--tag")
    assert len(cmd_dash[tag_idx + 1].split(",")) == 10

    req_norm = UploadRequest(
        video_path=vid,
        title="Normal Title",
        desc="Normal Desc",
        source_url="https://www.youtube.com/watch?v=abc12345678",
        publish_mode=PublishMode.PRIVATE,
    )
    cmd_norm = uploader.build_command(req_norm)
    assert cmd_norm[cmd_norm.index("--title") + 1] == "Normal Title"
    assert cmd_norm[cmd_norm.index("--desc") + 1] == "Normal Desc"

    # sanitize_bili_tags enforces <= 10 tags, <= 20 chars, dedup, comma/newline split, fallback
    raw_tags = [
        "VTuber, vtuber\nAI熟肉",
        "这是一个非常非常非常非常非常超过二十个字符限制的标签名字",
        *[f"t{i}" for i in range(20)],
    ]
    cleaned = sanitize_bili_tags(raw_tags)
    assert len(cleaned) == 10
    assert all(len(t) <= 20 for t in cleaned)
    assert [t.lower() for t in cleaned].count("vtuber") == 1
    assert sanitize_bili_tags(["   ", ",,"]) == ["VTuber", "AI熟肉"]


def test_biliup_upload_preserves_confirmed_bvid_on_late_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = tmp_path / "output.mp4"
    vid.write_bytes(b"video-bytes")
    cookies = tmp_path / "biliup_cookies.json"
    cookies.write_text('{"cookie_info":{"cookies":[]}}', encoding="utf-8")

    cancel_event = threading.Event()

    class _FakeStdout:
        def __init__(self) -> None:
            self._chunks = [
                'info: {"code":0,"data":{"bvid":"BV1CONFIRMD1"}}\n'.encode("utf-8"),
                "投稿成功\n".encode("utf-8"),
            ]
            self._idx = 0

        def read(self, _n: int = 256) -> bytes:
            if self._idx == 1:
                # Simulate user clicking cancel right as biliup finishes printing BVID
                cancel_event.set()
            if self._idx >= len(self._chunks):
                return b""
            data = self._chunks[self._idx]
            self._idx += 1
            return data

        def close(self) -> None:
            return None

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 99999
            self.stdout = _FakeStdout()

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    fake_biliup = tmp_path / "biliup.exe"
    fake_biliup.write_bytes(b"MZstub")
    monkeypatch.setattr("app.pipeline.uploader.subprocess.Popen", lambda *a, **kw: _FakeProc())
    uploader = BiliupUploader(biliup_bin=str(fake_biliup), cookies_path=cookies)
    req = UploadRequest(
        video_path=vid,
        title="Confirmed BVID Test",
        desc="Desc",
        source_url="https://www.youtube.com/watch?v=conf1234567",
        publish_mode=PublishMode.PRIVATE,
    )
    res = uploader.upload(req, cancel_event=cancel_event)
    assert res.bvid == "BV1CONFIRMD1"


def test_upload_orchestrator_persists_bvid_before_season_and_allows_subtitle_only_raw_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, app, _client = _make_app(tmp_path)
    repo = app.state.repo
    events = app.state.events

    # Prepare a subtitle_only video with ONLY source.mkv (no output.mp4)
    wdir = cfg.videos_dir / "youtube_rawmkv00001"
    wdir.mkdir(parents=True)
    raw_mkv = wdir / "source.mkv"
    raw_mkv.write_bytes(b"raw-mkv-stream-bytes")

    # Fake biliup binary & cookies so preconditions pass
    fake_biliup = cfg.tools_dir / "biliup.exe"
    fake_biliup.parent.mkdir(parents=True, exist_ok=True)
    fake_biliup.write_bytes(b"MZstub")
    cookies_file = cfg.cookies_dir / "biliup_cookies.json"
    cookies_file.parent.mkdir(parents=True, exist_ok=True)
    cookies_file.write_text('{"cookie_info":{"cookies":[{"name":"SESSDATA","value":"abc"}]}}', encoding="utf-8")

    video, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="rawmkv00001",
        source_url="https://www.youtube.com/watch?v=rawmkv00001",
        vtuber_id=None,
        title_orig="Raw Stream Archive",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(
        video.id,
        work_dir=str(wdir),
        title_zh="【AI熟肉】生肉投稿测试",
        bili_season_id=8888,
        bili_section_id=9999,
    )

    class _TrackingWorker:
        def __init__(self) -> None:
            self.finish_calls: list[tuple[int, Any]] = []
            self.active_token: threading.Event | None = None
            self.threads: list[threading.Thread] = []

        def is_uploading(self, _vid: int) -> bool:
            return False

        def snapshot(self) -> dict[str, Any]:
            return {"active_video_id": None, "active_stage": ""}

        def start_upload_tracking(self, _vid: int, file_size_bytes: int = 0) -> threading.Event:
            self.active_token = threading.Event()
            return self.active_token

        def update_upload_progress(self, _vid: int, _pct: float, _line: str) -> None:
            return None

        def register_upload_thread(self, _vid: int, thread: threading.Thread) -> None:
            self.threads.append(thread)

        def finish_upload_tracking(self, vid: int, token: Any = None) -> None:
            self.finish_calls.append((vid, token))

    tracker = _TrackingWorker()

    # 1. Auto-upload (require_rendered_output=True) rejects missing output.mp4
    with pytest.raises(UploadPreconditionError):
        start_bilibili_upload(
            repo=repo,
            config=cfg,
            worker=tracker,
            events=events,
            video_row_id=video.id,
            require_rendered_output=True,
            auto_triggered=True,
        )

    # 2. Manual upload (require_rendered_output=False) accepts source.mkv raw upload,
    #    persists UPLOADED + BVID BEFORE season attachment, and keeps UPLOADED even if season fails.
    seen_state_during_season: dict[str, Any] = {}
    uploaded_video_paths: list[Path] = []

    def _fake_upload(self_uploader, req: UploadRequest, **_kwargs: Any) -> UploadResult:
        uploaded_video_paths.append(req.video_path)
        return UploadResult(bvid="BV1RAWUPLOD9", stdout_tail="投稿成功", command=["biliup"])

    def _failing_season(*_args: Any, **_kwargs: Any):
        cur = repo.get_video(video.id)
        seen_state_during_season["status"] = cur.status if cur else None
        seen_state_during_season["bvid"] = cur.bvid if cur else ""
        raise RuntimeError("模拟合集接口 502 超时")

    monkeypatch.setattr("app.pipeline.upload_orchestrator.resolve_tool_executable", lambda *_a, **_kw: str(fake_biliup))
    monkeypatch.setattr("app.pipeline.upload_orchestrator.BiliupUploader.upload", _fake_upload)
    monkeypatch.setattr("app.pipeline.upload_orchestrator.add_video_to_bilibili_season", _failing_season)
    monkeypatch.setattr("app.pipeline.upload_orchestrator.send_configured_notification", lambda *_a, **_kw: None)

    resp = start_bilibili_upload(
        repo=repo,
        config=cfg,
        worker=tracker,
        events=events,
        video_row_id=video.id,
        require_rendered_output=False,
        auto_triggered=False,
    )
    assert resp["async_started"] is True
    for t in tracker.threads:
        t.join(timeout=5.0)

    assert uploaded_video_paths == [raw_mkv]
    # BVID and UPLOADED status were ALREADY persisted before season attachment ran
    assert seen_state_during_season["status"] == VideoStatus.UPLOADED
    assert seen_state_during_season["bvid"] == "BV1RAWUPLOD9"

    final_video = repo.get_video(video.id)
    assert final_video is not None
    assert final_video.status == VideoStatus.UPLOADED
    assert final_video.bvid == "BV1RAWUPLOD9"
    assert "合集" in final_video.error_msg
    # finish_upload_tracking called exactly ONCE with matching token
    assert len(tracker.finish_calls) == 1
    assert tracker.finish_calls[0] == (video.id, tracker.active_token)


# ---------------------------------------------------------------------------
# Wave 4: Monitor, Downloader, AI Chunker, ASS Colorizer, Renderer
# ---------------------------------------------------------------------------


def test_monitor_partial_oembed_never_promotes_live_and_naive_datetime_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="Live VTB",
            channel_id="UC1234567890123456789012",
            channel_url="https://www.youtube.com/channel/UC1234567890123456789012",
        )
    )

    # 1. decide_initial_status handles naive published_at without TypeError
    now_utc = datetime(2026, 4, 1, 12, 5, 0, tzinfo=timezone.utc)
    cand = DiscoveredVideo(
        video_id="live0000001",
        title="Live Archive",
        source_url="https://www.youtube.com/watch?v=live0000001",
        published_at="2026-04-01T12:00:00",  # naive ISO timestamp
        duration_sec=1800,
        live_status="was_live",
    )
    status, cooldown_until, _reason = decide_initial_status(cand, vtb, cooldown_minutes=20, now=now_utc)
    assert status == VideoStatus.WAITING_COOLDOWN
    assert cooldown_until.endswith("Z")

    # 2. recover_live_videos must NOT promote live stream to was_live when probe returns _partial_oembed=True
    live_vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="live0000002",
        source_url="https://www.youtube.com/watch?v=live0000002",
        vtuber_id=vtb.id,
        title_orig="Ongoing Stream",
        live_status="is_live",
        status=VideoStatus.WAITING_COOLDOWN,
        cooldown_until=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
    )
    monitor = YouTubeMonitor(repo, cooldown_minutes=20, live_recheck_minutes=5)
    monkeypatch.setattr(
        monitor,
        "probe_video_metadata",
        lambda _url: {"title": "Ongoing Stream", "_partial_oembed": True},
    )
    recovered = monitor.recover_live_videos(respect_cooldown=False)
    assert recovered == []
    after = repo.get_video(live_vid.id)
    assert after is not None
    assert after.status == VideoStatus.WAITING_COOLDOWN
    assert after.live_status == "is_live"


def test_downloader_extra_args_rate_limit_and_no_intermediate_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Preserves Windows backslashes while stripping quoted dangerous flags and attached short flags
    parsed = sanitize_ytdlp_extra_args(
        r"--cache-dir D:\yt\cache --exec 'calc.exe' -o/tmp/evil.mp4 --skip-download --plugin-dirs C:\bad --retries 5"
    )
    assert parsed == ["--cache-dir", r"D:\yt\cache", "--retries", "5"]

    with pytest.raises(ValueError):
        normalize_rate_limit("0M")
    with pytest.raises(ValueError):
        normalize_rate_limit("0")
    assert normalize_rate_limit("5m/s") == "5M"

    # download() must ignore intermediate source.f137.mp4 and pick real source.mp4
    wdir = tmp_path / "dl_work"
    wdir.mkdir()
    inter = wdir / "source.f137.mp4"
    inter.write_bytes(b"intermediate-video-only")
    dl = YouTubeDownloader(DownloadConfig())

    monkeypatch.setattr(
        dl,
        "_run_download_once",
        lambda *_a, **_kw: (0, ["[download] 100%"], ""),
    )
    with pytest.raises(FileNotFoundError):
        dl.download("https://www.youtube.com/watch?v=abc12345678", wdir)

    real_mp4 = wdir / "source.mp4"

    def _simulate_mux_complete(*_a: Any, **_kw: Any):
        inter.unlink(missing_ok=True)
        real_mp4.write_bytes(b"final-merged-mp4")
        return 0, ["[download] 100%"], ""

    monkeypatch.setattr(dl, "_run_download_once", _simulate_mux_complete)
    res = dl.download("https://www.youtube.com/watch?v=abc12345678", wdir)
    assert res.video_path == real_mp4


def test_ai_chunker_host_protection_similarity_threshold_and_audio_timeout_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. If c0_s1 already matched host, unmatched c0_main from the SAME chunk must NOT be mixed into host subtitles
    doc = {
        "schema": 1,
        "rev": 0,
        "video_id": "v1",
        "subtitles": [],
        "track_meta": {"name": "Host", "zh": {"hidden": False, "style": "Main_CN"}, "ja": {"hidden": False, "style": "Main_JP"}},
        "tracks": [
            {"id": "c0_main", "name": "分片1主说话人", "_chunk_main": True, "segs": [{"t0": 0.0, "t1": 5.0, "zh": "客串台词"}]},
            {"id": "c0_s1", "name": "说话人2", "segs": [{"t0": 6.0, "t1": 10.0, "zh": "主推台词"}]},
            {"id": "c1_s1", "name": "说话人3", "segs": [{"t0": 100.0, "t1": 110.0, "zh": "另一客串"}]},
        ],
    }
    # Give c0_main and c1_s1 embeddings with cosine similarity ~0.48 (below 0.55 threshold -> must NOT merge!)
    emb_a = [1.0, 0.0]
    emb_b = [0.48, (1.0 - 0.48**2) ** 0.5]
    merged_doc, _merged_colors = consolidate_chunk_tracks(
        doc,
        track_speaker_colors={"c0_s1": ("Host", "#FF7EB6")},
        host_vtuber_name="Host",
        track_embeddings={"c0_main": emb_a, "c1_s1": emb_b},
        cluster_similarity_threshold=0.55,
    )
    assert [s["zh"] for s in merged_doc["subtitles"]] == ["主推台词"]
    remaining_texts = sorted([[s["zh"] for s in t["segs"]] for t in merged_doc["tracks"]])
    # Both unmatched non-host tracks remain separate because similarity 0.48 < 0.55
    assert remaining_texts == [["另一客串"], ["客串台词"]]

    # 2. check_span_has_audio_activity fails OPEN (True) on subprocess.TimeoutExpired
    media = tmp_path / "stream.mp4"
    media.write_bytes(b"stream")

    def _raise_timeout(*_args: Any, **_kwargs: Any):
        raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=20)

    monkeypatch.setattr("app.pipeline.ai_chunker.subprocess.run", _raise_timeout)
    assert check_span_has_audio_activity(media, start_sec=0.0, end_sec=30.0) is True


def test_renderer_ass_filename_nvenc_timeout_fallback_and_ass_style_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "source.mp4"
    ass = tmp_path / "final.ass"
    out = tmp_path / "output.mp4"
    src.write_bytes(b"video")
    ass.write_text("[Script Info]\n", encoding="utf-8")

    renderer = VideoRenderer(RenderConfig(prefer_nvenc=True))
    cmd = renderer.build_command(src, ass, out, use_nvenc=True)
    assert "-nostdin" in cmd
    assert "-sn" in cmd
    vf_arg = cmd[cmd.index("-vf") + 1]
    assert "ass=filename='" in vf_arg

    # NVENC raising TimeoutError must fall back cleanly to libx264
    called_encoders: list[str] = []

    def _fake_run_once(cmd_args: list[str], **_kwargs: Any):
        enc = cmd_args[cmd_args.index("-c:v") + 1]
        called_encoders.append(enc)
        if enc == "h264_nvenc":
            raise TimeoutError("NVENC stalled")
        tmp_target = Path(cmd_args[-1])
        tmp_target.write_bytes(b"rendered-libx264-mp4")
        return 0, []

    monkeypatch.setattr(renderer, "_run_once", _fake_run_once)
    result = renderer.render(src, ass, out, duration_sec=60.0)
    assert called_encoders == ["h264_nvenc", "libx264"]
    assert result.encoder_used == "libx264"
    assert out.is_file() and out.read_bytes() == b"rendered-libx264-mp4"

    # Legacy out-of-range StyleProfile fields clamp safely without raising ValidationError
    wild_profile = StyleProfile(fontsize_cn=9999, fontsize_jp=-5, margin_v_cn=99999, margin_v_jp=-100)
    zh_lane, ja_lane = wild_profile.resolve_lanes()
    assert 12 <= zh_lane.fontsize <= 180
    assert 12 <= ja_lane.fontsize <= 180
    assert 0 <= zh_lane.margin_v <= 600
    assert 0 <= ja_lane.margin_v <= 600
    styles_sec = build_styles_section(primary_color="#NOTHEX", profile=wild_profile)
    ass_text = render_document_to_ass(
        {
            "styles": styles_sec,
            "subtitles": [{"t0": 0.0, "t1": 2.0, "zh": "测试\r换行", "ja": "テスト"}],
        },
        profile=wild_profile,
    )
    assert "[Events]" in ass_text
    assert "\r" not in ass_text


# ---------------------------------------------------------------------------
# Wave 5: Cross-Origin Guard, Notifier & Diagnostics Secret Redaction
# ---------------------------------------------------------------------------


def test_cross_origin_guard_blocks_external_origin_and_allows_loopback(tmp_path: Path) -> None:
    _, _app, client = _make_app(tmp_path)

    # No Origin header (native desktop/curl/TestClient) -> allowed
    assert client.get("/api/system/status").status_code == 200

    # Loopback Origin -> allowed
    assert (
        client.get("/api/system/status", headers={"Origin": "http://127.0.0.1:18920"}).status_code
        == 200
    )
    assert (
        client.get("/api/system/status", headers={"Origin": "http://localhost:5173"}).status_code
        == 200
    )

    # External cross-site Origin -> blocked with 403
    evil_resp = client.get("/api/system/status", headers={"Origin": "https://evil.example"})
    assert evil_resp.status_code == 403


def test_notifier_and_diagnostics_redact_tokens_basic_auth_and_dingtalk_sign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Diagnostics redacts DingTalk &sign=... and strips Basic Auth from webhook URLs
    ding = "https://oapi.dingtalk.com/robot/send?access_token=abc123456&timestamp=1700&sign=SECRET_SIGN_XYZ"
    redacted_ding = redact_text(ding)
    assert "abc123456" not in redacted_ding
    assert "SECRET_SIGN_XYZ" not in redacted_ding

    basic_url = "https://alice:SuperSecretPass@hooks.example.com:8443/hook/token123"
    redacted_wh = redact_webhook_url(basic_url)
    assert "SuperSecretPass" not in redacted_wh
    assert "alice" not in redacted_wh
    assert redacted_wh == "https://hooks.example.com:8443/***REDACTED***"

    # Notifier redacts Telegram bot token if transport raises an error containing the URL
    secret_tok = "123456:AAH_SUPER_SECRET_BOT_TOKEN_999"

    class _FailingClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, **_kwargs: Any):
            raise httpx.ConnectError(f"failed connecting to {url}")

    monkeypatch.setattr("app.pipeline.notifier.httpx.Client", _FailingClient)
    notifier = Notifier(NotificationConfig(telegram_bot_token=secret_tok, telegram_chat_id="42"))
    with pytest.raises(RuntimeError) as exc_info:
        notifier.send("Test Title", "Test Body")
    assert secret_tok not in str(exc_info.value)
    assert "***REDACTED***" in str(exc_info.value)
