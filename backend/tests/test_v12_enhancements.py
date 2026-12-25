"""Regression tests for V1.2 enhancements:
1. Manual URL enqueue with 1-click live-stream waiting (`allow_live_wait`)
2. Review workbench custom cover (upload, video frame capture, badge styling, reset & VTB-change preservation)
3. Collab participant VTB auto-detection (aliases, @handle, channel_id), persistence, Stage 2 knowledge merge & Stage 3 voiceprint scoping
4. Pre-render disk space preflight (auto-cleanup trigger & permanent failure) + per-channel poll health & single-channel poll API
5. YouTube download controls (`DownloadConfig`, `build_command`, `extra_args` sanitization & `PUT /api/settings` validation)
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from app.config import AppConfig
from app.db.models import NonokaStatus, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import downloader as dl_mod
from app.pipeline import monitor as mon_mod
from app.pipeline import voiceprint as vp_mod
from app.pipeline.cleaner import DiskCleaner
from app.pipeline.downloader import (
    DownloadConfig,
    YouTubeDownloader,
    normalize_rate_limit,
    sanitize_ytdlp_extra_args,
)
from app.pipeline.monitor import DiscoveredVideo, YouTubeMonitor
from app.pipeline.renderer import RenderResult
from app.pipeline.upload_orchestrator import is_retryable_error
from app.pipeline.voiceprint import EMBEDDING_DIM, detect_collab_vtubers, pack_embedding
from app.worker.runner import EventHub, SerialWorker


def _make_png_bytes(color: tuple[int, int, int] = (20, 120, 220), size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_file(path: Path, color: tuple[int, int, int] = (240, 80, 140), size: tuple[int, int] = (640, 360)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="JPEG", quality=90)


def test_manual_url_enqueue_allow_live_wait_and_collab_detect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    host = repo.create_vtuber(
        VtuberCreate(
            name="星街すいせい / Suisei",
            aliases="星街, すいちゃん",
            channel_id="UC5CwaMl1eIgY8h02uZw7u8A",
            channel_url="https://www.youtube.com/@HoshimachiSuisei",
            primary_color="#3B82F6",
        )
    )
    guest = repo.create_vtuber(
        VtuberCreate(
            name="さくらみこ / Miko",
            aliases="みこち, 樱巫女",
            channel_id="UC-hM6YJuNYVAmUWxeIr9FeA",
            channel_url="https://www.youtube.com/@SakuraMiko",
            primary_color="#FF7EB6",
        )
    )

    # Ensure yt-dlp path resolves to a non-empty dummy string so probe_single_video_url is invoked
    from app.api import routes as routes_mod

    monkeypatch.setattr(routes_mod, "resolve_tool_executable", lambda tool, *a, **kw: f"stub-{tool}")
    monkeypatch.setattr(
        routes_mod,
        "probe_single_video_url",
        lambda url, **kw: (
            {
                "id": "liveWait001",
                "title": "【miComet】みこちと歌枠待機！",
                "description": "今夜は @SakuraMiko とコラボ！",
                "live_status": "is_upcoming",
                "channel_id": host.channel_id,
                "duration": 0,
            },
            "",
        ),
    )

    # 1) Without allow_live_wait -> backward-compatible HTTP 400
    r_reject = client.post(
        "/api/videos/enqueue-url",
        json={"url": "https://www.youtube.com/watch?v=liveWait001"},
    )
    assert r_reject.status_code == 400
    assert "尚未开播" in r_reject.json()["detail"]

    # 2) With allow_live_wait=True -> enqueues into WAITING_COOLDOWN + auto-detects collab VTBs
    r_wait = client.post(
        "/api/videos/enqueue-url",
        json={"url": "https://www.youtube.com/watch?v=liveWait001", "allow_live_wait": True},
    )
    assert r_wait.status_code == 201
    body = r_wait.json()
    assert body["waiting_live"] is True
    assert body["matched_vtuber"] == host.name
    assert body["video"]["status"] == VideoStatus.WAITING_COOLDOWN.value
    assert body["video"]["live_status"] == "is_upcoming"
    assert body["video"]["cooldown_until"] != ""
    assert "尚未开播" in body["video"]["error_msg"]
    assert set(body["collab_vtuber_ids"]) == {host.id, guest.id}

    # 3) Stderr-only upcoming error (empty meta) + allow_live_wait=True still works for YouTube URLs
    monkeypatch.setattr(
        routes_mod,
        "probe_single_video_url",
        lambda url, **kw: ({}, "ERROR: [youtube] liveWait002: This live event will begin in 3 hours."),
    )
    r_wait2 = client.post(
        "/api/videos/enqueue-url",
        json={
            "url": "https://www.youtube.com/watch?v=liveWait002",
            "vtuber_id": host.id,
            "allow_live_wait": True,
        },
    )
    assert r_wait2.status_code == 201
    body2 = r_wait2.json()
    assert body2["waiting_live"] is True
    assert body2["video"]["status"] == VideoStatus.WAITING_COOLDOWN.value
    assert body2["video"]["live_status"] == "is_upcoming"


def test_custom_cover_upload_frame_badge_reset_and_vtb_switch_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    v1 = repo.create_vtuber(
        VtuberCreate(
            name="VTB Alpha",
            channel_id="UC_ALPHA_00000000000001",
            channel_url="https://www.youtube.com/channel/UC_ALPHA_00000000000001",
            primary_color="#3B82F6",
            badge_text="Alpha熟肉",
        )
    )
    v2 = repo.create_vtuber(
        VtuberCreate(
            name="VTB Beta",
            channel_id="UC_BETA_000000000000002",
            channel_url="https://www.youtube.com/channel/UC_BETA_000000000000002",
            primary_color="#10B981",
            badge_text="Beta熟肉",
        )
    )

    work_dir = cfg.videos_dir / "youtube_cov001"
    _make_jpeg_file(work_dir / "source.jpg", color=(200, 50, 50))
    (work_dir / "source.mp4").write_bytes(b"fake-mp4")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="cov001",
        source_url="https://www.youtube.com/watch?v=cov001",
        vtuber_id=v1.id,
        title_orig="Cover Test",
        duration_sec=120,
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(rec.id, work_dir=str(work_dir))

    # 1) Initial review bundle includes default cover_settings
    rev = client.get(f"/api/videos/{rec.id}/review")
    assert rev.status_code == 200
    cs0 = rev.json()["cover_settings"]
    assert cs0["badge_text"] == "Alpha熟肉"
    assert cs0["accent_hex"] == "#3B82F6"
    assert cs0["position"] == "top-left"
    assert cs0["has_custom_base"] is False

    # 2) Upload custom base cover + custom badge & position
    b64_img = "data:image/png;base64," + base64.b64encode(_make_png_bytes((15, 160, 240))).decode("ascii")
    r_up = client.post(
        f"/api/videos/{rec.id}/cover",
        json={
            "mode": "upload",
            "image_base64": b64_img,
            "badge_text": "联动特辑",
            "accent_hex": "#FFAA00",
            "position": "bottom-right",
        },
    )
    assert r_up.status_code == 200
    assert r_up.json()["cover_settings"] == {
        "badge_text": "联动特辑",
        "accent_hex": "#FFAA00",
        "position": "bottom-right",
        "has_custom_base": True,
    }
    assert (work_dir / "cover_custom.jpg").is_file()
    assert (work_dir / "cover_marked.jpg").is_file()
    with Image.open(work_dir / "cover_marked.jpg") as im:
        assert im.size == (1280, 720)

    # 3) Switching vtuber_id via PATCH preserves cover_custom.jpg & position while updating badge to v2
    r_patch = client.patch(f"/api/videos/{rec.id}", json={"vtuber_id": v2.id})
    assert r_patch.status_code == 200
    assert (work_dir / "cover_custom.jpg").is_file()
    rev2 = client.get(f"/api/videos/{rec.id}/review").json()
    assert rev2["cover_settings"]["has_custom_base"] is True
    assert rev2["cover_settings"]["badge_text"] == "Beta熟肉"
    assert rev2["cover_settings"]["position"] == "bottom-right"

    # 4) Frame capture via stubbed ffmpeg subprocess
    captured_cmd: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        out_path = Path(cmd[-1])
        _make_jpeg_file(out_path, color=(40, 200, 90))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    from app.api import routes as routes_mod

    monkeypatch.setattr(routes_mod.subprocess, "run", _fake_run)
    r_frame = client.post(
        f"/api/videos/{rec.id}/cover",
        json={
            "mode": "frame",
            "timestamp_sec": 35.5,
            "frame_source": "source",
            "badge_text": "名场面",
            "position": "top-right",
        },
    )
    assert r_frame.status_code == 200
    assert "35.500" in captured_cmd
    assert r_frame.json()["cover_settings"]["has_custom_base"] is True
    assert r_frame.json()["cover_settings"]["position"] == "top-right"

    # 5) Reset removes cover_custom.jpg and restores original source.jpg + v2 default badge
    r_reset = client.post(f"/api/videos/{rec.id}/cover", json={"mode": "reset"})
    assert r_reset.status_code == 200
    assert not (work_dir / "cover_custom.jpg").exists()
    assert r_reset.json()["cover_settings"]["has_custom_base"] is False
    assert r_reset.json()["cover_settings"]["badge_text"] == "Beta熟肉"
    assert r_reset.json()["cover_settings"]["position"] == "top-left"


def test_collab_detection_knowledge_merge_and_voiceprint_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    v1 = repo.create_vtuber(
        VtuberCreate(
            name="星街すいせい",
            aliases="星街, すいちゃん",
            channel_id="UC_HOSHIMACHI_00000001",
            channel_url="https://www.youtube.com/@HoshimachiSuisei",
            primary_color="#3B82F6",
            knowledge_subject="星街, hololive",
        )
    )
    v2 = repo.create_vtuber(
        VtuberCreate(
            name="さくらみこ",
            aliases="みこち, 樱巫女",
            channel_id="UC_SAKURAMIKO_00000002",
            channel_url="https://www.youtube.com/@SakuraMiko",
            primary_color="#FF7EB6",
            knowledge_subject="樱巫女, hololive",
        )
    )
    v3 = repo.create_vtuber(
        VtuberCreate(
            name="兎田ぺこら",
            aliases="ぺこーら, 族长",
            channel_id="UC_PEKORA_000000000003",
            channel_url="https://www.youtube.com/@usadapekora",
            primary_color="#60A5FA",
            knowledge_subject="佩克拉",
        )
    )

    # Enroll voiceprints for all 3 VTubers
    for idx, vtb in enumerate((v1, v2, v3)):
        vec = [0.0] * EMBEDDING_DIM
        vec[idx] = 1.0
        repo.create_voiceprint(
            vtuber_id=vtb.id,
            sample_path=f"sample_{vtb.id}.wav",
            embedding_blob=pack_embedding(vec),
        )

    # Pure detector check (alias + @handle + channel_id)
    assert detect_collab_vtubers("今日はみこちと配信！", [v1, v2, v3], host_vtuber_id=v1.id) == [v1.id, v2.id]
    assert detect_collab_vtubers("Guest: https://youtube.com/@usadapekora", [v1, v2, v3], host_vtuber_id=v1.id) == [
        v1.id,
        v3.id,
    ]
    assert detect_collab_vtubers(f"Collab {v2.channel_id}", [v1, v2, v3], host_vtuber_id=v1.id) == [v1.id, v2.id]

    work_dir = cfg.videos_dir / "youtube_collab01"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.mp4").write_bytes(b"fake-video")
    (work_dir / "source.info.json").write_text(
        json.dumps({"title": "miComet 杂谈", "description": "联动嘉宾：みこち"}, ensure_ascii=False),
        encoding="utf-8",
    )
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="collab01",
        source_url="https://www.youtube.com/watch?v=collab01",
        vtuber_id=v1.id,
        title_orig="miComet 杂谈",
        desc_orig="联动嘉宾：みこち",
        duration_sec=120,
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec.id, work_dir=str(work_dir))

    # 1) API detect-collab endpoint
    r_det = client.post(f"/api/videos/{rec.id}/detect-collab", json={"apply": True})
    assert r_det.status_code == 200
    assert r_det.json()["collab_vtuber_ids"] == [v1.id, v2.id]

    # 2) Stage 2 merges knowledge_subject across participating VTBs (v1 + v2, deduplicating "hololive", excluding v3)
    captured_requests: list[SubtitleTaskRequest] = []
    stub_doc = {
        "video_id": "loc_1234567890ab",
        "tracks": [
            {"id": "spk_0", "segs": [{"t0": 1.0, "t1": 4.0, "ja": "おはよう", "zh": "早安"}]},
            {"id": "spk_1", "segs": [{"t0": 5.0, "t1": 8.0, "ja": "にゃっはろ", "zh": "呀哈啰"}]},
        ],
    }

    class _StubAdapter(SubtitleEngineAdapter):
        def detect(self) -> EngineDetectionResult:
            return EngineDetectionResult(status=NonokaStatus.READY, message="ok")

        def start_session(self) -> dict[str, Any]:
            return {}

        def stop_session(self) -> None:
            pass

        def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
            captured_requests.append(req)
            return {"task_id": "task_collab_1"}

        def get_task_status(self, task_id: str) -> dict[str, Any]:
            return {"task_id": task_id, "state": "completed", "progress": 1.0}

        def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
            return {"events": [], "next_cursor": after}

        def get_document(self, video_id: str) -> dict[str, Any]:
            return stub_doc

        def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def llm_complete(
            self,
            *,
            role: str,
            messages: list[dict[str, str]],
            max_tokens: int = 2048,
            temperature: float | None = None,
        ) -> dict[str, Any]:
            return {"content": ""}

    worker = SerialWorker(
        cfg,
        repo,
        EventHub(),
        ai_poll_interval_sec=0.01,
        adapter_factory=lambda: _StubAdapter(),
    )
    refreshed = repo.get_video(rec.id)
    assert refreshed is not None
    worker._run_ai_stage(refreshed)

    assert len(captured_requests) == 1
    subjects = [
        (s["name"] if isinstance(s, dict) else str(s)).strip()
        for s in captured_requests[0].knowledge_subjects
    ]
    assert subjects == ["星街", "hololive", "樱巫女"]
    assert "佩克拉" not in subjects

    # 3) Stage 3 scopes voiceprint_bank to participating VTBs (v1 + v2 only, excluding v3)
    seen_bank_vids: list[int] = []

    def _spy_resolve_collab(**kwargs: Any) -> tuple[dict[str, tuple[str, str]], dict[str, list[float]]]:
        seen_bank_vids.extend(sorted({e.vtuber_id for e in kwargs["voiceprint_bank"]}))
        return {"spk_0": (v1.name, v1.primary_color), "spk_1": (v2.name, v2.primary_color)}, {}

    from app.worker import runner as runner_mod

    monkeypatch.setattr(runner_mod, "resolve_collab_track_identities", _spy_resolve_collab)
    v_color = repo.get_video(rec.id)
    assert v_color is not None
    assert v_color.status == VideoStatus.COLORING_ASS
    worker._run_colorize(v_color)

    assert seen_bank_vids == sorted([v1.id, v2.id])
    assert v3.id not in seen_bank_vids


def test_prerender_disk_preflight_and_per_channel_poll_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    # 1) Pre-render disk preflight triggers DiskCleaner once and fails permanently without calling FFmpeg
    work_dir = cfg.videos_dir / "youtube_disk01"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.mp4").write_bytes(b"0" * 1024)
    (work_dir / "final.ass").write_text("[Script Info]\n", encoding="utf-8")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="disk01",
        source_url="https://www.youtube.com/watch?v=disk01",
        vtuber_id=None,
        title_orig="Long Stream",
        duration_sec=3600,
        status=VideoStatus.RENDERING,
    )
    repo.update_video(rec.id, work_dir=str(work_dir))

    render_called = False
    cleaner_called = 0

    class _SpyRenderer:
        def render(self, *args: Any, **kwargs: Any) -> RenderResult:
            nonlocal render_called
            render_called = True
            return RenderResult(output_path=work_dir / "output.mp4", used_nvenc=False, file_size_bytes=1)

    _Usage = namedtuple("usage", ["total", "used", "free"])
    from app.worker import runner as runner_mod

    monkeypatch.setattr(runner_mod.shutil, "disk_usage", lambda _p: _Usage(10**11, 10**11 - 50_000_000, 50_000_000))
    orig_run_policy = DiskCleaner.run_policy

    def _spy_run_policy(self: DiskCleaner) -> Any:
        nonlocal cleaner_called
        cleaner_called += 1
        return orig_run_policy(self)

    monkeypatch.setattr(DiskCleaner, "run_policy", _spy_run_policy)

    worker = SerialWorker(cfg, repo, EventHub(), renderer_factory=lambda: _SpyRenderer())  # type: ignore[arg-type]
    worker._run_render(repo.get_video(rec.id))  # type: ignore[arg-type]

    assert cleaner_called == 1
    assert render_called is False
    failed_vid = repo.get_video(rec.id)
    assert failed_vid is not None
    assert failed_vid.status == VideoStatus.FAILED
    assert "磁盘剩余空间不足" in failed_vid.error_msg
    assert failed_vid.next_retry_at == ""
    assert is_retryable_error("render", failed_vid.error_msg) is False

    # 2) Single-channel poll health (ok -> error) via /api/vtubers/{id}/poll
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="Health Check VTB",
            channel_id="UC_HEALTH_0000000000001",
            channel_url="https://www.youtube.com/channel/UC_HEALTH_0000000000001",
        )
    )

    monkeypatch.setattr(
        YouTubeMonitor,
        "fetch_rss_candidates",
        lambda self, cid: [
            DiscoveredVideo(
                video_id="newVid001",
                title="Normal Upload",
                source_url="https://www.youtube.com/watch?v=newVid001",
            ),
        ],
    )
    monkeypatch.setattr(
        YouTubeMonitor,
        "probe_video_metadata",
        lambda self, url: {"duration": 300, "live_status": "not_live", "availability": "public"},
    )

    r_ok = client.post(f"/api/vtubers/{vtb.id}/poll")
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["discovered"] == ["newVid001"]
    assert body_ok["vtuber"]["last_poll_status"] == "ok"
    assert body_ok["vtuber"]["last_poll_at"] != ""
    assert body_ok["vtuber"]["last_poll_error"] == ""

    def _boom(self: YouTubeMonitor, cid: str) -> list[DiscoveredVideo]:
        raise RuntimeError("RSS 503 Service Unavailable")

    monkeypatch.setattr(YouTubeMonitor, "fetch_rss_candidates", _boom)
    r_err = client.post(f"/api/vtubers/{vtb.id}/poll")
    assert r_err.status_code == 502
    refreshed_vtb = repo.get_vtuber(vtb.id)
    assert refreshed_vtb is not None
    assert refreshed_vtb.last_poll_status == "error"
    assert "503" in refreshed_vtb.last_poll_error


def test_youtube_download_settings_command_and_api_validation(tmp_path: Path) -> None:
    # 1) Sanitizer & rate limit normalizer
    assert normalize_rate_limit("5m/s") == "5M"
    assert normalize_rate_limit("800K") == "800K"
    assert normalize_rate_limit("") == ""
    with pytest.raises(ValueError):
        normalize_rate_limit("fast!!")

    cleaned = sanitize_ytdlp_extra_args("--sleep-requests 1 --exec 'calc.exe' -o /tmp/bad --retries=10")
    assert cleaned == ["--sleep-requests", "1", "--retries=10"]

    # 2) YouTubeDownloader.build_command generates expected -f, -S, -N, --limit-rate and safe extra_args
    dl = YouTubeDownloader(
        DownloadConfig(
            yt_dlp_bin="yt-dlp",
            max_height=720,
            max_fps=30,
            codec_preference="compact",
            audio_quality="128k",
            max_filesize_mb=600,
            concurrent_fragments=8,
            limit_rate="5M",
            extra_args="--sleep-requests 2 --exec evil.exe",
        )
    )
    cmd, _env, _four = dl.build_command("https://www.youtube.com/watch?v=abc12345678", tmp_path)
    fmt_idx = cmd.index("-f")
    fmt_expr = cmd[fmt_idx + 1]
    assert "[height<=720][fps<=30]" in fmt_expr
    assert "filesize<=510M" in fmt_expr
    assert "ba[abr<=140]/ba" in fmt_expr

    sort_idx = cmd.index("-S")
    sort_expr = cmd[sort_idx + 1]
    assert "res:720" in sort_expr
    assert "fps:30" in sort_expr
    assert "vcodec:av01,vp9" in sort_expr
    assert "+vbr" in sort_expr
    assert "+size" not in sort_expr

    assert cmd[cmd.index("-N") + 1] == "8"
    assert cmd[cmd.index("--limit-rate") + 1] == "5M"
    assert "--sleep-requests" in cmd
    assert "--exec" not in cmd
    assert "evil.exe" not in cmd

    # 3) PUT /api/settings validates, clamps, and sanitizes `download`
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    r_bad_rate = client.put("/api/settings", json={"values": {"download": {"limit_rate": "not_a_rate"}}})
    assert r_bad_rate.status_code == 400

    r_bad_codec = client.put("/api/settings", json={"values": {"download": {"codec_preference": "mpeg2"}}})
    assert r_bad_codec.status_code == 400

    r_ok = client.put(
        "/api/settings",
        json={
            "values": {
                "download": {
                    "max_height": 720,
                    "max_fps": 30,
                    "codec_preference": "compact",
                    "audio_quality": "128k",
                    "max_filesize_mb": 1200,
                    "concurrent_fragments": 99,
                    "limit_rate": "10m/s",
                    "extra_args": "--retries 5 --exec bad.bat",
                    "cookies_file": "keep_me.txt",
                }
            }
        },
    )
    assert r_ok.status_code == 200
    saved_dl = r_ok.json()["download"]
    assert saved_dl["max_height"] == 720
    assert saved_dl["max_fps"] == 30
    assert saved_dl["codec_preference"] == "compact"
    assert saved_dl["audio_quality"] == "128k"
    assert saved_dl["max_filesize_mb"] == 1200
    assert saved_dl["concurrent_fragments"] == 16
    assert saved_dl["limit_rate"] == "10M"
    assert saved_dl["extra_args"] == "--retries 5"
    assert saved_dl["cookies_file"] == "keep_me.txt"


def test_audit_regression_fixes_cover_ascii_collab_settings_and_compact_sort(tmp_path: Path) -> None:
    from PIL import Image
    from app.pipeline.voiceprint import is_vtuber_mentioned
    from app.worker.runner import SerialWorker

    # 1) Compact codec with max_height=0 preserves `res` before `+vbr` (no 144p / 48k audio downgrade)
    dl_unbounded = YouTubeDownloader(
        DownloadConfig(yt_dlp_bin="yt-dlp", max_height=0, codec_preference="compact", audio_quality="best")
    )
    cmd_u, _env_u, _four_u = dl_unbounded.build_command("https://www.youtube.com/watch?v=abc12345678", tmp_path)
    sort_u = cmd_u[cmd_u.index("-S") + 1]
    assert sort_u.startswith("res,")
    assert "+vbr" in sort_u
    assert "+size" not in sort_u

    # 2) ASCII aliases use alphanumeric boundaries so short English names don't match inside words
    assert not is_vtuber_mentioned("Ame", "Final game camera showcase", aliases="Ina, Rei")
    assert is_vtuber_mentioned("Ame", "Collab with Ame & Ina tonight!", aliases="Ina")
    assert is_vtuber_mentioned("星街すいせい", "【歌枠】すいせいと一緒に歌う", aliases="すいせい")

    # 3) Structured settings reject non-dict payloads, template PATCH ignores stray keys, cookie clear resets external path
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    assert client.put("/api/settings", json={"values": {"monitor": "bad"}}).status_code == 400
    assert client.put("/api/settings", json={"values": {"download": None}}).status_code == 400
    assert client.get("/api/system/status").status_code == 200

    tpls = client.get("/api/publish-templates").json()
    assert tpls
    r_tpl = client.patch(
        f"/api/publish-templates/{tpls[0]['id']}",
        json={"title_prefix": "【测试】", "collab_vtuber_ids": [1, 2]},
    )
    assert r_tpl.status_code == 200
    assert r_tpl.json()["title_prefix"] == "【测试】"

    ext_cookie = tmp_path / "external_yt.txt"
    ext_cookie.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tval\n", encoding="utf-8")
    client.put("/api/settings", json={"values": {"download": {"cookies_file": str(ext_cookie)}}})
    r_clear = client.delete("/api/settings/cookies/youtube")
    assert r_clear.status_code == 200
    assert r_clear.json()["configured"] is False
    assert client.get("/api/settings/cookies/status").json()["youtube"]["configured"] is False

    # 4) Stage 5 post-processing preserves custom cover (`cover_custom.jpg`) and `cover_settings.json`
    repo = app.state.repo
    work_dir = cfg.videos_dir / "youtube_covkeep1"
    work_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (640, 360), color=(20, 20, 220)).save(work_dir / "source.jpg", format="JPEG")
    Image.new("RGB", (640, 360), color=(220, 20, 20)).save(work_dir / "cover_custom.jpg", format="JPEG")
    (work_dir / "cover_settings.json").write_text(
        '{"badge_text": "", "accent_hex": "#00FF00", "position": "bottom-right"}',
        encoding="utf-8",
    )
    vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="covkeep1",
        source_url="https://www.youtube.com/watch?v=covkeep1",
        vtuber_id=None,
        title_orig="Original Title",
        status=VideoStatus.POST_PROCESSING,
    )
    vid = repo.update_video(
        vid.id,
        title_zh="自定义标题",
        desc_zh="自定义简介\nhttps://www.youtube.com/watch?v=covkeep1",
        work_dir=str(work_dir),
    )
    assert vid is not None
    worker: SerialWorker = app.state.worker
    assert worker._run_post_processing(vid) is True
    with Image.open(work_dir / "cover_marked.jpg") as im:
        r_px, g_px, b_px = im.getpixel((im.width // 2, im.height // 2))
    assert r_px > 180 and b_px < 60

    # 5) Cancel requested during post-processing transitions to SKIPPED and does NOT leak `_cancel_requested`
    vid2 = repo.update_video(vid.id, status=VideoStatus.POST_PROCESSING)
    assert vid2 is not None
    worker._cancel_requested.add(vid2.id)
    assert worker._run_post_processing(vid2) is True
    after_cancel = repo.get_video(vid2.id)
    assert after_cancel is not None and after_cancel.status == VideoStatus.SKIPPED
    assert vid2.id not in worker._cancel_requested

