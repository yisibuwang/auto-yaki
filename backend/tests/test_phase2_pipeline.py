"""Phase 2 tests: ASS colorizer, FFmpeg renderer, metadata/cover badge, disk cleaner, and full worker loop."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from app.config import AppConfig
from app.db.models import CleanupMode, CleanupPolicy, NonokaStatus, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline.ass_colorizer import (
    colorize_document,
    hex_to_ass_color,
    render_document_to_ass,
    render_document_to_srt,
    sample_subtitle_lines,
)
from app.pipeline.cleaner import DiskCleaner
from app.pipeline.metadata import render_cover_badge, translate_metadata
from app.pipeline.renderer import RenderConfig, RenderResult, VideoRenderer, escape_ffmpeg_filter_path
from app.worker.runner import EventHub, SerialWorker


def _sample_edit_document() -> dict[str, Any]:
    return {
        "schema": 1,
        "rev": 2,
        "video_id": "ay_youtube_vid1",
        "title": "Sample Stream",
        "subtitles": [
            {"t0": 0.2, "t1": 2.4, "ja": "こんちゃー！", "zh": "大家好呀！"},
            {"t0": 3.0, "t1": 5.5, "ja": "今日も歌うよ", "zh": "今天也要唱歌哦"},
        ],
        "track_meta": {
            "name": "说话人 s0",
            "ja": {"hidden": False, "style": "origin"},
            "zh": {"hidden": False, "style": "cn"},
        },
        "tracks": [
            {
                "id": "diar1",
                "name": "说话人 s1",
                "ja": {"hidden": False, "style": "origin"},
                "zh": {"hidden": False, "style": "cn"},
                "segs": [{"t0": 2.5, "t1": 3.8, "ja": "よろしくね", "zh": "请多关照"}],
            }
        ],
        "effects": [],
        "styles": "",
    }


def test_ass_colorizer_and_exports() -> None:
    assert hex_to_ass_color("#FF7EB6") == "&H00B67EFF"
    doc = _sample_edit_document()
    colored = colorize_document(
        doc,
        main_speaker_name="星街测试",
        primary_color="#38BDF8",
        secondary_color="#F472B6",
        track_speaker_colors={"diar1": ("联动嘉宾", "#A78BFA")},
    )
    assert colored["track_meta"]["name"] == "星街测试"
    assert colored["track_meta"]["zh"]["style"] == "Main_CN"
    assert colored["tracks"][0]["name"] == "联动嘉宾"
    assert colored["tracks"][0]["zh"]["style"] == "Spk_diar1_CN"
    assert "&H00F8BD38" in colored["styles"]
    assert "&H00FA8BA7" in colored["styles"]

    ass_text = render_document_to_ass(colored, title="Test")
    assert "[Script Info]" in ass_text
    assert "[V4+ Styles]" in ass_text
    assert "[Events]" in ass_text
    assert "Dialogue: 1,0:00:00.20,0:00:02.40,Main_CN,星街测试,0,0,0,,大家好呀！" in ass_text
    assert "Spk_diar1_CN,联动嘉宾" in ass_text

    srt_text = render_document_to_srt(colored, bilingual=True)
    assert "00:00:00,200 --> 00:00:02,400" in srt_text
    assert "大家好呀！\nこんちゃー！" in srt_text

    samples = sample_subtitle_lines(colored, max_samples=2)
    assert len(samples) == 2


def test_cover_badge_and_metadata_translation(tmp_path: Path) -> None:
    src_img = tmp_path / "source.jpg"
    Image.new("RGB", (640, 480), (40, 80, 140)).save(src_img, format="JPEG")
    out_img = tmp_path / "cover_marked.jpg"
    render_cover_badge(src_img, out_img, badge_text="AI熟肉", accent_hex="#FF7EB6")
    assert out_img.is_file()
    with Image.open(out_img) as check:
        assert check.size == (1280, 720)

    # Fallback mode (adapter=None) still produces compliant title & description
    meta = translate_metadata(
        orig_title="【歌枠】夜更かしカラオケ",
        orig_desc="Original desc",
        source_url="https://www.youtube.com/watch?v=vid1",
        author="TestVTB",
        published_at="2026-12-16",
        vtuber_name="测试酱",
        adapter=None,
    )
    assert meta.title_zh.startswith("【AI熟肉】")
    assert "https://www.youtube.com/watch?v=vid1" in meta.desc_zh
    assert "AI 辅助听译" in meta.desc_zh


def test_renderer_command_builder_and_real_ffmpeg_burn(tmp_path: Path) -> None:
    escaped = escape_ffmpeg_filter_path(Path(r"E:\videos\test\final.ass"))
    assert r"\:" in escaped and "\\" not in escaped.replace(r"\:", "")

    renderer = VideoRenderer(RenderConfig(prefer_nvenc=True, crf=21))
    cmd_nv = renderer.build_command(tmp_path / "in.mp4", tmp_path / "sub.ass", tmp_path / "out.mp4", use_nvenc=True)
    assert "h264_nvenc" in cmd_nv
    cmd_sw = renderer.build_command(tmp_path / "in.mp4", tmp_path / "sub.ass", tmp_path / "out.mp4", use_nvenc=False)
    assert "libx264" in cmd_sw

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")

    # Generate a tiny 1-second synthetic mp4 and burn ASS subtitles via real ffmpeg (software fallback safe)
    src_mp4 = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-shortest",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src_mp4),
        ],
        check=True,
        capture_output=True,
    )
    ass_path = tmp_path / "final.ass"
    colored = colorize_document(_sample_edit_document(), main_speaker_name="测试", primary_color="#FF7EB6")
    ass_path.write_text(render_document_to_ass(colored), encoding="utf-8-sig")

    out_mp4 = tmp_path / "output.mp4"
    real_renderer = VideoRenderer(RenderConfig(prefer_nvenc=False, preset="ultrafast"))
    res = real_renderer.render(src_mp4, ass_path, out_mp4, duration_sec=1.0)
    assert res.output_path.is_file()
    assert res.size_bytes > 0
    assert res.encoder_used == "libx264"


def test_flexible_disk_cleaner_policies_and_api(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    def _seed_uploaded_video(vid: str, size_bytes: int, keep_forever: bool, updated_at: str) -> int:
        wdir = cfg.videos_dir / f"youtube_{vid}"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "source.mp4").write_bytes(b"x" * size_bytes)
        (wdir / "output.mp4").write_bytes(b"y" * size_bytes)
        (wdir / "final.ass").write_text("[Script Info]\n", encoding="utf-8")
        (wdir / "final.srt").write_text("1\n", encoding="utf-8")
        (wdir / "source.info.json").write_text("{}", encoding="utf-8")
        rec, _ = repo.upsert_discovered_video(
            platform="youtube",
            video_id=vid,
            source_url=f"https://www.youtube.com/watch?v={vid}",
            vtuber_id=None,
            status=VideoStatus.UPLOADED,
            keep_forever=keep_forever,
        )
        repo.update_video(rec.id, work_dir=str(wdir))
        with repo.db.transaction() as conn:
            conn.execute("UPDATE videos SET updated_at = ? WHERE id = ?", (updated_at, rec.id))
        return rec.id

    id_pinned = _seed_uploaded_video("vid_pinned", 2000, True, "2026-01-01T00:00:00Z")
    id_old = _seed_uploaded_video("vid_old", 2000, False, "2026-01-02T00:00:00Z")
    id_new = _seed_uploaded_video("vid_new", 2000, False, "2026-12-15T00:00:00Z")

    cleaner = DiskCleaner(repo, cfg.videos_dir)

    # 1) KEEP_FOREVER deletes nothing
    repo.set_setting("cleanup_policy", CleanupPolicy(mode=CleanupMode.KEEP_FOREVER).model_dump())
    rep_keep = cleaner.run_policy()
    assert rep_keep.freed_bytes == 0
    assert (cfg.videos_dir / "youtube_vid_old" / "source.mp4").is_file()

    # 2) MAX_SIZE_GB (tiny cap so FIFO cleans oldest unpinned video first, leaving pinned untouched)
    tiny_gb = 6000 / (1024**3)  # total is ~12000 bytes; limit ~6000 bytes -> frees vid_old & vid_new, keeps vid_pinned
    repo.set_setting(
        "cleanup_policy",
        CleanupPolicy(mode=CleanupMode.MAX_SIZE_GB, max_size_gb=tiny_gb, target_watermark_ratio=0.85).model_dump(),
    )
    rep_size = cleaner.run_policy()
    assert id_old in rep_size.cleaned_video_ids
    assert id_pinned not in rep_size.cleaned_video_ids
    # Pinned video kept intact; cleaned video retains lightweight archives
    assert (cfg.videos_dir / "youtube_vid_pinned" / "source.mp4").is_file()
    assert not (cfg.videos_dir / "youtube_vid_old" / "source.mp4").is_file()
    assert (cfg.videos_dir / "youtube_vid_old" / "final.ass").is_file()
    assert (cfg.videos_dir / "youtube_vid_old" / "final.srt").is_file()
    assert (cfg.videos_dir / "youtube_vid_old" / "source.info.json").is_file()
    assert repo.get_video(id_old).status == VideoStatus.CLEANED

    # 3) Storage summary API returns cleanly
    resp = client.get("/api/storage")
    assert resp.status_code == 200
    assert resp.json()["archive_bytes"] > 0
    assert id_new >= 1


class _FakeAdapter(SubtitleEngineAdapter):
    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.saved_doc: dict[str, Any] | None = None
        self.started_sessions = 0
        self.stopped_sessions = 0

    def detect(self) -> EngineDetectionResult:
        if not self.ready:
            return EngineDetectionResult(status=NonokaStatus.NOT_INSTALLED, message="Not installed")
        return EngineDetectionResult(status=NonokaStatus.READY, message="Ready")

    def start_session(self) -> dict[str, Any]:
        self.started_sessions += 1
        return {"schema": 1}

    def stop_session(self) -> None:
        self.stopped_sessions += 1

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        return {"task_id": "fake-task-1", "state": "queued"}

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id, "state": "completed", "stage": "final-srt", "progress": 1.0}

    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        return {"events": [{"cursor": 1, "type": "log", "message": "done"}]}

    def get_document(self, video_id: str) -> dict[str, Any]:
        return _sample_edit_document()

    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        self.saved_doc = document
        return {**document, "rev": int(document.get("rev", 0)) + 1}

    def llm_complete(self, *, role: str, messages: list[dict[str, str]], max_tokens: int = 2048, temperature: float | None = None) -> dict[str, Any]:
        return {"content": json.dumps({"title_zh": "深夜歌回精选", "summary_zh": "超好听的深夜歌回切片！"})}


class _FakeRenderer(VideoRenderer):
    def render(self, input_video: Path, ass_path: Path, output_video: Path, *, duration_sec: float = 0.0, on_progress=None) -> RenderResult:
        output_video.write_bytes(b"rendered-mp4")
        return RenderResult(output_path=output_video, encoder_used="h264_nvenc", size_bytes=12)


def test_serial_worker_gatekeeper_and_full_ai_pipeline(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    events = EventHub()

    vtb = repo.create_vtuber(
        VtuberCreate(
            name="星街测试",
            channel_id="UC_FAKE",
            channel_url="https://www.youtube.com/channel/UC_FAKE",
            primary_color="#38BDF8",
            badge_text="AI歌回",
        )
    )
    wdir = cfg.videos_dir / "youtube_clip1"
    wdir.mkdir(parents=True)
    (wdir / "source.mp4").write_bytes(b"raw-video")
    Image.new("RGB", (640, 360), (20, 30, 50)).save(wdir / "source.jpg", format="JPEG")
    (wdir / "source.info.json").write_text(json.dumps({"title": "歌枠", "uploader": "星街测试"}), encoding="utf-8")

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="clip1",
        source_url="https://www.youtube.com/watch?v=clip1",
        vtuber_id=vtb.id,
        title_orig="歌枠",
        duration_sec=600,
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec.id, work_dir=str(wdir))

    # 1) Gatekeeper test: when Nonoka is NOT installed, worker blocks without failing video
    blocked_adapter = _FakeAdapter(ready=False)
    worker_blocked = SerialWorker(
        cfg, repo, events, ai_poll_interval_sec=0.01, adapter_factory=lambda: blocked_adapter
    )
    assert worker_blocked.run_once() is False
    assert repo.get_video(rec.id).status == VideoStatus.QUEUED_AI

    # 2) Full pipeline execution when Nonoka is READY
    ready_adapter = _FakeAdapter(ready=True)
    worker = SerialWorker(
        cfg,
        repo,
        events,
        ai_poll_interval_sec=0.01,
        adapter_factory=lambda: ready_adapter,
        renderer_factory=lambda: _FakeRenderer(),
    )
    # AI -> COLORING_ASS -> RENDERING -> POST_PROCESSING -> PENDING_REVIEW
    assert worker.run_once() is True
    assert repo.get_video(rec.id).status == VideoStatus.COLORING_ASS
    assert worker.run_once() is True
    assert repo.get_video(rec.id).status == VideoStatus.RENDERING
    assert worker.run_once() is True
    assert repo.get_video(rec.id).status == VideoStatus.POST_PROCESSING
    assert worker.run_once() is True
    final_rec = repo.get_video(rec.id)
    assert final_rec.status == VideoStatus.PENDING_REVIEW
    assert final_rec.title_zh == "【AI熟肉】星街测试｜深夜歌回精选"
    assert (wdir / "final.ass").is_file()
    assert (wdir / "final.srt").is_file()
    assert (wdir / "output.mp4").is_file()
    assert (wdir / "cover_marked.jpg").is_file()
    assert ready_adapter.started_sessions == ready_adapter.stopped_sessions

    # Review API serves bundle & cover image
    client = TestClient(app)
    rev = client.get(f"/api/videos/{rec.id}/review")
    assert rev.status_code == 200
    assert rev.json()["files"]["cover_marked.jpg"] is True
    assert len(rev.json()["samples"]) > 0
    img_resp = client.get(f"/api/videos/{rec.id}/media/cover_marked.jpg")
    assert img_resp.status_code == 200
