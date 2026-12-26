"""Tests for Phase 5 features:
1. Dual external AI backend (Nonoka Sub X vs standalone FineSub CLI)
2. Nonoka Home Library (`library.json`) registration, fingerprint, and open-in-Nonoka API
3. YouTube channel URL/@handle auto-resolver & monitor baseline/live-stream handling
4. Optional blank cover badge (`badge_text=""`) producing clean 16:9 covers
5. Nonoka global translation model bidirectional sync API (`GET/PUT /api/system/nonoka-settings`)
6. Bilibili Publish Templates CRUD, placeholders, partitions, and upload overrides
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.finesub_adapter import FinesubDetector, parse_srt_to_edit_document
from app.adapters.nonoka_library import (
    compute_nonoka_fingerprint,
    generate_nonoka_media_id,
    is_valid_nonoka_media_id,
    register_in_nonoka_library,
)
from app.config import AppConfig
from app.db.models import NonokaStatus, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline.metadata import build_compliant_description, render_cover_badge
from app.pipeline.monitor import DiscoveredVideo, YouTubeMonitor, resolve_youtube_channel


def test_finesub_detector_srt_parser_and_engine_switch(tmp_path: Path) -> None:
    # 1) Missing CLI -> NOT_INSTALLED
    det_missing = FinesubDetector(cli_override=str(tmp_path / "missing_finesub.exe")).detect()
    assert det_missing.status == NonokaStatus.NOT_INSTALLED
    assert det_missing.can_run_ai is False

    # 2) Valid CLI in work_dir/.venv/Scripts/finesub.exe -> READY
    fs_dir = tmp_path / "finesub_repo"
    fake_cli = fs_dir / ".venv" / "Scripts" / "finesub.exe"
    fake_cli.parent.mkdir(parents=True, exist_ok=True)
    fake_cli.write_bytes(b"stub")
    det_ok = FinesubDetector(work_dir_override=fs_dir).detect()
    assert det_ok.status == NonokaStatus.READY
    assert det_ok.can_run_ai is True
    assert str(fake_cli) in det_ok.python_path

    # 3) Bilingual + monolingual SRT parsing into unified EditDocument
    srt_text = (
        "1\n"
        "00:00:01,500 --> 00:00:03,250\n"
        "晚上好呀！\n"
        "こんばんは！\n\n"
        "2\n"
        "00:00:04,000 --> 00:00:06,000\n"
        "只有一行字幕\n"
    )
    doc = parse_srt_to_edit_document(srt_text, video_id="loc_0123456789ab", title="Test Clip")
    assert doc["video_id"] == "loc_0123456789ab"
    assert len(doc["subtitles"]) == 2
    assert doc["subtitles"][0]["t0"] == pytest.approx(1.5)
    assert doc["subtitles"][0]["t1"] == pytest.approx(3.25)
    assert doc["subtitles"][0]["zh"] == "晚上好呀！"
    assert doc["subtitles"][0]["ja"] == "こんばんは！"
    assert doc["subtitles"][1]["zh"] == "只有一行字幕"
    assert doc["subtitles"][1]["ja"] == ""

    # 4) Switching engine_backend via /api/settings updates /api/system/status
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    res = client.put(
        "/api/settings",
        json={"values": {"engine_backend": "finesub", "finesub": {"work_dir": str(fs_dir)}}},
    )
    assert res.status_code == 200
    st = client.get("/api/system/status").json()
    assert st["engine_backend"] == "finesub"
    assert st["can_run_ai"] is True
    assert st["finesub_detection"]["status"] == "READY"
    assert st["nonoka"]["status"] == "READY"


def test_nonoka_library_registration_fingerprint_and_open_api(tmp_path: Path) -> None:
    # 1) ID format validation (`loc_` + 12 hex chars)
    mid = generate_nonoka_media_id()
    assert is_valid_nonoka_media_id(mid) is True
    assert len(mid) == 16
    assert is_valid_nonoka_media_id("ay_youtube_abc") is False
    assert is_valid_nonoka_media_id("loc_zzzzzzzzzzzz") is False

    # 2) Fingerprint exact compatibility: sha256(ascii(size) + first_2MB + last_2MB)
    media = tmp_path / "source.mp4"
    payload = b"hello-nonoka-video-bytes"
    media.write_bytes(payload)
    expected_fp = hashlib.sha256(str(len(payload)).encode("ascii") + payload + payload).hexdigest()
    assert compute_nonoka_fingerprint(media) == expected_fp

    # 3) Register in library.json + resized thumbnail + deduplication on re-register
    nonoka_data = tmp_path / "nonoka_data"
    thumb_src = tmp_path / "source.jpg"
    Image.new("RGB", (1920, 1080), (60, 120, 200)).save(thumb_src, format="JPEG")

    entry1 = register_in_nonoka_library(
        nonoka_data_dir=nonoka_data,
        media_path=media,
        media_id=mid,
        title="原标题",
        duration_sec=125.5,
        thumbnail_source=thumb_src,
        ffprobe_bin="nonexistent_ffprobe_binary",
    )
    assert entry1["id"] == mid
    assert entry1["documentAvailable"] is True
    assert entry1["thumbnailAvailable"] is True
    thumb_dest = nonoka_data / "thumbnails" / f"{mid}.jpg"
    assert thumb_dest.is_file()
    with Image.open(thumb_dest) as im:
        assert im.width <= 640 and im.height <= 360

    # Re-registering with updated Chinese title deduplicates in place
    entry2 = register_in_nonoka_library(
        nonoka_data_dir=nonoka_data,
        media_path=media,
        media_id=mid,
        title="【AI熟肉】更新后的中文标题",
        duration_sec=125.5,
        thumbnail_source=thumb_src,
        ffprobe_bin="nonexistent_ffprobe_binary",
    )
    assert entry2["title"] == "【AI熟肉】更新后的中文标题"
    entries = json.loads((nonoka_data / "library.json").read_text(encoding="utf-8"))
    assert len(entries) == 1
    assert entries[0]["title"] == "【AI熟肉】更新后的中文标题"

    # 4) API endpoint POST /api/videos/{id}/open-in-nonoka syncs library.json
    cfg = AppConfig(data_dir=tmp_path / "app_data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    repo.set_setting("nonoka", {"data_dir": str(nonoka_data), "desktop_exe": ""})

    wdir = cfg.videos_dir / "youtube_demo99"
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "source.mp4").write_bytes(b"video-content-99")
    thumb_src.replace(wdir / "source.jpg")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="demo99",
        source_url="https://www.youtube.com/watch?v=demo99",
        vtuber_id=None,
        title_orig="Demo Stream",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(rec.id, work_dir=str(wdir), title_zh="【AI熟肉】演示切片")

    client = TestClient(app)
    resp = client.post(f"/api/videos/{rec.id}/open-in-nonoka")
    assert resp.status_code == 200
    body = resp.json()
    assert body["registered"] is True
    assert is_valid_nonoka_media_id(body["nonoka_media_id"])
    assert repo.get_video(rec.id).nonoka_video_id == body["nonoka_media_id"]
    lib = json.loads((nonoka_data / "library.json").read_text(encoding="utf-8"))
    assert any(item["id"] == body["nonoka_media_id"] and item["title"] == "【AI熟肉】演示切片" for item in lib)


def test_youtube_channel_resolver_and_monitor_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample_cid = "UC5CwaMl1eIgY8h02uZw7u8A"

    class _FakeResp:
        def __init__(self, text: str, status_code: int = 200) -> None:
            self.text = text
            self.status_code = status_code

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> _FakeResp:
            html_doc = (
                f'<html><head><link rel="canonical" href="https://www.youtube.com/channel/{sample_cid}">'
                f'<meta property="og:title" content="Suisei Channel"></head></html>'
            )
            return _FakeResp(html_doc, 200)

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    # Direct /channel/UC... URL
    r1 = resolve_youtube_channel(f"https://www.youtube.com/channel/{sample_cid}")
    assert r1["channel_id"] == sample_cid
    assert r1["name"] == "Suisei Channel"

    # @handle URL resolved via canonical link
    r2 = resolve_youtube_channel("https://www.youtube.com/@HoshimachiSuisei")
    assert r2["channel_id"] == sample_cid
    assert r2["channel_url"] == f"https://www.youtube.com/channel/{sample_cid}"
    assert r2["name"] == "Suisei Channel"

    # Monitor baseline protection & live stream deferral
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="Suisei",
            channel_id=sample_cid,
            channel_url=f"https://www.youtube.com/channel/{sample_cid}",
        )
    )
    # Pin vtuber created_at to 2026-12-16T12:00:00Z
    with repo.db.transaction() as conn:
        conn.execute("UPDATE vtubers SET created_at = ? WHERE id = ?", ("2026-12-16T12:00:00Z", vtb.id))
    vtb = repo.get_vtuber(vtb.id)
    assert vtb is not None

    monitor = YouTubeMonitor(repo, cooldown_minutes=0)
    monkeypatch.setattr(
        monitor,
        "fetch_rss_candidates",
        lambda cid: [
            # Old video from months ago -> ignored by baseline protection
            DiscoveredVideo(
                video_id="old_vid_001",
                title="Old Video",
                source_url="https://www.youtube.com/watch?v=old_vid_001",
                published_at="2026-06-01T00:00:00Z",
            ),
            # Currently live stream -> deferred (not inserted as SKIPPED!)
            DiscoveredVideo(
                video_id="live_vid_002",
                title="Live Now",
                source_url="https://www.youtube.com/watch?v=live_vid_002",
                published_at="2026-12-16T12:30:00Z",
            ),
            # Fresh normal clip -> enqueued!
            DiscoveredVideo(
                video_id="new_vid_003",
                title="New Clip",
                source_url="https://www.youtube.com/watch?v=new_vid_003",
                published_at="2026-12-16T12:45:00Z",
            ),
        ],
    )
    monkeypatch.setattr(
        monitor,
        "probe_video_metadata",
        lambda url: (
            {"live_status": "is_live", "availability": "public", "duration": 0}
            if "live_vid_002" in url
            else {"live_status": "not_live", "availability": "public", "duration": 180}
        ),
    )

    inserted = monitor.poll_vtuber(vtb, probe_metadata=True)
    assert inserted == ["new_vid_003"]
    assert repo.get_video_by_external_id("youtube", "old_vid_001") is None
    assert repo.get_video_by_external_id("youtube", "live_vid_002") is None
    assert repo.get_video_by_external_id("youtube", "new_vid_003").status == VideoStatus.QUEUED_DOWNLOAD


def test_blank_cover_badge_draws_nothing_and_vtuber_clearing_persists(tmp_path: Path) -> None:
    # Solid blue 16:9 image
    src = tmp_path / "solid.jpg"
    Image.new("RGB", (1280, 720), (30, 90, 180)).save(src, format="JPEG", quality=98)

    clean_out = tmp_path / "clean.jpg"
    render_cover_badge(src, clean_out, badge_text="", accent_hex="#FF0055")
    with Image.open(clean_out) as im:
        assert im.size == (1280, 720)
        # Pixel inside where top-left badge pill would normally sit stays pure blue (~30, 90, 180)
        r, g, b = im.getpixel((90, 60))
        assert abs(r - 30) < 10 and abs(g - 90) < 10 and abs(b - 180) < 10

    badged_out = tmp_path / "badged.jpg"
    render_cover_badge(src, badged_out, badge_text="AI熟肉", accent_hex="#FF0055")
    with Image.open(badged_out) as im:
        r2, g2, b2 = im.getpixel((90, 60))
        assert r2 > 180  # Bright pink/red pill drawn over the blue background

    # API default badge_text is "" and PATCH can explicitly clear an existing badge to ""
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    v = client.post(
        "/api/vtubers",
        json={"name": "洁净封面VTB", "channel_id": "UC_CLEAN_001", "channel_url": "https://www.youtube.com/channel/UC_CLEAN_001"},
    ).json()
    assert v["badge_text"] == ""

    v2 = client.patch(f"/api/vtubers/{v['id']}", json={"badge_text": "歌回"}).json()
    assert v2["badge_text"] == "歌回"
    v3 = client.patch(f"/api/vtubers/{v['id']}", json={"badge_text": ""}).json()
    assert v3["badge_text"] == ""


def test_publish_templates_crud_placeholders_and_upload_overrides(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Bilibili partitions & auto-seeded default publish template
    parts = client.get("/api/bilibili/partitions")
    assert parts.status_code == 200
    tids = {p["tid"] for p in parts.json()}
    assert {21, 27, 31}.issubset(tids)

    tpls = client.get("/api/publish-templates").json()
    assert len(tpls) == 1
    assert tpls[0]["is_default"] is True

    # 2) Create custom publish template and switch default
    created = client.post(
        "/api/publish-templates",
        json={
            "name": "歌回专用模板",
            "title_prefix": "【AI熟肉/歌回】",
            "desc_template": "{summary}\n主播：{vtuber_name}\n原标题：{orig_title}\n时间：{published_at}\n链接：{source_url}",
            "bili_tid": 31,
            "bili_tags": ["VTuber", "歌回", "翻唱"],
            "publish_mode": "scheduled",
            "delay_hours": 6,
            "is_default": True,
        },
    )
    assert created.status_code == 201
    custom = created.json()
    assert custom["bili_tid"] == 31
    assert custom["is_default"] is True

    # Previous default should now be non-default
    all_tpls = client.get("/api/publish-templates").json()
    defaults = [t for t in all_tpls if t["is_default"]]
    assert len(defaults) == 1 and defaults[0]["id"] == custom["id"]

    # 3) Description template placeholder rendering + mandatory source_url safeguard
    rendered = build_compliant_description(
        "超燃深夜歌回！",
        source_url="https://www.youtube.com/watch?v=song1",
        author="Suisei",
        published_at="2026-12-16",
        orig_title="【歌枠】Midnight",
        vtuber_name="星街彗星",
        desc_template=custom["desc_template"],
    )
    assert "超燃深夜歌回！" in rendered
    assert "主播：星街彗星" in rendered
    assert "https://www.youtube.com/watch?v=song1" in rendered

    # Even if user omits {source_url} in template, compliance appends it automatically
    safeguarded = build_compliant_description(
        "简介",
        source_url="https://www.youtube.com/watch?v=song2",
        author="A",
        published_at="2026-12-16",
        orig_title="T",
        desc_template="自定义无链接模板：{summary}",
    )
    assert "https://www.youtube.com/watch?v=song2" in safeguarded

    # 4) Upload API accepts tid & tags overrides from selected template
    repo = app.state.repo
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="tpl_vid_1",
        source_url="https://www.youtube.com/watch?v=tpl_vid_1",
        vtuber_id=None,
        status=VideoStatus.PENDING_REVIEW,
    )
    up = client.post(
        f"/api/videos/{rec.id}/upload",
        json={"publish_mode": "private", "tid": 31, "tags": ["VTuber", "歌回"], "dry_run": True},
    )
    assert up.status_code == 200
    cmd = up.json()["command"]
    assert "--tid" in cmd and cmd[cmd.index("--tid") + 1] == "31"
    assert "--tag" in cmd and "歌回" in cmd[cmd.index("--tag") + 1]

    # 5) Delete custom template
    assert client.delete(f"/api/publish-templates/{custom['id']}").status_code == 200


def test_nonoka_settings_sync_api_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters import nonoka_sidecar

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    saved_keys: dict[str, Any] = {}

    def _fake_detect(self: Any) -> Any:
        from app.adapters.base import EngineDetectionResult
        return EngineDetectionResult(status=NonokaStatus.READY, message="Ready")

    def _fake_start(self: Any) -> dict[str, Any]:
        return {"schema": 1}

    def _fake_stop(self: Any) -> None:
        return None

    def _fake_get_settings(self: Any) -> dict[str, Any]:
        return {
            "llmReady": True,
            "modelRouting": {
                "providers": [
                    {
                        "id": "local-agy",
                        "label": "本地 Antigravity (本地 CLI)",
                        "available": True,
                        "models": [{"id": "gemini-4-neon", "label": "Gemini 4 Neon via agy · gemini-4-neon"}],
                    }
                ],
                "defaultRoute": {"provider": "local-agy", "model": "gemini-4-neon"},
                "taskRoutes": {},
            },
        }

    def _fake_update_keys(self: Any, keys: dict[str, Any]) -> dict[str, Any]:
        saved_keys.update(keys)
        return {"llmReady": True, "updated": list(keys.keys())}

    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "detect", _fake_detect)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "start_session", _fake_start)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "stop_session", _fake_stop)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "get_settings", _fake_get_settings)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "update_settings_keys", _fake_update_keys)

    g = client.get("/api/system/nonoka-settings")
    assert g.status_code == 200
    assert g.json()["modelRouting"]["defaultRoute"]["provider"] == "local-agy"
    assert g.json()["modelRouting"]["defaultRoute"]["model"] == "gemini-4-neon"

    p = client.put(
        "/api/system/nonoka-settings",
        json={"keys": {"LLM_DEFAULT_PROVIDER": "gemini", "LLM_DEFAULT_MODEL": "gemini-2.5-pro"}},
    )
    assert p.status_code == 200
    assert saved_keys["LLM_DEFAULT_PROVIDER"] == "gemini"
    assert saved_keys["LLM_DEFAULT_MODEL"] == "gemini-2.5-pro"


def test_developer_mode_gate_and_local_video_import_workflow(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Default status reports V1.3 and developer_mode=False
    st0 = client.get("/api/system/status").json()
    assert st0["app_version"] == "V1.3"
    assert st0["developer_mode"] is False
    assert st0["onboarding"] == {"dep_check_dismissed": False}

    local_mp4 = tmp_path / "sample_test_clip.mp4"
    local_mp4.write_bytes(b"fake-local-mp4-data")
    local_thumb = tmp_path / "thumb.png"
    Image.new("RGB", (640, 360), (90, 40, 140)).save(local_thumb, format="PNG")

    # 2) Import blocked with 403 while developer_mode is off
    blocked = client.post("/api/dev/import-local-video", json={"video_path": str(local_mp4)})
    assert blocked.status_code == 403

    # 3) Enable developer_mode (simulating 10 consecutive taps on About icon)
    assert client.put("/api/settings", json={"values": {"developer_mode": True}}).status_code == 200
    assert client.get("/api/system/status").json()["developer_mode"] is True

    # 4) Reject unsupported extension
    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("hi", encoding="utf-8")
    bad = client.post("/api/dev/import-local-video", json={"video_path": str(bad_file)})
    assert bad.status_code == 400

    # 5) Create VTuber and import local video bound to that VTuber
    vtb = client.post(
        "/api/vtubers",
        json={"name": "本地测试VTB", "channel_id": "UC_DEV_TEST", "channel_url": "https://www.youtube.com/channel/UC_DEV_TEST"},
    ).json()

    imp = client.post(
        "/api/dev/import-local-video",
        json={
            "video_path": str(local_mp4),
            "title": "本地歌回测试片段",
            "vtuber_id": vtb["id"],
            "thumbnail_path": str(local_thumb),
        },
    )
    assert imp.status_code == 201
    rec = imp.json()
    assert rec["platform"] == "local"
    assert rec["status"] == "QUEUED_AI"
    assert rec["vtuber_id"] == vtb["id"]
    assert rec["title_orig"] == "本地歌回测试片段"
    wdir = Path(rec["work_dir"])
    assert (wdir / "source.mp4").is_file()
    assert (wdir / "source.jpg").is_file()
    assert (wdir / "source.info.json").is_file()
    # Original user file untouched
    assert local_mp4.is_file()


def test_enqueue_single_video_url_validation_auto_match_dedup_and_requeue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import routes as routes_mod
    from app.pipeline.monitor import parse_youtube_video_id

    # 1) URL parsing across watch, youtu.be, shorts, live
    assert parse_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s") == "dQw4w9WgXcQ"
    assert parse_youtube_video_id("https://youtu.be/dQw4w9WgXcQ?si=abc") == "dQw4w9WgXcQ"
    assert parse_youtube_video_id("https://www.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_youtube_video_id("https://www.youtube.com/live/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_youtube_video_id("https://www.youtube.com/@HoshimachiSuisei") == ""

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    # Create a VTuber profile to verify automatic channel_id binding
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="星街彗星",
            channel_id="UC5CwaMl1eIgY8h02uZw7u8A",
            channel_url="https://www.youtube.com/channel/UC5CwaMl1eIgY8h02uZw7u8A",
            primary_color="#38BDF8",
        )
    )

    # 2) Reject non-HTTP or channel-only URLs
    assert client.post("/api/videos/enqueue-url", json={"url": "not-a-url"}).status_code == 400
    assert (
        client.post("/api/videos/enqueue-url", json={"url": "https://www.youtube.com/@HoshimachiSuisei"}).status_code
        == 400
    )

    # Mock yt-dlp binary resolution + metadata probe
    monkeypatch.setattr(routes_mod, "resolve_tool_executable", lambda *args, **kwargs: "yt-dlp")

    def _fake_probe(url: str, **kwargs: Any) -> tuple[dict[str, Any], str]:
        if "LIVE1234567" in url:
            return {"id": "LIVE1234567", "live_status": "is_live", "title": "正在直播"}, ""
        return (
            {
                "id": "dQw4w9WgXcQ",
                "title": "【歌枠】夜空の歌",
                "description": "Original stream description",
                "duration": 620,
                "upload_date": "20261216",
                "channel_id": "UC5CwaMl1eIgY8h02uZw7u8A",
                "live_status": "was_live",
                "availability": "public",
            },
            "",
        )

    monkeypatch.setattr(routes_mod, "probe_single_video_url", _fake_probe)

    # 3) Live stream rejected cleanly
    live_resp = client.post("/api/videos/enqueue-url", json={"url": "https://youtu.be/LIVE1234567"})
    assert live_resp.status_code == 400

    # 4) Valid YouTube URL -> enqueued as QUEUED_DOWNLOAD and auto-matched to VTuber!
    ok = client.post("/api/videos/enqueue-url", json={"url": "https://youtu.be/dQw4w9WgXcQ?si=share"})
    assert ok.status_code == 201
    body = ok.json()
    assert body["requeued"] is False
    assert body["matched_vtuber"] == "星街彗星"
    assert body["video"]["video_id"] == "dQw4w9WgXcQ"
    assert body["video"]["vtuber_id"] == vtb.id
    assert body["video"]["status"] == "QUEUED_DOWNLOAD"
    assert body["video"]["published_at"] == "2026-12-16"
    assert body["video"]["duration_sec"] == 620

    # 5) Duplicate while queued returns 409
    dup = client.post("/api/videos/enqueue-url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert dup.status_code == 409

    # 6) Failed video can be re-queued seamlessly by submitting the link again
    repo.update_video(body["video"]["id"], status=VideoStatus.FAILED, error_msg="network glitch")
    requeued = client.post("/api/videos/enqueue-url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert requeued.status_code == 201
    assert requeued.json()["requeued"] is True
    assert requeued.json()["video"]["status"] == "QUEUED_DOWNLOAD"
    assert requeued.json()["video"]["error_msg"] == ""


def test_github_update_checker_and_downloader_cookies_ffmpeg_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pipeline.downloader import DownloadConfig, YouTubeDownloader
    from app.system.updater import check_github_update, is_newer_version, parse_version_tuple

    # 1) Version normalization & comparison
    assert parse_version_tuple("V1.0") == (1,)
    assert parse_version_tuple("v1.0.0") == (1,)
    assert is_newer_version("v1.0.0", "V1.0") is False
    assert is_newer_version("V1.1", "V1.0") is True
    assert is_newer_version("v1.0.1", "V1.0") is True
    assert is_newer_version("v0.9.9", "V1.0") is False

    # 2) Mock GitHub API responses (update available & 404 up-to-date)
    class _Resp:
        def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self._payload = payload or {}

        def json(self) -> dict[str, Any]:
            return self._payload

    state = {"mode": "update"}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> _Resp:
            if state["mode"] == "404":
                return _Resp(404)
            return _Resp(
                200,
                {
                    "tag_name": "v1.3.0",
                    "name": "Auto-Yaki V1.3",
                    "body": "- 新增多项改进",
                    "html_url": "https://github.com/yisibuwang/auto-yaki/releases/tag/v1.3.0",
                    "published_at": "2026-12-24T00:00:00Z",
                },
            )

    monkeypatch.setattr(httpx, "Client", _Client)

    r_upd = check_github_update(current_version="V1.0")
    assert r_upd["status"] == "update_available"
    assert r_upd["has_update"] is True
    assert r_upd["latest_version"] == "v1.3.0"

    state["mode"] = "404"
    r_404 = check_github_update(current_version="V1.0")
    assert r_404["status"] == "up_to_date"
    assert r_404["has_update"] is False

    # Endpoint wiring check
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    api_resp = client.get("/api/system/check-update")
    assert api_resp.status_code == 200
    assert api_resp.json()["current_version"] == "V1.3"

    # 3) Verify downloader bugfix: standalone cookies & managed ffmpeg_bin pass flags even without PO token
    fake_cookies = tmp_path / "youtube_cookies.txt"
    fake_cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    fake_ffmpeg = tmp_path / "tools" / "ffmpeg" / "ffmpeg.exe"
    fake_ffmpeg.parent.mkdir(parents=True, exist_ok=True)
    fake_ffmpeg.write_bytes(b"stub")
    dl = YouTubeDownloader(
        DownloadConfig(
            cookies_file=str(fake_cookies),
            ffmpeg_bin=str(fake_ffmpeg),
        )
    )
    cmd, _, used_four_gates = dl.build_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ", tmp_path / "work")
    assert used_four_gates is False
    assert "--cookies" in cmd and cmd[cmd.index("--cookies") + 1] == str(fake_cookies)
    assert "--ffmpeg-location" in cmd and cmd[cmd.index("--ffmpeg-location") + 1] == str(fake_ffmpeg.parent)


def test_bilibili_tv_qr_login_flow_and_biliup_cookies_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pipeline import bilibili_auth

    # 1) Parameter signing matches alphabetical md5(urlencode + appsec)
    sig = bilibili_auth.sign_bili_params({"ts": "1700000000", "appkey": "abc", "local_id": "0"}, appsec="sec")
    assert len(sig) == 32

    # 2) Crisp SVG data URI rendered locally via segno
    uri = bilibili_auth.render_qr_svg_data_uri("https://passport.bilibili.com/h5-app/passport/login/scan?test=1")
    assert uri.startswith("data:image/svg+xml;")

    # 3) Full start + poll (waiting -> scanned -> confirmed) via API writes exact biliup-rs JSON
    poll_step = {"idx": 0}

    class _FakeResp:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._data

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, data: dict[str, Any] | None = None) -> _FakeResp:
            if "auth_code" in url:
                return _FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "auth_code": "mock_auth_code_123",
                            "url": "https://passport.bilibili.com/h5-app/passport/login/scan?auth_code=mock_auth_code_123",
                        },
                    }
                )
            poll_step["idx"] += 1
            if poll_step["idx"] == 1:
                return _FakeResp({"code": 86039, "message": "waiting"})
            if poll_step["idx"] == 2:
                return _FakeResp({"code": 86090, "message": "scanned"})
            return _FakeResp(
                {
                    "code": 0,
                    "data": {
                        "cookie_info": {"cookies": [{"name": "SESSDATA", "value": "sess_demo"}]},
                        "sso": ["https://passport.bilibili.com/api/v2/sso"],
                        "token_info": {
                            "access_token": "acc_demo",
                            "refresh_token": "ref_demo",
                            "expires_in": 2592000,
                            "mid": 12345678,
                        },
                    },
                }
            )

    monkeypatch.setattr(bilibili_auth, "_build_client", lambda **kwargs: _FakeClient())

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    start_resp = client.post("/api/bilibili/qr/start")
    assert start_resp.status_code == 200
    started = start_resp.json()
    assert started["auth_code"] == "mock_auth_code_123"
    assert started["qr_image_data_url"].startswith("data:image/svg+xml;")

    p1 = client.post("/api/bilibili/qr/poll", json={"auth_code": "mock_auth_code_123"}).json()
    assert p1["status"] == "waiting"

    p2 = client.post("/api/bilibili/qr/poll", json={"auth_code": "mock_auth_code_123"}).json()
    assert p2["status"] == "scanned"

    p3 = client.post("/api/bilibili/qr/poll", json={"auth_code": "mock_auth_code_123"}).json()
    assert p3["status"] == "confirmed"
    assert p3["mid"] == 12345678
    assert p3["cookie_status"]["configured"] is True
    assert p3["cookie_status"]["mid"] == 12345678

    saved_file = cfg.cookies_dir / "biliup_cookies.json"
    assert saved_file.is_file()
    saved_json = json.loads(saved_file.read_text(encoding="utf-8"))
    assert saved_json["platform"] == "BiliTV"
    assert saved_json["token_info"]["mid"] == 12345678
    assert saved_json["cookie_info"]["cookies"][0]["name"] == "SESSDATA"


def test_monitor_interval_granular_subtitle_presets_and_title_template(tmp_path: Path) -> None:
    from app.pipeline.ass_colorizer import LaneStyle, StyleProfile, colorize_document, render_document_to_ass
    from app.pipeline.metadata import build_compliant_title

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Monitor interval & cooldown hot-update via /api/settings
    st0 = client.get("/api/system/status").json()
    assert st0["monitor"]["poll_interval_minutes"] == 15
    assert st0["monitor"]["post_stream_cooldown_minutes"] == 20

    upd = client.put(
        "/api/settings",
        json={"values": {"monitor": {"poll_interval_minutes": 5, "post_stream_cooldown_minutes": 10}}},
    )
    assert upd.status_code == 200
    st1 = client.get("/api/system/status").json()
    assert st1["monitor"]["poll_interval_minutes"] == 5
    assert st1["monitor"]["post_stream_cooldown_minutes"] == 10
    assert app.state.scheduler.config.poll_interval_minutes == 5

    # 2) System fonts endpoint & subtitle presets CRUD
    fonts = client.get("/api/system/fonts")
    assert fonts.status_code == 200
    font_list = fonts.json()
    assert isinstance(font_list, list) and len(font_list) > 0
    assert any(f in font_list for f in ("Noto Sans SC", "Microsoft YaHei", "SimSun", "Arial"))

    presets = client.get("/api/subtitle-presets").json()
    assert len(presets) == 1
    assert presets[0]["is_default"] is True

    custom_style = {
        "zh": LaneStyle(
            visible=True,
            font="方正准圆_GBK",
            fontsize=70,
            spacing=1.5,
            bold=True,
            italic=True,
            underline=True,
            strikeout=False,
            alignment=8,  # Top-Center
            margin_v=48,
            margin_lr=60,
            text_color_mode="fixed",
            text_color="#FFFFFF",
            outline_color_mode="oshi",
            outline=4.0,
            shadow=2.0,
            shadow_alpha=64,
        ).model_dump(),
        "ja": LaneStyle(visible=False).model_dump(),
    }
    created_p = client.post("/api/subtitle-presets", json={"name": "顶部大圆体单中文", "style": custom_style})
    assert created_p.status_code == 201
    pid = created_p.json()["id"]
    assert client.patch(f"/api/subtitle-presets/{pid}", json={"name": "顶部大圆体V2"}).json()["name"] == "顶部大圆体V2"

    # Verify granular ASS style generation honors alignment=8, italic/underline, spacing, margin_v=48, and ja.visible=False
    prof = StyleProfile.model_validate(custom_style)
    doc = {
        "schema": 1,
        "rev": 1,
        "video_id": "loc_112233445566",
        "title": "Test",
        "subtitles": [{"t0": 0.5, "t1": 2.5, "ja": "テスト", "zh": "测试中文"}],
        "track_meta": {"name": "s0", "ja": {"hidden": False, "style": "origin"}, "zh": {"hidden": False, "style": "cn"}},
        "tracks": [],
        "effects": [],
        "styles": "",
    }
    colored = colorize_document(doc, main_speaker_name="测试VTB", primary_color="#38BDF8", profile=prof)
    assert colored["track_meta"]["zh"]["hidden"] is False
    assert colored["track_meta"]["ja"]["hidden"] is True
    ass_out = render_document_to_ass(colored, title="Granular", profile=prof)
    assert "Style: Main_CN,方正准圆_GBK,70,&H00FFFFFF,&H000000FF,&H00F8BD38,&H40000000,-1,-1,-1,0,100,100,1.5,0,1,4.0,2.0,8,60,60,48,1" in ass_out
    assert "测试中文" in ass_out
    assert "テスト" not in ass_out

    assert client.delete(f"/api/subtitle-presets/{pid}").status_code == 200

    # 3) Publish title template placeholders & CRUD
    t1 = build_compliant_title(
        "深夜歌回精选",
        prefix="【AI熟肉】",
        vtuber_name="星街彗星",
        title_template="{prefix}[{date}] {vtuber_name} - {title_zh} ({orig_title})",
        orig_title="【歌枠】Midnight",
        published_at="2026-12-17T10:00:00Z",
    )
    assert t1 == "【AI熟肉】[2026-12-17] 星街彗星 - 深夜歌回精选 (【歌枠】Midnight)"

    tpl_resp = client.post(
        "/api/publish-templates",
        json={
            "name": "日期标题模板",
            "title_prefix": "【熟肉】",
            "title_template": "{prefix}[{date}] {vtuber_name}｜{title_zh}",
            "bili_tid": 21,
        },
    )
    assert tpl_resp.status_code == 201
    assert tpl_resp.json()["title_template"] == "{prefix}[{date}] {vtuber_name}｜{title_zh}"


def test_proxy_modes_system_custom_and_direct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.system import proxy as proxy_mod

    # Normalization handles bare host:port & Windows semicolon registry strings
    assert proxy_mod.normalize_proxy_url("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert (
        proxy_mod.normalize_proxy_url("http=127.0.0.1:7890;https=127.0.0.1:7891")
        == "http://127.0.0.1:7891"
    )
    assert proxy_mod.normalize_proxy_url("socks5://127.0.0.1:1080") == "socks5://127.0.0.1:1080"

    monkeypatch.setattr(proxy_mod, "detect_system_proxy", lambda: "http://127.0.0.1:7890")

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Default fresh install follows system proxy
    st0 = client.get("/api/system/status").json()
    assert st0["proxy"]["mode"] == "system"
    assert st0["proxy"]["system_proxy"] == "http://127.0.0.1:7890"
    assert st0["proxy"]["effective_proxy"] == "http://127.0.0.1:7890"
    assert proxy_mod.resolve_effective_proxy(app.state.repo) == "http://127.0.0.1:7890"

    # 2) Custom proxy overrides system proxy
    client.put("/api/settings", json={"values": {"proxy_mode": "custom", "proxy": "127.0.0.1:10809"}})
    st1 = client.get("/api/system/status").json()
    assert st1["proxy"]["mode"] == "custom"
    assert st1["proxy"]["effective_proxy"] == "http://127.0.0.1:10809"
    assert proxy_mod.ytdlp_proxy_args(proxy_mod.resolve_effective_proxy(app.state.repo)) == [
        "--proxy",
        "http://127.0.0.1:10809",
    ]

    # 3) Direct / none mode disables both httpx trust_env and yt-dlp proxy
    client.put("/api/settings", json={"values": {"proxy_mode": "none", "proxy": "127.0.0.1:10809"}})
    st2 = client.get("/api/system/status").json()
    assert st2["proxy"]["mode"] == "none"
    assert st2["proxy"]["effective_proxy"] == ""
    eff = proxy_mod.resolve_effective_proxy(app.state.repo)
    assert eff == "direct"
    kw = proxy_mod.apply_httpx_proxy_kwargs({}, eff)
    assert kw.get("trust_env") is False and "proxy" not in kw
    assert proxy_mod.ytdlp_proxy_args(eff) == ["--proxy", ""]


def test_feishu_dingtalk_wecom_webhook_formats_and_error_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pipeline.notifier import NotificationConfig, Notifier, build_webhook_request

    # 1) Auto-detection of Feishu / DingTalk / WeCom / Generic payload formats
    k1, p1 = build_webhook_request("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "测试标题", "测试内容")
    assert k1 == "feishu"
    assert p1["msg_type"] == "text"
    assert "测试标题" in p1["content"]["text"]

    k2, p2 = build_webhook_request("https://oapi.dingtalk.com/robot/send?access_token=abc", "测试标题", "测试内容")
    assert k2 == "dingtalk"
    assert p2["msgtype"] == "text"
    assert "测试内容" in p2["text"]["content"]

    k3, p3 = build_webhook_request("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc", "测试标题", "测试内容")
    assert k3 == "wecom"
    assert p3["msgtype"] == "text"

    # 2) Feishu HTTP 200 with non-zero code raises clear error instead of silent success
    class _Resp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    sent: list[dict[str, Any]] = []
    reply_box = {"body": {"code": 0, "msg": "success"}}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, json: dict[str, Any] | None = None) -> _Resp:
            sent.append({"url": url, "json": json})
            return _Resp(reply_box["body"])

    monkeypatch.setattr(httpx, "Client", _Client)

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # Instant test-notify auto-saves and delivers Feishu message
    ok = client.post(
        "/api/settings/test-notify",
        json={"generic_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/demo-token"},
    )
    assert ok.status_code == 200
    assert ok.json()["delivered"] == ["feishu"]
    assert sent[-1]["json"]["msg_type"] == "text"

    # Non-zero Feishu business code surfaces as HTTP 400 error
    reply_box["body"] = {"code": 19024, "msg": "Key Words Not Found"}
    err = client.post("/api/settings/test-notify")
    assert err.status_code == 400
    assert "19024" in err.json()["detail"]


def test_external_protocol_contracts_nonoka_finesub_progress_and_smart_retry(tmp_path: Path) -> None:
    import sys

    from app.adapters.base import SubtitleTaskRequest
    from app.adapters.finesub_adapter import FinesubDetector, FinesubExternalAdapter
    from app.adapters.nonoka_sidecar import build_nonoka_llm_payload, build_nonoka_task_payload
    from app.worker.runner import parse_task_progress

    media = tmp_path / "source.mp4"
    media.write_bytes(b"fake-mp4-data")

    # 1) Nonoka TaskRequest contract: diarization object, knowledge_subjects objects, title sanitization, engine alias
    req_update = SubtitleTaskRequest(
        media_path=media,
        video_id="loc_0123456789ab",
        title="【朝雑】朝寒い【ルンルン/にじさんじ】",
        duration_sec=4938.0,
        fingerprint="a" * 64,
        target="final-srt",
        language="ja",
        device="cuda",
        gpu_tier="auto",
        separate=True,
        diarization="judge-audio",
        knowledge="update",
        knowledge_subjects=["ルンルン"],
        transcription_engine="moss-pro",
        correction_media="audio",
        correction_difficulty="intermediate",
        correction_fast="auto",
    )
    payload_update = build_nonoka_task_payload(req_update)
    assert payload_update["diarization"] == {"level": "judge-audio"}
    assert payload_update["knowledge_subjects"] == [{"kind": "streamer", "subject": "ルンルン"}]
    assert "/" not in payload_update["source"]["title"]
    assert payload_update["source"]["duration"] == 4938.0
    assert payload_update["transcription"] == {"engine": "moss-pro"}

    # Under knowledge="read": existing subject matched by name gets id; unknown subject is omitted instead of 400
    req_read = req_update.model_copy(
        update={
            "knowledge": "read",
            "knowledge_subjects": ["ルンルン", "未登记角色"],
            "diarization": "off",
            "transcription_engine": "gemini-35t",
        }
    )
    payload_read = build_nonoka_task_payload(
        req_read,
        knowledge_entries=[{"id": "subj_001", "name": "ルンルン", "category": "streamer"}],
    )
    assert "diarization" not in payload_read
    assert payload_read["knowledge_subjects"] == [{"kind": "streamer", "subject": "ルンルン", "id": "subj_001"}]
    assert payload_read["transcription"] == {"engine": "gemini-transcribe"}

    # LLM complete uses snake_case `max_tokens` (matching Nonoka `_validate_llm_request`)
    llm_payload = build_nonoka_llm_payload(
        role="lightweight",
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=1024,
        temperature=0.3,
    )
    assert llm_payload["max_tokens"] == 1024
    assert "maxTokens" not in llm_payload

    # Cross-validate directly against real local Nonoka validator when vendor checkout is present
    vendor_nonoka_src = Path(__file__).resolve().parents[2] / "vendor" / "nonoka-sub-x" / "src"
    if vendor_nonoka_src.is_dir():
        sys.path.insert(0, str(vendor_nonoka_src))
        try:
            from nonoka_x.local_provider import _validate_llm_request, validate_request  # type: ignore[import-not-found]

            v1 = validate_request(payload_update)
            assert v1["diarization"]["level"] == "judge-audio"
            assert v1["knowledge_subjects"][0]["subject"] == "ルンルン"

            v2 = validate_request(payload_read)
            assert "diarization" not in v2
            assert v2["knowledge_subjects"][0]["id"] == "subj_001"
            assert v2["transcription"]["engine"] == "gemini-transcribe"

            v_llm = _validate_llm_request(llm_payload)
            assert v_llm["max_tokens"] == 1024
        finally:
            if str(vendor_nonoka_src) in sys.path:
                sys.path.remove(str(vendor_nonoka_src))

    # 2) Worker progress parser handles Nonoka dict progress without TypeError
    pct, msg = parse_task_progress({"completed": 3, "total": 12, "unit": "窗", "message": "LLM 纠错中"}, 0.0)
    assert pct == pytest.approx(25.0)
    assert msg == "LLM 纠错中"
    pct_none_tot, msg2 = parse_task_progress({"completed": 40, "total": None, "unit": "%", "message": "识别中"}, 10.0)
    assert pct_none_tot == pytest.approx(40.0)
    assert msg2 == "识别中"
    pct_scalar, _ = parse_task_progress(0.6, 0.0)
    assert pct_scalar == pytest.approx(60.0)

    # 3) FineSub CLI uses `--stage` / `-o` / `--diarize` / `--llm-media` / `--llm-difficulty`
    fs_adapter = FinesubExternalAdapter(FinesubDetector())
    fs_cmd = fs_adapter.build_command(["finesub"], req_update.model_copy(update={"gpu_tier": "cpu"}), tmp_path / "out")
    assert "--stage" in fs_cmd and "--target" not in fs_cmd
    assert "-o" in fs_cmd
    assert "--diarize" in fs_cmd and fs_cmd[fs_cmd.index("--diarize") + 1] == "judge-audio"
    assert "--llm-media" in fs_cmd and "--llm-difficulty" in fs_cmd
    assert fs_cmd[fs_cmd.index("--device") + 1] == "cpu"

    # 4) Smart breakpoint retry resumes at QUEUED_AI when source.mp4 exists and AI stage failed
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo
    vid_dir = cfg.videos_dir / "youtube_wTb92r_ASOg"
    vid_dir.mkdir(parents=True, exist_ok=True)
    (vid_dir / "source.mp4").write_bytes(b"already-downloaded-video")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="wTb92r_ASOg",
        source_url="https://www.youtube.com/watch?v=wTb92r_ASOg",
        vtuber_id=None,
        title_orig="【朝雑】【ルンルン/にじさんじ】",
        status=VideoStatus.FAILED,
        error_msg="diarization must be an object",
    )
    repo.update_video(rec.id, work_dir=str(vid_dir))
    run = repo.create_task_run(rec.id, "ai")
    repo.finish_task_run(run.id, status="failed", error_detail="diarization must be an object")

    resumed = client.post(f"/api/videos/{rec.id}/retry")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "QUEUED_AI"
    assert resumed.json()["error_msg"] == ""


def test_shared_nonoka_session_manager_prevents_second_sidecar_spawn_mid_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.adapters import nonoka_sidecar
    from app.adapters.base import EngineDetectionResult
    from app.adapters.nonoka_detector import NonokaDetector
    from app.adapters.nonoka_sidecar import ManagedNonokaAdapter
    from app.db.models import NonokaStatus

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    sessions = app.state.nonoka_sessions

    counters = {"starts": 0, "stops": 0, "running": False, "settings_reads": 0, "caps_reads": 0}

    def _fake_detect(self: Any) -> EngineDetectionResult:
        return EngineDetectionResult(status=NonokaStatus.READY, message="ready")

    def _fake_start(self: Any) -> dict[str, Any]:
        counters["starts"] += 1
        counters["running"] = True
        return {"transcription_engines": [{"id": "moss-pro", "label": "MOSS Pro"}], "devices": []}

    def _fake_stop(self: Any) -> None:
        counters["stops"] += 1
        counters["running"] = False

    def _fake_get_caps(self: Any) -> dict[str, Any]:
        counters["caps_reads"] += 1
        return {"transcription_engines": [{"id": "moss-pro", "label": "MOSS Pro"}], "devices": []}

    def _fake_get_settings(self: Any) -> dict[str, Any]:
        counters["settings_reads"] += 1
        return {"llmReady": True, "modelRouting": {"providers": [], "defaultRoute": {}, "taskRoutes": []}}

    def _fake_update_keys(self: Any, keys: dict[str, Any]) -> dict[str, Any]:
        return {"llmReady": True, "updated": list(keys.keys())}

    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "detect", _fake_detect)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "is_running", property(lambda self: counters["running"]))
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "start_session", _fake_start)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "stop_session", _fake_stop)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "get_capabilities", _fake_get_caps)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "get_settings", _fake_get_settings)
    monkeypatch.setattr(nonoka_sidecar.NonokaExternalAdapter, "update_settings_keys", _fake_update_keys)

    # 1) SerialWorker starts an AI task -> acquires Lease #1 and spawns Sidecar #1
    worker_adapter = ManagedNonokaAdapter(sessions, NonokaDetector())
    worker_adapter.start_session()
    assert counters["starts"] == 1
    assert counters["stops"] == 0
    assert sessions.active_leases == 1

    # 2) User switches to SettingsPage mid-task -> GET/PUT nonoka-settings & GET capabilities
    r1 = client.get("/api/system/nonoka-settings")
    assert r1.status_code == 200
    r2 = client.put("/api/system/nonoka-settings", json={"keys": {"LLM_DEFAULT_PROVIDER": "local-agy"}})
    assert r2.status_code == 200
    r3 = client.get("/api/system/nonoka-capabilities")
    assert r3.status_code == 200

    # CRITICAL: Zero extra sidecars spawned, and worker's running sidecar was NEVER stopped!
    assert counters["starts"] == 1
    assert counters["stops"] == 0
    assert counters["settings_reads"] == 2
    assert counters["caps_reads"] == 1
    assert sessions.active_leases == 1
    assert sessions.is_running is True

    # 3) Worker finishes AI task (and even redundant stop_session calls are idempotent)
    worker_adapter.stop_session()
    worker_adapter.stop_session()
    assert sessions.active_leases == 0
    assert counters["stops"] == 1
    assert sessions.is_running is False


def test_nonoka_task_inheritance_resume_retry_completed_and_fresh_rerun(tmp_path: Path) -> None:
    from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
    from app.db.models import NonokaStatus
    from app.worker.runner import EventHub, SerialWorker

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo
    events = EventHub()

    work_dir = cfg.videos_dir / "youtube_resume123"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.mp4").write_bytes(b"fake-video-bytes-for-resume")

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="resume123",
        source_url="https://www.youtube.com/watch?v=resume123",
        vtuber_id=None,
        title_orig="Resume Test Video",
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec.id, work_dir=str(work_dir))

    class _StatefulFakeNonoka(SubtitleEngineAdapter):
        def __init__(self) -> None:
            self.starts = 0
            self.resumes = 0
            self.retries = 0
            self.tasks: dict[str, dict[str, Any]] = {}
            self.next_poll_state: str = "interrupted"

        def detect(self) -> EngineDetectionResult:
            return EngineDetectionResult(status=NonokaStatus.READY, message="ready")

        def start_session(self) -> dict[str, Any]:
            return {"provider": "local"}

        def stop_session(self) -> None:
            return None

        def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
            self.starts += 1
            tid = f"task_{self.starts:04d}"
            self.tasks[tid] = {"task_id": tid, "state": self.next_poll_state, "last_cursor": 3, "stage": "asr"}
            return {"task_id": tid, "state": "queued"}

        def resume_task(self, task_id: str) -> dict[str, Any]:
            self.resumes += 1
            self.tasks[task_id]["state"] = self.next_poll_state
            return {"task_id": task_id, "state": "queued"}

        def retry_task(self, task_id: str) -> dict[str, Any]:
            self.retries += 1
            self.tasks[task_id]["state"] = self.next_poll_state
            return {"task_id": task_id, "state": "queued"}

        def get_task_status(self, task_id: str) -> dict[str, Any]:
            return dict(self.tasks[task_id])

        def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
            return {"events": [], "next_cursor": after}

        def get_document(self, video_id: str) -> dict[str, Any]:
            return {
                "schema": 1,
                "rev": 0,
                "video_id": video_id,
                "subtitles": [{"t0": 0.0, "t1": 2.0, "ja": "テスト", "zh": "测试"}],
                "tracks": [],
                "track_meta": {"name": "主说话人", "ja": {"hidden": False, "style": "origin"}, "zh": {"hidden": False, "style": "cn"}},
                "effects": [],
                "styles": "",
            }

        def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
            return document

        def llm_complete(self, *, role: str, messages: list[dict[str, str]], max_tokens: int = 2048, temperature: float | None = None) -> dict[str, Any]:
            return {"content": "{}"}

    fake = _StatefulFakeNonoka()
    worker = SerialWorker(cfg, repo, events, ai_poll_interval_sec=0.01, adapter_factory=lambda: fake)

    # 1) Initial run gets interrupted -> `nonoka_task_id` & `nonoka_video_id` persisted immediately!
    fake.next_poll_state = "interrupted"
    assert worker.run_once() is True
    v1 = repo.get_video(rec.id)
    assert v1 is not None
    assert v1.status == VideoStatus.FAILED
    assert v1.nonoka_task_id == "task_0001"
    assert v1.nonoka_video_id.startswith("loc_")
    assert fake.starts == 1

    # 2) Default retry inherits `task_0001` via `resume_task()` (NOT `start_task()`!), fails once to test retry_task
    fake.next_poll_state = "failed"
    r_resume = client.post(f"/api/videos/{rec.id}/retry")
    assert r_resume.status_code == 200
    assert r_resume.json()["status"] == "QUEUED_AI"
    assert r_resume.json()["nonoka_task_id"] == "task_0001"
    assert worker.run_once() is True
    assert fake.starts == 1
    assert fake.resumes == 1
    assert fake.retries == 0

    # 3) Next retry sees `failed` -> calls `retry_task("task_0001")` and completes!
    fake.next_poll_state = "completed"
    assert client.post(f"/api/videos/{rec.id}/retry").status_code == 200
    assert worker.run_once() is True
    v3 = repo.get_video(rec.id)
    assert v3 is not None and v3.status == VideoStatus.COLORING_ASS
    assert fake.starts == 1
    assert fake.resumes == 1
    assert fake.retries == 1

    # 4) If re-queued to QUEUED_AI while `task_0001` is already `completed`, reuses document directly (0 extra calls!)
    repo.update_video(rec.id, status=VideoStatus.QUEUED_AI)
    assert worker.run_once() is True
    assert fake.starts == 1
    assert fake.resumes == 1
    assert fake.retries == 1

    # 5) Explicit `fresh=true` clears `nonoka_task_id` and creates a brand new task (`task_0002`)
    repo.update_video(rec.id, status=VideoStatus.FAILED)
    r_fresh = client.post(f"/api/videos/{rec.id}/retry?fresh=true")
    assert r_fresh.status_code == 200
    assert r_fresh.json()["nonoka_task_id"] == ""
    assert r_fresh.json()["status"] == "QUEUED_AI"
    assert worker.run_once() is True
    v5 = repo.get_video(rec.id)
    assert v5 is not None and v5.nonoka_task_id == "task_0002"
    assert fake.starts == 2


def test_voiceprint_ts_discovery_ocr_preservation_and_llm_json_extract(tmp_path: Path) -> None:
    from app.adapters.base import EngineDetectionResult
    from app.db.models import NonokaStatus
    from app.pipeline.ass_colorizer import colorize_document
    from app.pipeline.metadata import extract_json_object
    from app.pipeline.voiceprint import find_nonoka_wespeaker_runtime

    # 1) Nonoka TorchScript `.ts` speaker-embedding discovery with `current.json` pointer
    rt = tmp_path / "runtime"
    py_ver = rt / "layers" / "python" / "v_active"
    py_ver.mkdir(parents=True)
    (py_ver / "python.exe").write_bytes(b"py")
    (rt / "layers" / "python" / "current.json").write_text('{"version": "v_active"}', encoding="utf-8")

    retired_py = rt / "layers" / "python" / "v_old.retired"
    retired_py.mkdir(parents=True)
    (retired_py / "python.exe").write_bytes(b"old")

    mod_ver = rt / "layers" / "models" / "m_active"
    snap = mod_ver / "huggingface" / "hub" / "models--spurtcarl--finesub-speaker-embedding" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "wespeaker-cuda.ts").write_bytes(b"ts-cuda")
    (snap / "wespeaker-cpu.ts").write_bytes(b"ts-cpu")
    (rt / "layers" / "models" / "current.json").write_text('{"version": "m_active"}', encoding="utf-8")

    det = EngineDetectionResult(status=NonokaStatus.READY, message="ok", install_dir=str(rt))
    py_found, model_found = find_nonoka_wespeaker_runtime(det)
    assert py_found == py_ver / "python.exe"
    assert model_found == snap / "wespeaker-cuda.ts"

    # 2) Robust LLM JSON extraction handles prose prefix & markdown code fences
    raw_llm = '好的，以下是翻译结果：\n```json\n{"title_zh": "早安杂谈", "summary_zh": "轻松聊天"}\n```\n希望有帮助！'
    parsed = extract_json_object(raw_llm)
    assert parsed == {"title_zh": "早安杂谈", "summary_zh": "轻松聊天"}

    # 3) `colorize_document` leaves `ocr*` tracks untouched and preserves non-conflicting styles
    doc = {
        "schema": 1,
        "rev": 2,
        "subtitles": [{"t0": 0.0, "t1": 2.0, "ja": "おはよう", "zh": "早上好"}],
        "track_meta": {"name": "s0", "ja": {"hidden": False, "style": "origin"}, "zh": {"hidden": False, "style": "cn"}},
        "tracks": [
            {"id": "diar1", "name": "s1", "zh": {"hidden": False, "style": "cn"}, "ja": {"hidden": False, "style": "origin"}, "segs": []},
            {"id": "ocr0", "name": "屏幕文字", "zh": {"hidden": False, "style": "OCR_Top"}, "ja": {"hidden": True, "style": "OCR_Raw"}, "segs": []},
        ],
        "styles": (
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: OCR_Top,Noto Sans SC,44,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,8,20,20,20,1\n"
        ),
    }
    colored = colorize_document(doc, main_speaker_name="ルンルン", primary_color="#479BFF", secondary_color="#FF6A9F")
    assert "Style: OCR_Top," in colored["styles"]
    assert "Style: Main_CN," in colored["styles"]
    ocr_track = next(t for t in colored["tracks"] if t["id"] == "ocr0")
    diar_track = next(t for t in colored["tracks"] if t["id"] == "diar1")
    assert ocr_track["zh"]["style"] == "OCR_Top"
    assert ocr_track["ja"]["hidden"] is True
    assert diar_track["zh"]["style"] == "Guest_CN"


def test_nonoka_correction_parity_multi_knowledge_cancel_and_delete(tmp_path: Path) -> None:
    import threading
    import time
    import time
    from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
    from app.adapters.finesub_adapter import FinesubDetector, FinesubExternalAdapter
    from app.adapters.nonoka_sidecar import build_nonoka_task_payload
    from app.db.models import NonokaStatus
    from app.worker.runner import EventHub, SerialWorker, parse_knowledge_subjects

    # 1) Full Nonoka correction contract parity + multi-subject parsing
    subjects = parse_knowledge_subjects("ルンルン, にじさんじ、ルンルン\nふらっふぃい")
    assert subjects == ["ルンルン", "にじさんじ", "ふらっふぃい"]

    media = tmp_path / "clip.mp4"
    media.write_bytes(b"mp4")
    req = SubtitleTaskRequest(
        media_path=media,
        video_id="loc_abc123456789",
        title="【朝雑】テスト",
        target="final-srt",
        language="ja",
        diarization="acoustics",
        diarization_max_speakers=3,
        knowledge="update",
        knowledge_subjects=subjects,
        correction_media="video",
        correction_retrieval="native",
        correction_difficulty="quality",
        correction_fast="off",
        correction_extra_style="口语自然，保留口癖",
        correction_extra_info="彩虹社日常杂谈",
        cleanup_intermediate=False,
    )
    existing_kb = [
        {"id": "kb-lunlun", "name": "ルンルン", "category": "streamer"},
        {"id": "kb-niji", "name": "にじさんじ", "category": "topic"},
    ]
    payload = build_nonoka_task_payload(req, knowledge_entries=existing_kb)
    assert payload["correction"] == {
        "enabled": True,
        "media": "video",
        "retrieval": "native",
        "difficulty": "quality",
        "fast": "off",
        "extra_style": "口语自然，保留口癖",
        "extra_info": "彩虹社日常杂谈",
    }
    assert payload["diarization"] == {"level": "acoustics", "max_speakers": 3}
    assert payload["cleanup_intermediate"] is False
    assert [s["subject"] for s in payload["knowledge_subjects"]] == ["ルンルン", "にじさんじ", "ふらっふぃい"]
    assert payload["knowledge_subjects"][0]["id"] == "kb-lunlun"
    assert payload["knowledge_subjects"][1]["kind"] == "topic"

    # FineSub CLI adapter passes matching flags
    fs_adapter = FinesubExternalAdapter(FinesubDetector())
    fs_cmd = fs_adapter.build_command(["finesub"], req, tmp_path / "fs_out")
    assert "--llm-retrieval" in fs_cmd and fs_cmd[fs_cmd.index("--llm-retrieval") + 1] == "native"
    assert "--llm-fast" in fs_cmd and fs_cmd[fs_cmd.index("--llm-fast") + 1] == "off"
    assert "--diarize-max-speakers" in fs_cmd and fs_cmd[fs_cmd.index("--diarize-max-speakers") + 1] == "3"
    assert "--extra-style" in fs_cmd
    assert "--extra-info" in fs_cmd

    # 2) Cancel queued + cancel actively running AI task + delete video record & work_dir
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo

    # Queued video cancel & delete with files
    wd1 = cfg.videos_dir / "youtube_cancel_q"
    wd1.mkdir(parents=True, exist_ok=True)
    (wd1 / "source.mp4").write_bytes(b"cached")
    rec_q, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="cancel_q",
        source_url="https://www.youtube.com/watch?v=cancel_q",
        vtuber_id=None,
        title_orig="Queued Cancel Test",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    repo.update_video(rec_q.id, work_dir=str(wd1))
    r_cancel_q = client.post(f"/api/videos/{rec_q.id}/cancel")
    assert r_cancel_q.status_code == 200
    assert r_cancel_q.json()["was_active"] is False
    assert repo.get_video(rec_q.id).status == VideoStatus.SKIPPED  # type: ignore[union-attr]

    r_del_q = client.delete(f"/api/videos/{rec_q.id}?delete_files=true")
    assert r_del_q.status_code == 200
    assert r_del_q.json() == {"deleted": True, "files_deleted": True}
    assert not wd1.exists()
    assert repo.get_video(rec_q.id) is None

    # Active AI task cancel forwards to adapter.cancel_task and preserves nonoka_task_id
    wd2 = cfg.videos_dir / "youtube_cancel_ai"
    wd2.mkdir(parents=True, exist_ok=True)
    (wd2 / "source.mp4").write_bytes(b"active-video")
    rec_ai, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="cancel_ai",
        source_url="https://www.youtube.com/watch?v=cancel_ai",
        vtuber_id=None,
        title_orig="Active AI Cancel Test",
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec_ai.id, work_dir=str(wd2))

    started_evt = threading.Event()
    cancelled_ids: list[str] = []

    class _CancellableFakeNonoka(SubtitleEngineAdapter):
        def detect(self) -> EngineDetectionResult:
            return EngineDetectionResult(status=NonokaStatus.READY, message="ok")

        def start_session(self) -> dict[str, Any]:
            return {}

        def stop_session(self) -> None:
            return None

        def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
            started_evt.set()
            return {"task_id": "task_cancel_01", "state": "running"}

        def cancel_task(self, task_id: str) -> dict[str, Any]:
            cancelled_ids.append(task_id)
            return {"task_id": task_id, "state": "cancelled"}

        def get_task_status(self, task_id: str) -> dict[str, Any]:
            state = "cancelled" if task_id in cancelled_ids else "running"
            return {"task_id": task_id, "state": state, "stage": "translated-srt", "progress": 0.2}

        def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
            return {"events": [], "next_cursor": after}

        def get_document(self, video_id: str) -> dict[str, Any]:
            return {}

        def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
            return document

        def llm_complete(self, *, role: str, messages: list[dict[str, str]], max_tokens: int = 2048, temperature: float | None = None) -> dict[str, Any]:
            return {"content": "{}"}

    worker = app.state.worker
    worker._adapter_factory = lambda: _CancellableFakeNonoka()
    worker._ai_poll_interval_sec = 0.02

    t = threading.Thread(target=worker.run_once, daemon=True)
    t.start()
    assert started_evt.wait(timeout=3.0)
    time.sleep(0.05)

    # Deleting while active must be rejected with 409
    assert client.delete(f"/api/videos/{rec_ai.id}").status_code == 409

    r_cancel_ai = client.post(f"/api/videos/{rec_ai.id}/cancel")
    assert r_cancel_ai.status_code == 200
    assert r_cancel_ai.json()["was_active"] is True
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert "task_cancel_01" in cancelled_ids
    v_after = repo.get_video(rec_ai.id)
    assert v_after is not None
    assert v_after.status == VideoStatus.SKIPPED
    assert v_after.nonoka_task_id == "task_cancel_01"


def test_async_bilibili_upload_progress_render_estimate_and_subtitle_preset_sync(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import threading
    import time
    import time
    from app.pipeline.ass_colorizer import StyleProfile
    from app.pipeline.renderer import RenderConfig, VideoRenderer, estimate_output_size
    from app.pipeline.uploader import BiliupUploader, UploadResult, parse_biliup_progress

    # 1) `parse_biliup_progress` parses percentage, ratio + speed, and ANSI sequences
    pct1, msg1 = parse_biliup_progress("\x1b[32m[====>   ] 1.50 GiB / 6.00 GiB · 12.5 MiB/s\x1b[0m")
    assert pct1 is not None and abs(pct1 - 25.0) < 0.2
    assert "12.5 MiB/s" in msg1
    pct2, msg2 = parse_biliup_progress("Uploading chunk 64.5% 8.2 MB/s")
    assert pct2 is not None and abs(pct2 - 64.5) < 0.1
    assert "64.5%" in msg2

    # 2) Render estimator & `max_bitrate_kbps` FFmpeg command builder
    est_high = estimate_output_size(duration_sec=3600, crf=18, prefer_nvenc=True, scale_height=1080)
    est_low = estimate_output_size(duration_sec=3600, crf=26, prefer_nvenc=True, scale_height=720)
    assert est_high["estimated_bytes"] > est_low["estimated_bytes"]
    est_capped = estimate_output_size(duration_sec=3600, crf=18, prefer_nvenc=True, max_bitrate_kbps=2500)
    assert est_capped["video_kbps"] <= 2500.0

    renderer = VideoRenderer(RenderConfig(crf=24, prefer_nvenc=True, max_bitrate_kbps=4000))
    cmd_nv = renderer.build_command(tmp_path / "in.mp4", tmp_path / "sub.ass", tmp_path / "out.mp4", use_nvenc=True)
    assert "-maxrate" in cmd_nv and cmd_nv[cmd_nv.index("-maxrate") + 1] == "4000k"
    assert "-bufsize" in cmd_nv and cmd_nv[cmd_nv.index("-bufsize") + 1] == "8000k"

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo

    # 3) `/api/render/estimate` endpoint contract
    r_est = client.post(
        "/api/render/estimate",
        json={
            "duration_sec": 4938,
            "source_height": 1080,
            "scale_height": 0,
            "fps": 30,
            "crf": 24,
            "prefer_nvenc": True,
            "preset": "medium",
            "audio_bitrate": "192k",
            "max_bitrate_kbps": 4000,
            "complexity": "medium",
        },
    )
    assert r_est.status_code == 200
    body_est = r_est.json()
    assert body_est["estimated_bytes"] > 0
    assert body_est["video_kbps"] <= 4000.0
    assert body_est["effective_height"] == 1080

    # 4) Updating a subtitle preset persists active `settings.subtitle_style` across reloads
    presets = client.get("/api/subtitle-presets").json()
    assert len(presets) >= 1
    pid = presets[0]["id"]
    custom_style = {
        "zh": {**presets[0]["style"]["zh"], "font": "方正准圆_GBK", "fontsize": 72},
        "ja": {**presets[0]["style"]["ja"], "visible": False},
    }
    r_upd = client.patch(f"/api/subtitle-presets/{pid}", json={"style": custom_style})
    assert r_upd.status_code == 200

    settings_after = client.get("/api/settings").json()
    saved_st = settings_after["subtitle_style"]
    assert saved_st["zh"]["font"] == "方正准圆_GBK"
    assert saved_st["zh"]["fontsize"] == 72
    assert saved_st["ja"]["visible"] is False
    assert saved_st["active_preset_id"] == pid
    # Backend StyleProfile validates cleanly ignoring `active_preset_id`
    prof = StyleProfile.model_validate(saved_st)
    zh_lane, ja_lane = prof.resolve_lanes()
    assert zh_lane.font == "方正准圆_GBK" and zh_lane.fontsize == 72
    assert ja_lane.visible is False

    # 5) Async Bilibili upload reports progress, guards double-upload (409), and marks UPLOADED
    wd = cfg.videos_dir / "youtube_up_live"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "output.mp4").write_bytes(b"fake-mp4-data" * 100)
    (cfg.cookies_dir).mkdir(parents=True, exist_ok=True)
    (cfg.cookies_dir / "biliup_cookies.json").write_text('{"token_info":{"mid":12345}}', encoding="utf-8")

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="up_live",
        source_url="https://www.youtube.com/watch?v=up_live",
        vtuber_id=None,
        title_orig="Upload Progress Test",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(rec.id, work_dir=str(wd))

    upload_gate = threading.Event()

    def _fake_is_avail(self: BiliupUploader) -> bool:
        return True

    def _fake_upload(self: BiliupUploader, req: Any, *, dry_run: bool = False, **kwargs: Any) -> UploadResult:
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry_run", command=["biliup"], dry_run=True)
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress(42.5, "1.50 GiB / 3.50 GiB · 10.0 MiB/s")
        upload_gate.wait(timeout=3.0)
        if on_progress:
            on_progress(100.0, "投稿成功：BV1TestAsync1")
        return UploadResult(bvid="BV1TestAsync1", stdout_tail="ok", command=["biliup"], dry_run=False)

    monkeypatch.setattr(BiliupUploader, "is_available", _fake_is_avail)
    monkeypatch.setattr(BiliupUploader, "upload", _fake_upload)

    r_up = client.post(
        f"/api/videos/{rec.id}/upload",
        json={"publish_mode": "private", "delay_hours": 0, "tid": 27, "tags": ["VTuber"], "dry_run": False},
    )
    assert r_up.status_code == 200
    assert r_up.json()["async_started"] is True
    assert r_up.json()["status"] == "UPLOADING"

    # Wait briefly for fake progress tick and verify Dashboard snapshot + 409 duplicate guard
    time.sleep(0.08)
    snap = client.get("/api/system/status").json()["worker"]
    assert snap["active_stage"] == "upload"
    assert snap["active_upload"]["video_id"] == rec.id
    assert snap["active_upload"]["progress_pct"] >= 42.0
    assert client.post(f"/api/videos/{rec.id}/upload", json={"publish_mode": "private"}).status_code == 409
    assert client.delete(f"/api/videos/{rec.id}").status_code == 409

    # Release upload -> completes with BVID and refuses accidental re-upload without force_reupload
    upload_gate.set()
    for _ in range(50):
        v_now = repo.get_video(rec.id)
        if v_now and v_now.status == VideoStatus.UPLOADED:
            break
        time.sleep(0.03)
    v_done = repo.get_video(rec.id)
    assert v_done is not None and v_done.status == VideoStatus.UPLOADED
    assert v_done.bvid == "BV1TestAsync1"
    assert client.post(f"/api/videos/{rec.id}/upload", json={"publish_mode": "private"}).status_code == 409


def test_vtuber_channel_avatar_cache_ssrf_guard_and_active_cleanup_protection(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import io
    import threading
    import time
    from app.api import routes as routes_mod
    from app.pipeline import avatar as avatar_mod
    from app.pipeline.cleaner import DiskCleaner
    from app.pipeline.renderer import RenderCancelledError, RenderConfig, VideoRenderer

    # 1) Avatar URL extraction, normalization & SSRF host allow-list
    sample_html = (
        '<html><head><meta property="og:title" content="Lunlun" />'
        '<meta property="og:image" content="https://yt3.googleusercontent.com/abc123=s900-c-k-c0x00ffffff-no-rj" />'
        "</head></html>"
    )
    extracted = avatar_mod.extract_avatar_url_from_html(sample_html)
    assert extracted == "https://yt3.googleusercontent.com/abc123=s256-c-k-c0x00ffffff-no-rj"
    assert avatar_mod.is_allowed_avatar_host(extracted) is True
    assert avatar_mod.is_allowed_avatar_host("http://127.0.0.1:18920/api/settings") is False
    assert avatar_mod.is_allowed_avatar_host("https://evil.example.com/pic.png") is False

    # Prepare a valid 320x200 JPEG payload to verify square 256x256 PNG crop/cache
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), (71, 155, 255)).save(buf, format="JPEG")
    fake_jpg = buf.getvalue()

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo

    # 2) SSRF guard on `/api/youtube/avatar-preview`
    r_bad = client.get("/api/youtube/avatar-preview", params={"url": "http://127.0.0.1:18920/api/settings"})
    assert r_bad.status_code == 400

    # 3) Create VTB -> refresh avatar -> verify PNG cached + serialized metadata + cleanup on delete
    r_vtb = client.post(
        "/api/vtubers",
        json={
            "name": "ルンルン",
            "channel_id": "UCzNXpqpdvlibmNc1JpM1o4g",
            "channel_url": "https://www.youtube.com/channel/UCzNXpqpdvlibmNc1JpM1o4g",
            "primary_color": "#479BFF",
        },
    )
    assert r_vtb.status_code == 201
    vtb_id = r_vtb.json()["id"]
    assert r_vtb.json()["avatar_cached"] is False
    assert client.get(f"/api/vtubers/{vtb_id}/avatar").status_code == 404

    monkeypatch.setattr(
        avatar_mod,
        "fetch_channel_avatar_url",
        lambda *_a, **_kw: "https://yt3.googleusercontent.com/abc123=s256-c-k-c0x00ffffff-no-rj",
    )
    monkeypatch.setattr(avatar_mod, "download_image_bytes", lambda *_a, **_kw: (fake_jpg, "image/jpeg"))
    monkeypatch.setattr(routes_mod, "download_image_bytes", lambda *_a, **_kw: (fake_jpg, "image/jpeg"))

    r_ref = client.post(f"/api/vtubers/{vtb_id}/avatar/refresh")
    assert r_ref.status_code == 200
    assert r_ref.json()["ok"] is True
    assert r_ref.json()["vtuber"]["avatar_cached"] is True
    assert r_ref.json()["vtuber"]["avatar_version"] > 0

    r_img = client.get(f"/api/vtubers/{vtb_id}/avatar")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/png")
    with Image.open(io.BytesIO(r_img.content)) as cached_im:
        assert cached_im.size == (256, 256)

    # Preview proxy works for allow-listed Google CDN URL
    r_prev = client.get(
        "/api/youtube/avatar-preview",
        params={"url": "https://yt3.googleusercontent.com/abc123=s256-c-k-c0x00ffffff-no-rj"},
    )
    assert r_prev.status_code == 200
    assert r_prev.content == fake_jpg

    # Deleting VTB removes cached avatar PNG
    cached_file = avatar_mod.avatar_path_for(cfg.avatars_dir, vtb_id)
    assert cached_file.is_file()
    assert client.delete(f"/api/vtubers/{vtb_id}").status_code == 200
    assert not cached_file.exists()

    # 4) Active-task storage cleanup protection (cannot wipe media of UPLOADING/RENDERING video)
    wd = cfg.videos_dir / "youtube_active_guard"
    wd.mkdir(parents=True, exist_ok=True)
    mp4 = wd / "output.mp4"
    mp4.write_bytes(b"0" * 4096)
    v_act, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="active_guard",
        source_url="https://www.youtube.com/watch?v=active_guard",
        vtuber_id=None,
        title_orig="Active Guard Video",
        status=VideoStatus.UPLOADING,
    )
    repo.update_video(v_act.id, work_dir=str(wd))

    r_clean = client.post("/api/storage/cleanup", json={"video_row_ids": [v_act.id], "force": True})
    assert r_clean.status_code == 409
    assert mp4.is_file()
    # Direct DiskCleaner.clean_video also refuses active statuses even with force=True
    assert DiskCleaner(repo, cfg.videos_dir).clean_video(repo.get_video(v_act.id), force=True) == 0  # type: ignore[arg-type]
    assert mp4.is_file()

    # 5) Render cancellation honors pre-set cancel_event immediately
    dummy_in = tmp_path / "in.mp4"
    dummy_ass = tmp_path / "sub.ass"
    dummy_in.write_bytes(b"mp4")
    dummy_ass.write_text("[Script Info]\n", encoding="utf-8")
    cancel_evt = threading.Event()
    cancel_evt.set()
    with pytest.raises(RenderCancelledError):
        VideoRenderer(RenderConfig()).render(dummy_in, dummy_ass, tmp_path / "out.mp4", cancel_event=cancel_evt)


def test_auto_upload_notifications_backoff_retry_diagnostics_zip_and_timeouts(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import io
    import time
    import zipfile
    from app.pipeline import notifier as notifier_mod
    from app.pipeline.upload_orchestrator import compute_backoff_delay_sec, is_retryable_error
    from app.pipeline.uploader import BiliupUploader, UploadResult

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo
    worker = app.state.worker

    # 1) Configurable timeouts & retry policy round-trip + clamping + renderer application
    r_set = client.put(
        "/api/settings",
        json={
            "values": {
                "timeouts": {
                    "download_stall_minutes": 20,
                    "download_max_minutes": 0,  # unlimited
                    "render_stall_minutes": 12,
                    "render_max_minutes": 480,
                    "upload_max_minutes": 600,
                },
                "retry": {
                    "enabled": True,
                    "max_attempts": 2,
                    "base_delay_sec": 30,
                    "max_delay_sec": 300,
                },
                "notify": {
                    "telegram_bot_token": "999888:SUPER_SECRET_TG_TOKEN",
                    "telegram_chat_id": "123456",
                    "generic_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook-99999",
                    "notify_on_review": True,
                    "notify_on_upload_success": True,
                    "notify_on_upload_failure": True,
                },
                "proxy": {
                    "mode": "custom",
                    "custom_proxy": "http://myuser:mypassword@127.0.0.1:7898",
                },
            }
        },
    )
    assert r_set.status_code == 200
    st = client.get("/api/system/status").json()
    assert st["timeouts"]["download_max_minutes"] == 0
    assert st["timeouts"]["download_stall_minutes"] == 20
    assert st["timeouts"]["render_max_minutes"] == 480
    assert st["timeouts"]["upload_max_minutes"] == 600
    assert st["retry"]["max_attempts"] == 2
    assert worker._get_renderer().config.timeout_sec == 480 * 60
    assert worker._get_renderer().config.stall_timeout_sec == 12 * 60

    # 2) Exponential backoff auto-retry & transient vs permanent error classification
    assert is_retryable_error("ai", "MossProError: error_code 14001 model request failed") is True
    assert is_retryable_error("download", "yt-dlp 下载卡死超时") is True
    assert is_retryable_error("download", "ERROR: Private video") is False
    assert is_retryable_error("upload", "network timeout") is False  # never blindly re-upload
    assert compute_backoff_delay_sec(1, base_delay_sec=30, max_delay_sec=300) == 30
    assert compute_backoff_delay_sec(2, base_delay_sec=30, max_delay_sec=300) == 60
    assert compute_backoff_delay_sec(5, base_delay_sec=30, max_delay_sec=300) == 300

    wd_retry = cfg.videos_dir / "youtube_retry_test"
    wd_retry.mkdir(parents=True, exist_ok=True)
    (wd_retry / "source.mp4").write_bytes(b"source-bytes")
    v_rt, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="retry_test",
        source_url="https://www.youtube.com/watch?v=retry_test",
        vtuber_id=None,
        title_orig="Retry Backoff Video",
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(v_rt.id, work_dir=str(wd_retry))

    # First transient failure -> schedules attempt 1/2
    run1 = repo.create_task_run(v_rt.id, "ai")
    worker._handle_stage_failure(repo.get_video(v_rt.id), run1.id, "ai", RuntimeError("MossProError 14001"))  # type: ignore[arg-type]
    v_after1 = repo.get_video(v_rt.id)
    assert v_after1 is not None
    assert v_after1.status == VideoStatus.FAILED
    assert v_after1.retry_count == 1
    assert v_after1.next_retry_at != ""

    # Promote once backoff elapses -> smart breakpoint jumps directly to QUEUED_AI (keeps source.mp4)
    promoted = worker.promote_ready_retries(now_iso="2099-01-01T00:00:00Z")
    assert promoted == [v_rt.id]
    v_prom = repo.get_video(v_rt.id)
    assert v_prom is not None and v_prom.status == VideoStatus.QUEUED_AI and v_prom.next_retry_at == ""

    # Second transient failure -> schedules attempt 2/2; third stops scheduling
    run2 = repo.create_task_run(v_rt.id, "ai")
    worker._handle_stage_failure(v_prom, run2.id, "ai", RuntimeError("HTTP 503"))
    v_after2 = repo.get_video(v_rt.id)
    assert v_after2 is not None and v_after2.retry_count == 2 and v_after2.next_retry_at != ""
    worker.promote_ready_retries(now_iso="2099-01-01T00:00:00Z")
    run3 = repo.create_task_run(v_rt.id, "ai")
    worker._handle_stage_failure(repo.get_video(v_rt.id), run3.id, "ai", RuntimeError("HTTP 503"))  # type: ignore[arg-type]
    v_after3 = repo.get_video(v_rt.id)
    assert v_after3 is not None and v_after3.status == VideoStatus.FAILED and v_after3.next_retry_at == ""

    # Permanent error never schedules auto-retry
    v_perm, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="perm_err",
        source_url="https://www.youtube.com/watch?v=perm_err",
        vtuber_id=None,
        title_orig="Permanent Error Video",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    run_p = repo.create_task_run(v_perm.id, "download")
    worker._handle_stage_failure(v_perm, run_p.id, "download", RuntimeError("ERROR: Private video"))
    v_perm_after = repo.get_video(v_perm.id)
    assert v_perm_after is not None and v_perm_after.next_retry_at == "" and v_perm_after.retry_count == 0

    # 3) Auto-upload at end of Stage 5 + Bilibili upload success/failure notifications
    sent_notifications: list[tuple[str, str]] = []

    def _fake_notify_send(self: Any, title: str, body: str, extra: Any = None) -> list[str]:
        sent_notifications.append((title, body))
        return ["webhook"]

    monkeypatch.setattr(notifier_mod.Notifier, "send", _fake_notify_send)
    monkeypatch.setattr(BiliupUploader, "is_available", lambda _self: True)

    upload_should_fail = {"flag": False}

    def _fake_bili_upload(self: BiliupUploader, req: Any, *, dry_run: bool = False, **kwargs: Any) -> UploadResult:
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry", command=["biliup"], dry_run=True)
        if upload_should_fail["flag"]:
            raise RuntimeError("mock biliup network error")
        return UploadResult(bvid="BV1AutoUp9999", stdout_tail="ok", command=["biliup"], dry_run=False)

    monkeypatch.setattr(BiliupUploader, "upload", _fake_bili_upload)

    (cfg.cookies_dir).mkdir(parents=True, exist_ok=True)
    (cfg.cookies_dir / "biliup_cookies.json").write_text('{"token_info":{"mid":777}}', encoding="utf-8")

    r_vtb = client.post(
        "/api/vtubers",
        json={
            "name": "自动烤肉姬",
            "channel_id": "UCAutoUploadTest000001",
            "channel_url": "https://www.youtube.com/channel/UCAutoUploadTest000001",
            "primary_color": "#FF7EB6",
            "allow_repost_confirmed": True,
            "auto_upload": True,
        },
    )
    assert r_vtb.status_code == 201
    vtb_id = r_vtb.json()["id"]
    assert r_vtb.json()["auto_upload"] is True

    wd_auto = cfg.videos_dir / "youtube_auto_up"
    wd_auto.mkdir(parents=True, exist_ok=True)
    (wd_auto / "output.mp4").write_bytes(b"rendered-mp4" * 50)
    v_auto, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="auto_up",
        source_url="https://www.youtube.com/watch?v=auto_up",
        vtuber_id=vtb_id,
        title_orig="Auto Upload Stream",
        status=VideoStatus.POST_PROCESSING,
    )
    repo.update_video(v_auto.id, work_dir=str(wd_auto))

    # Run Stage 5 -> triggers auto-upload -> completes with BVID + sends upload_success notification
    assert worker._run_post_processing(repo.get_video(v_auto.id)) is True  # type: ignore[arg-type]
    for _ in range(50):
        cur = repo.get_video(v_auto.id)
        if cur and cur.status == VideoStatus.UPLOADED and any("B 站投稿成功" in t for t, _ in sent_notifications):
            break
        time.sleep(0.03)
    v_auto_done = repo.get_video(v_auto.id)
    assert v_auto_done is not None and v_auto_done.status == VideoStatus.UPLOADED
    assert v_auto_done.bvid == "BV1AutoUp9999"
    assert any("B 站投稿成功" in t and "BV1AutoUp9999" in b for t, b in sent_notifications)

    # Also test upload failure notification (force re-upload with failure flag)
    upload_should_fail["flag"] = True
    r_fail_up = client.post(
        f"/api/videos/{v_auto.id}/upload",
        json={"publish_mode": "private", "delay_hours": 8, "force_reupload": True},
    )
    assert r_fail_up.status_code == 200
    for _ in range(50):
        if any("B 站投稿失败" in t for t, _ in sent_notifications):
            break
        time.sleep(0.03)
    assert any("B 站投稿失败" in t and "mock biliup network error" in b for t, b in sent_notifications)

    # 4) Redacted diagnostics ZIP export strips all secrets from settings & desktop.log
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (cfg.logs_dir / "desktop.log").write_text(
        "INFO starting with Bearer abcdef1234567890 SESSDATA=secret_cookie_val sk-1234567890abcdef123456\n",
        encoding="utf-8",
    )
    r_diag = client.get("/api/system/diagnostics/export")
    assert r_diag.status_code == 200
    assert r_diag.headers["content-type"] == "application/zip"
    assert "auto-yaki-diagnostics-" in r_diag.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(r_diag.content), "r") as zf:
        names = set(zf.namelist())
        assert {"summary.json", "desktop.log", "README.txt"}.issubset(names)
        summary_raw = zf.read("summary.json").decode("utf-8")
        log_raw = zf.read("desktop.log").decode("utf-8")
        assert "SUPER_SECRET_TG_TOKEN" not in summary_raw
        assert "secret-hook-99999" not in summary_raw
        assert "mypassword" not in summary_raw
        assert "secret_cookie_val" not in log_raw
        assert "sk-1234567890abcdef123456" not in log_raw
        assert "abcdef1234567890" not in log_raw
        parsed_summary = json.loads(summary_raw)
        assert parsed_summary["timeouts"]["download_max_minutes"] == 0
        assert parsed_summary["retry"]["max_attempts"] == 2
        assert len(parsed_summary["recent_videos"]) >= 2


def test_cross_engine_adaptive_chunking_per_chunk_cache_stitching_and_retry_guardrails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
    from app.pipeline.ai_chunker import (
        consolidate_chunk_tracks,
        plan_chunk_spans,
        resolve_chunk_policy,
        stitch_chunk_documents,
    )
    from app.pipeline.upload_orchestrator import is_long_cloud_task_timeout, is_retryable_error
    from app.worker import runner as runner_mod

    # 1) All 7 engines expose explicit safe chunk ceilings under `auto` mode
    expected = {
        ("nonoka", "moss-pro"): 20,
        ("nonoka", "mai2"): 25,
        ("nonoka", "scribe"): 30,
        ("nonoka", "moss-local"): 30,
        ("nonoka", "gemini-transcribe"): 45,
        ("nonoka", "finesub"): 60,
        ("finesub", ""): 60,
    }
    for (backend, eng), mins in expected.items():
        pol = resolve_chunk_policy({"chunk_mode": "auto"}, engine_backend=backend, transcription_engine=eng)
        assert pol["chunk_minutes"] == mins

    assert resolve_chunk_policy({"chunk_mode": "off"}, engine_backend="nonoka", transcription_engine="moss-pro")["chunk_minutes"] == 0
    assert resolve_chunk_policy({"chunk_mode": "custom", "chunk_minutes": 15}, engine_backend="nonoka", transcription_engine="moss-pro")["chunk_minutes"] == 15

    # 2) Balanced span planning avoids tiny tail chunks
    assert len(plan_chunk_spans(22 * 60, 20, use_silence_snap=False)) == 1
    spans_60 = plan_chunk_spans(60 * 60, 20, use_silence_snap=False)
    assert len(spans_60) == 3
    assert spans_60[0] == (0.0, 1200.0) and spans_60[2] == (2400.0, 3600.0)

    # 3) Cross-engine permanent-refusal & long-duration MOSS 14001 guardrails
    for fatal_err in (
        "QuotaExhausted: balance is empty",
        "HTTP 402: free hours exhausted",
        "Mai2Error: HTTP 413 Payload Too Large",
        "ScribeRefused: HTTP 403 forbidden",
        "MossProRefused: HTTP 401 unauthorized",
        "JointAsrError: CUDA out of memory",
        "MOSS Pro answered twice in wrong script; use another transcription engine",
        'MossProError: FAILED {"created_at": 1797513878, "updated_at": 1797514731, "error": {"error_code": 14001}}',
    ):
        assert is_retryable_error("ai", fatal_err) is False, f"Should NOT auto-retry: {fatal_err}"

    assert is_long_cloud_task_timeout('{"created_at": 1000, "updated_at": 1850, "error_code": 14001}') is True
    assert is_long_cloud_task_timeout('{"created_at": 1000, "updated_at": 1045, "error_code": 14001}') is False
    assert is_retryable_error("ai", '{"created_at": 1000, "updated_at": 1045, "error_code": 14001}') is True
    assert is_retryable_error("ai", "HTTP 503 Service Unavailable") is True

    # 4) Stitching + cross-chunk voiceprint track consolidation
    doc0 = {
        "schema": 1,
        "rev": 0,
        "subtitles": [{"t0": 10.0, "t1": 15.0, "ja": "でびる1", "zh": "德比1"}],
        "tracks": [{"id": "s1", "name": "S1", "segs": [{"t0": 20.0, "t1": 25.0, "ja": "るん1", "zh": "伦1"}]}],
    }
    doc1 = {
        "schema": 1,
        "rev": 0,
        "subtitles": [{"t0": 5.0, "t1": 9.0, "ja": "るん2", "zh": "伦2"}],
        "tracks": [{"id": "s1", "name": "S1", "segs": [{"t0": 12.0, "t1": 18.0, "ja": "でびる2", "zh": "德比2"}]}],
    }
    stitched = stitch_chunk_documents(
        [(0.0, 1200.0, doc0), (1200.0, 2400.0, doc1)],
        video_id="loc_abcdef123456",
        title="Collab",
        preserve_chunk_main_tracks=True,
    )
    # Without voiceprints: _chunk_main tracks promote back into primary subtitles (never gray)
    no_vp_doc, _ = consolidate_chunk_tracks(stitched, track_speaker_colors={}, host_vtuber_name="德比")
    assert [s["t0"] for s in no_vp_doc["subtitles"]] == [10.0, 1205.0]

    # With voiceprints: Debiru (c0_main + c1_s1) merges into subtitles; Lunlun (c0_s1 + c1_main) merges into 1 track
    vp_doc, vp_colors = consolidate_chunk_tracks(
        stitched,
        track_speaker_colors={
            "c0_main": ("德比", "#9333EA"),
            "c0_s1": ("伦伦", "#479BFF"),
            "c1_main": ("伦伦", "#479BFF"),
            "c1_s1": ("德比", "#9333EA"),
        },
        host_vtuber_name="德比",
    )
    assert [s["t0"] for s in vp_doc["subtitles"]] == [10.0, 1212.0]
    assert len(vp_doc["tracks"]) == 1
    assert [s["t0"] for s in vp_doc["tracks"][0]["segs"]] == [20.0, 1205.0]
    assert list(vp_colors.values()) == [("伦伦", "#479BFF")]

    # 5) End-to-end chunked SerialWorker._run_ai_stage with per-chunk cache resume (skips completed chunks!)
    nonoka_dir = tmp_path / "nonoka_data"
    nonoka_dir.mkdir(parents=True, exist_ok=True)
    call_media_ids: list[str] = []

    class _FakeChunkAdapter(SubtitleEngineAdapter):
        def detect(self) -> EngineDetectionResult:
            return EngineDetectionResult(status=NonokaStatus.READY, message="ok", data_dir=str(nonoka_dir))

        def start_session(self) -> dict[str, Any]:
            return {"ok": True}

        def stop_session(self) -> None:
            return None

        def start_task(self, request: SubtitleTaskRequest) -> dict[str, Any]:
            call_media_ids.append(request.video_id)
            return {"task_id": f"tid_{len(call_media_ids)}"}

        def get_task_status(self, task_id: str) -> dict[str, Any]:
            # First attempt of chunk 2 (`tid_3`) stays failed; retry creates `tid_4` which completes
            if task_id == "tid_3":
                return {"state": "failed", "stage": "transcribe", "error": {"message": "HTTP 503 transient"}}
            return {"state": "completed", "stage": "done", "progress": 1.0}

        def get_task_events(self, task_id: str, *, after: int = 0) -> dict[str, Any]:
            return {"events": [], "next_cursor": after}

        def get_document(self, video_id: str) -> dict[str, Any]:
            return {
                "schema": 1,
                "rev": 0,
                "video_id": video_id,
                "subtitles": [
                    {"t0": float(t), "t1": float(t + 10), "ja": f"line-{video_id}-{t}", "zh": f"中-{video_id}-{t}"}
                    for t in (10, 160, 310, 460, 610, 760, 910, 1060, 1180)
                ],
                "tracks": [],
            }

        def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
            return document

        def llm_complete(self, **kwargs: Any) -> dict[str, Any]:
            return {"content": "{}"}

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    repo = app.state.repo
    worker = app.state.worker
    worker._adapter_factory = lambda: _FakeChunkAdapter()
    worker._ai_poll_interval_sec = 0.01

    repo.set_setting("ai", {"transcription_engine": "moss-pro", "chunk_mode": "auto"})

    def _fake_extract(source_media: Path, dest_dir: Path, *, start_sec: float, end_sec: float, **kwargs: Any):
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / "chunk.flac"
        out.write_bytes(b"fake-flac")
        return out, end_sec - start_sec

    monkeypatch.setattr(runner_mod, "extract_ai_chunk", _fake_extract)
    monkeypatch.setattr(
        runner_mod,
        "plan_chunk_spans",
        lambda total, mins, **_kw: plan_chunk_spans(total, mins, use_silence_snap=False),
    )

    wd = cfg.videos_dir / "youtube_chunk_resume"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "source.mp4").write_bytes(b"fake-mp4")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="chunk_resume",
        source_url="https://www.youtube.com/watch?v=chunk_resume",
        vtuber_id=None,
        title_orig="60 Min Collab",
        duration_sec=3600,
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec.id, work_dir=str(wd))

    # First run: chunks 0 & 1 complete and cache to disk; chunk 2 fails on 503
    worker._run_ai_stage(repo.get_video(rec.id))  # type: ignore[arg-type]
    assert len(call_media_ids) == 3
    v_mid = repo.get_video(rec.id)
    assert v_mid is not None and v_mid.status == VideoStatus.FAILED

    # Second run (resume): chunks 0 & 1 MUST be skipped from cache -> only chunk 2 calls start_task!
    repo.update_video(rec.id, status=VideoStatus.QUEUED_AI)
    worker._run_ai_stage(repo.get_video(rec.id))  # type: ignore[arg-type]
    assert len(call_media_ids) == 4  # only 1 new call for chunk 2!
    v_ok = repo.get_video(rec.id)
    assert v_ok is not None and v_ok.status == VideoStatus.COLORING_ASS

    merged_doc = json.loads((wd / "nonoka_document.json").read_text(encoding="utf-8"))
    t0_list = [s["t0"] for s in merged_doc["subtitles"]]
    assert len(t0_list) == 27
    assert t0_list[0] == 10.0 and t0_list[9] == 1210.0 and t0_list[18] == 2410.0 and t0_list[-1] == 3580.0
    # Stitched full document also written to Nonoka DocumentStore for direct desktop editing
    assert (nonoka_dir / "documents" / v_ok.nonoka_video_id / "document.json").is_file()

    # `fresh=true` retry clears `ai_chunks` cleanly
    assert (wd / "ai_chunks").is_dir()
    assert client.post(f"/api/videos/{rec.id}/retry?fresh=true").status_code == 200
    assert not (wd / "ai_chunks").exists()


def test_chunk_qa_poison_skip_rescue_cached_recovery_and_voiceprint_compaction(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
    from app.pipeline.ai_chunker import (
        consolidate_chunk_tracks,
        inspect_chunk_quality,
        plan_chunk_spans,
        plan_rescue_subspans,
        save_chunk_manifest,
    )
    from app.pipeline.voiceprint import (
        EMBEDDING_DIM,
        VoiceprintEntry,
        extract_vtuber_aliases,
        is_vtuber_mentioned,
        match_tracks_to_vtubers,
        pick_representative_segments_for_track,
    )
    from app.worker import runner as runner_mod

    # 1) Quality inspection catches exact MOSS Pro 49s repetition-loop collapse & passes healthy chunks
    collapsed_chunk0 = {
        "subtitles": [{"t0": 45.84, "t1": 48.14, "ja": "開けましたー！", "zh": "开播啦！"}],
        "tracks": [],
    }
    qa_bad = inspect_chunk_quality(collapsed_chunk0, 1112.5)
    assert qa_bad.ok is False
    assert qa_bad.gap_type == "tail"
    assert abs(qa_bad.gap_start - 48.14) < 0.01

    healthy_chunk = {
        "subtitles": [
            {"t0": float(t), "t1": float(t + 15), "ja": f"ok-{t}", "zh": f"正常-{t}"}
            for t in (5, 160, 320, 480, 640, 800, 960, 1070)
        ],
        "tracks": [],
    }
    assert inspect_chunk_quality(healthy_chunk, 1100.0).ok is True

    # Poison-skip rescue skips past 48.14s + 8s (~56.14s) and splits 56..1112.5 into short sub-spans (<=8 min each)
    subspans, keep_before, keep_after = plan_rescue_subspans(
        0.0, 1112.5, qa_bad, base_chunk_minutes=20, use_silence_snap=False
    )
    assert len(subspans) in (2, 3)
    assert subspans[0][0] >= 55.0 and subspans[-1][1] == 1112.5
    assert keep_before > 48.14 and keep_after > 1112.5

    # 2) Core-name aliases & multi-utterance solo clip selection + cast-confirmed voiceprint matching
    assert is_vtuber_mentioned("黒井しば【にじさんじの犬】", "【雑談】30の質問【でびでび・でびる 黒井しば ルンルン】")
    assert is_vtuber_mentioned("ルンルン / Lunlun【にじさんじ】", "【雑談】30の質問【でびでび・でびる 黒井しば ルンルン】")
    assert "lunlun" in extract_vtuber_aliases("ルンルン / Lunlun【にじさんじ】")

    solo_clips = pick_representative_segments_for_track(
        [
            {"t0": 10.0, "t1": 20.0},  # completely overlapped by other speaker
            {"t0": 40.0, "t1": 48.0},  # clean solo
            {"t0": 90.0, "t1": 97.0},  # clean solo
        ],
        other_intervals=[(10.0, 20.0)],
        max_clips=2,
    )
    assert [c[0] for c in solo_clips] == [40.0, 90.0]

    def _vec(idx: int, second_idx: int | None = None, w1: float = 1.0, w2: float = 0.0) -> list[float]:
        v = [0.0] * EMBEDDING_DIM
        v[idx] = w1
        if second_idx is not None:
            v[second_idx] = w2
        return v

    bank = [
        VoiceprintEntry(vtuber_id=1, vtuber_name="ルンルン / Lunlun【にじさんじ】", primary_color="#479bff", embedding=_vec(0)),
        VoiceprintEntry(vtuber_id=2, vtuber_name="でびでび・でびる", primary_color="#444c7d", embedding=_vec(1)),
        VoiceprintEntry(vtuber_id=3, vtuber_name="黒井しば【にじさんじの犬】", primary_color="#ffa300", embedding=_vec(2)),
    ]
    # BGM-degraded ~0.50 raw cosine + 0.06 alias boost = 0.56 with clear margin -> matches cast-confirmed VTBs!
    matches = match_tracks_to_vtubers(
        track_embeddings={
            "c1_diar1": _vec(0, 10, 0.50, 0.866),
            "c1_diar2": _vec(2, 11, 0.51, 0.860),
        },
        track_sample_lines={"c1_diar1": ["a"], "c1_diar2": ["b"]},
        voiceprint_bank=bank,
        mentioned_text="【雑談】30の質問【でびでび・でびる 黒井しば ルンルン】",
    )
    assert matches["c1_diar1"].vtuber_id == 1 and matches["c1_diar1"].method == "voiceprint"
    assert matches["c1_diar2"].vtuber_id == 3 and matches["c1_diar2"].method == "voiceprint"

    # 3) Cross-chunk track compaction collapses 6 fragmented gray chunk tracks into 2 clean continuous lanes
    fragmented_doc = {
        "schema": 1,
        "rev": 0,
        "subtitles": [{"t0": 1120.0, "t1": 1125.0, "ja": "h1", "zh": "主1"}],
        "tracks": [
            {"id": "c1_diar1", "name": "s1", "segs": [{"t0": 1130.0, "t1": 1140.0, "ja": "g1a", "zh": "客1a"}]},
            {"id": "c1_diar2", "name": "s2", "segs": [{"t0": 1150.0, "t1": 1160.0, "ja": "g2a", "zh": "客2a"}]},
            {"id": "c2_diar1", "name": "s1", "segs": [{"t0": 2230.0, "t1": 2240.0, "ja": "g2b", "zh": "客2b"}]},
            {"id": "c2_diar2", "name": "s2", "segs": [{"t0": 2250.0, "t1": 2260.0, "ja": "g1b", "zh": "客1b"}]},
            {"id": "c3_diar1", "name": "s1", "segs": [{"t0": 3330.0, "t1": 3340.0, "ja": "g1c", "zh": "客1c"}]},
            {"id": "c3_diar2", "name": "s2", "segs": [{"t0": 3350.0, "t1": 3360.0, "ja": "g2c", "zh": "客2c"}]},
            {"id": "c3_main", "_chunk_main": True, "name": "m", "segs": [{"t0": 3310.0, "t1": 3320.0, "ja": "d", "zh": "德"}]},
        ],
    }
    compacted, comp_colors = consolidate_chunk_tracks(
        fragmented_doc,
        track_speaker_colors={"c3_main": ("でびでび・でびる", "#444c7d")},
        host_vtuber_name="黒井しば【にじさんじの犬】",
        track_embeddings={
            "c1_diar1": _vec(0), "c2_diar2": _vec(0), "c3_diar1": _vec(0),
            "c1_diar2": _vec(2), "c2_diar1": _vec(2), "c3_diar2": _vec(2),
        },
    )
    # 7 tracks compacted cleanly into 3 tracks: matched VTB first + 2 cross-chunk clustered guest tracks!
    assert len(compacted["tracks"]) == 3
    assert compacted["tracks"][0]["id"] == "vtb_1"
    assert compacted["tracks"][0]["name"] == "でびでび・でびる"
    assert comp_colors["vtb_1"] == ("でびでび・でびる", "#444c7d")
    guest_t0s = sorted([s["t0"] for s in t["segs"]] for t in compacted["tracks"][1:])
    assert guest_t0s == [[1130.0, 2250.0, 3330.0], [1150.0, 2230.0, 3350.0]]

    # 4) End-to-end cascaded multi-round rescue on cached broken chunk_000 (skips healthy chunk_001..003!):
    #    Simulates Round 1's first sub-chunk stalling at 125s (exact `lYibIbL7wxw` `03:02` bug!), then
    #    verifies Round 2 automatically heals ONLY the remaining mid-chunk gap!
    nonoka_dir = tmp_path / "nonoka_data"
    nonoka_dir.mkdir(parents=True, exist_ok=True)
    started_titles: list[str] = []
    req_durations_by_vid: dict[str, float] = {}
    stall_first_r1_sub = {"done": False}

    class _RescueAdapter(SubtitleEngineAdapter):
        def detect(self) -> EngineDetectionResult:
            return EngineDetectionResult(status=NonokaStatus.READY, message="ok", data_dir=str(nonoka_dir))

        def start_session(self) -> dict[str, Any]:
            return {"ok": True}

        def stop_session(self) -> None:
            return None

        def start_task(self, request: SubtitleTaskRequest) -> dict[str, Any]:
            started_titles.append(request.title)
            req_durations_by_vid[request.video_id] = float(request.duration_sec or 300.0)
            return {"task_id": f"rtid_{len(started_titles)}"}

        def get_task_status(self, task_id: str) -> dict[str, Any]:
            return {"state": "completed", "stage": "done", "progress": 1.0}

        def get_task_events(self, task_id: str, *, after: int = 0) -> dict[str, Any]:
            return {"events": [], "next_cursor": after}

        def get_document(self, video_id: str) -> dict[str, Any]:
            dur = req_durations_by_vid.get(video_id, 350.0)
            # First Round-1 rescue sub-chunk simulates a 2nd repetition stall at 120s (leaving a >220s internal gap!)
            if not stall_first_r1_sub["done"]:
                stall_first_r1_sub["done"] = True
                return {
                    "schema": 1,
                    "rev": 0,
                    "video_id": video_id,
                    "subtitles": [
                        {"t0": 5.0, "t1": 15.0, "ja": "r1-part-a", "zh": "补跑前"},
                        {"t0": 110.0, "t1": 120.0, "ja": "r1-stall-pt", "zh": "卡死前"},
                    ],
                    "tracks": [],
                }
            # Every other sub-chunk (and Round 2!) returns healthy dense subtitles across its full duration
            pts = list(range(5, max(20, int(dur) - 10), 120))
            if not pts or (dur - pts[-1]) > 40:
                pts.append(max(10, int(dur) - 12))
            return {
                "schema": 1,
                "rev": 0,
                "video_id": video_id,
                "subtitles": [
                    {"t0": float(t), "t1": float(t + 10), "ja": f"ok-{video_id}-{t}", "zh": f"正常-{t}"}
                    for t in pts
                ],
                "tracks": [],
            }

        def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
            return document

        def llm_complete(self, **kwargs: Any) -> dict[str, Any]:
            return {"content": "{}"}

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    worker = app.state.worker
    worker._adapter_factory = lambda: _RescueAdapter()
    worker._ai_poll_interval_sec = 0.01
    repo.set_setting("ai", {"transcription_engine": "moss-pro", "chunk_mode": "auto"})

    def _fake_extract(source_media: Path, dest_dir: Path, *, start_sec: float, end_sec: float, **kwargs: Any):
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / "chunk.flac"
        out.write_bytes(b"fake-flac")
        return out, end_sec - start_sec

    monkeypatch.setattr(runner_mod, "extract_ai_chunk", _fake_extract)
    monkeypatch.setattr(runner_mod, "check_span_has_audio_activity", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        runner_mod,
        "plan_chunk_spans",
        lambda total, mins, **_kw: plan_chunk_spans(total, mins, use_silence_snap=False),
    )
    monkeypatch.setattr(
        runner_mod,
        "plan_rescue_subspans",
        lambda s, e, qa, **kw: plan_rescue_subspans(s, e, qa, base_chunk_minutes=kw.get("base_chunk_minutes", 20), use_silence_snap=False),
    )

    wd = cfg.videos_dir / "youtube_rescue_demo"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "source.mp4").write_bytes(b"fake-mp4")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="rescue_demo",
        source_url="https://www.youtube.com/watch?v=rescue_demo",
        vtuber_id=None,
        title_orig="73 Min Collab",
        duration_sec=4381,
        status=VideoStatus.QUEUED_AI,
    )
    repo.update_video(rec.id, work_dir=str(wd), nonoka_video_id="loc_924a4dbed0cb")

    # Pre-seed manifest matching runner's exact manifest_sig: chunk_000 is broken (1 line), chunks 1..3 are healthy!
    ai_cfg = repo.get_setting("ai", {}) or {}
    from app.adapters.base import SubtitleTaskRequest as _STR
    from app.worker.runner import compute_ai_task_signature
    import hashlib

    dummy_req = _STR(
        media_path=wd / "source.mp4",
        video_id="loc_924a4dbed0cb",
        title="73 Min Collab",
        duration_sec=4381.0,
        transcription_engine="moss-pro",
        knowledge="none",
    )
    tsig = compute_ai_task_signature("nonoka", dummy_req)
    msig = hashlib.sha256(f"{tsig}|20|audio|4381.0".encode("utf-8")).hexdigest()[:16]
    spans4 = plan_chunk_spans(4381.0, 20, use_silence_snap=False)
    assert len(spans4) == 4
    chunks_root = wd / "ai_chunks"
    entries = []
    for idx, (a, b) in enumerate(spans4):
        doc_p = chunks_root / f"chunk_{idx:03d}" / "document.json"
        doc_p.parent.mkdir(parents=True, exist_ok=True)
        doc_payload = collapsed_chunk0 if idx == 0 else healthy_chunk
        doc_p.write_text(json.dumps(doc_payload, ensure_ascii=False), encoding="utf-8")
        entries.append(
            {
                "index": idx,
                "media_id": f"loc_{idx:012x}",
                "start_sec": a,
                "end_sec": b,
                "nonoka_task_id": f"old_{idx}",
                "status": "completed",
                "doc_file": f"chunk_{idx:03d}/document.json",
            }
        )
    save_chunk_manifest(
        chunks_root / "manifest.json",
        {"sig": msig, "engine_key": "moss-pro", "chunk_minutes": 20, "total_duration_sec": 4381.0, "chunks": entries},
    )

    worker._run_ai_stage(repo.get_video(rec.id))  # type: ignore[arg-type]
    # Healthy chunks 1, 2, 3 were SKIPPED; Round 1 ran on chunk_000 AND Round 2 automatically healed the 2nd stall!
    assert all("补跑" in t for t in started_titles)
    assert any("R1-" in t for t in started_titles)
    assert any("R2-" in t for t in started_titles)

    merged = json.loads((wd / "nonoka_document.json").read_text(encoding="utf-8"))
    all_t0 = sorted(
        [s["t0"] for s in merged.get("subtitles") or []]
        + [s["t0"] for t in (merged.get("tracks") or []) for s in (t.get("segs") or [])]
    )
    # Preserved original 45.84s line + Round 1 + Round 2 healed mid-gap (no >180s gap left in chunk 0!) + chunks 1..3!
    assert any(abs(t - 45.84) < 0.1 for t in all_t0)
    assert any(200.0 < t < 400.0 for t in all_t0)  # healed by Round 2!
    assert any(t > 3500.0 for t in all_t0)
    chunk0_final = json.loads((chunks_root / "chunk_000" / "document.json").read_text(encoding="utf-8"))
    assert inspect_chunk_quality(chunk0_final, spans4[0][1] - spans4[0][0]).ok is True

    # Manifest recorded `rescue_rounds == 2` and subsequent run skips completely (0 extra calls!)
    manifest_after = json.loads((chunks_root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_after["chunks"][0].get("rescue_attempted") is True
    assert manifest_after["chunks"][0].get("rescue_rounds") == 2


def test_auto_update_asset_download_zip_guard_busy_protection_and_swap_script(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import hashlib
    import io
    import time
    import zipfile

    from app.api import routes as routes_mod
    from app.system import updater as updater_mod
    from app.system.updater import (
        AppUpdateManager,
        build_windows_updater_script,
        is_allowed_update_url,
        safe_extract_update_zip,
        select_windows_release_asset,
    )

    # 1) URL allowlist & Windows release asset selection
    assert is_allowed_update_url("https://github.com/yisibuwang/auto-yaki/releases/download/v1.1.0/AutoYaki-V1.1-win64.zip")
    assert is_allowed_update_url("https://objects.githubusercontent.com/github-production-release-asset/foo.zip")
    assert not is_allowed_update_url("http://github.com/yisibuwang/auto-yaki/releases/download/v1.1.0/a.zip")
    assert not is_allowed_update_url("https://evil.example.com/AutoYaki-V1.1-win64.zip")

    picked = select_windows_release_asset(
        [
            {"name": "source-code.zip", "browser_download_url": "https://github.com/a/b/source-code.zip", "size": 999999},
            {"name": "AutoYaki-V1.1-linux.zip", "browser_download_url": "https://github.com/a/b/AutoYaki-V1.1-linux.zip", "size": 500000},
            {"name": "AutoYaki-V1.1-win64.zip", "browser_download_url": "https://github.com/a/b/AutoYaki-V1.1-win64.zip", "size": 30000000},
        ]
    )
    assert picked is not None and picked["name"] == "AutoYaki-V1.1-win64.zip"

    # 2) Zip-Slip guard, missing-exe guard, and portable `data/` preservation guard
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwn")
    try:
        safe_extract_update_zip(evil_zip, tmp_path / "ext_evil")
        raise AssertionError("Should reject Zip-Slip")
    except ValueError as exc:
        assert "穿越" in str(exc) or "非法" in str(exc)

    no_exe_zip = tmp_path / "no_exe.zip"
    with zipfile.ZipFile(no_exe_zip, "w") as zf:
        zf.writestr("AutoYaki/readme.txt", "hi")
    try:
        safe_extract_update_zip(no_exe_zip, tmp_path / "ext_noexe")
        raise AssertionError("Should reject zip missing AutoYaki.exe")
    except ValueError as exc:
        assert "AutoYaki.exe" in str(exc)

    good_zip_buf = io.BytesIO()
    with zipfile.ZipFile(good_zip_buf, "w") as zf:
        zf.writestr("AutoYaki/AutoYaki.exe", b"MZ-NEW-BINARY-V11")
        zf.writestr("AutoYaki/_internal/core.dll", b"new-dll")
        # Even if a zip mistakenly contained `data/`, extractor MUST strip it so user data is never touched!
        zf.writestr("AutoYaki/data/auto_yaki.db", b"should-be-stripped")
    good_zip_bytes = good_zip_buf.getvalue()
    good_sha256 = hashlib.sha256(good_zip_bytes).hexdigest()

    good_zip = tmp_path / "AutoYaki-V1.1-win64.zip"
    good_zip.write_bytes(good_zip_bytes)
    payload_root = safe_extract_update_zip(good_zip, tmp_path / "ext_good")
    assert (payload_root / "AutoYaki.exe").is_file()
    assert (payload_root / "_internal" / "core.dll").is_file()
    assert not (payload_root / "data").exists()

    # 3) Transactional PowerShell swap script handles Chinese paths, preserves `data/`, and rolls back on failure
    fake_install = tmp_path / "桌面测试" / "AutoYaki"
    fake_install.mkdir(parents=True, exist_ok=True)
    ps_script = build_windows_updater_script(
        parent_pid=12345,
        install_dir=fake_install,
        payload_dir=payload_root,
        stage_root=tmp_path / "stage",
        log_path=fake_install / "data" / "logs" / "updater.log",
    )
    assert "桌面测试" in ps_script
    assert "$item.Name -ieq 'data'" in ps_script
    assert "Rolling back" in ps_script
    assert "Start-Process -FilePath $exePath" in ps_script

    # 4) End-to-end AppUpdateManager + FastAPI routes (auto-download on check-update, busy guard, apply script)
    busy_flag = {"busy": True}
    cfg = AppConfig(data_dir=tmp_path / "app_data")
    app = create_app(cfg, start_background=False)
    # Replace updater with one pointing at fake_install and controlled busy flag
    mgr = AppUpdateManager(
        logs_dir=cfg.logs_dir,
        events=app.state.events,
        is_busy_fn=lambda: busy_flag["busy"],
        install_dir_override=fake_install,
        countdown_seconds=0,
    )
    app.state.updater = mgr

    # Re-create clean app router bound to our test AppUpdateManager via dependency injection on a fresh FastAPI
    from fastapi import FastAPI
    from app.api.routes import create_router

    test_app = FastAPI()
    test_app.include_router(
        create_router(
            cfg,
            app.state.repo,
            app.state.worker,
            app.state.scheduler,
            app.state.events,
            autostart=app.state.autostart,
            nonoka_sessions=app.state.nonoka_sessions,
            updater=mgr,
            enable_background_avatar_sync=False,
        )
    )
    client = TestClient(test_app)

    asset_url = "https://github.com/yisibuwang/auto-yaki/releases/download/v1.1.0/AutoYaki-V1.1-win64.zip"

    def _fake_check_github_update(*, current_version: str = "V1.0", proxy: str = "", timeout: float = 8.0) -> dict[str, Any]:
        return {
            "status": "update_available",
            "current_version": current_version,
            "latest_version": "v1.1.0",
            "has_update": True,
            "release_name": "Auto-Yaki V1.1",
            "release_notes": "自动更新测试版",
            "release_url": "https://github.com/yisibuwang/auto-yaki/releases/tag/v1.1.0",
            "published_at": "2026-12-18T00:00:00Z",
            "message": "发现新版本 v1.1.0",
            "asset_name": "AutoYaki-V1.1-win64.zip",
            "asset_url": asset_url,
            "asset_size": len(good_zip_bytes),
            "asset_sha256": good_sha256,
            "self_update_supported": True,
            "can_auto_update": True,
        }

    class _FakeStreamResp:
        status_code = 200
        url = asset_url
        headers = {"content-length": str(len(good_zip_bytes))}

        def __enter__(self) -> "_FakeStreamResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def iter_bytes(self, chunk_size: int = 131072):
            yield good_zip_bytes

    class _FakeHttpxClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def stream(self, method: str, url: str) -> _FakeStreamResp:
            return _FakeStreamResp()

    monkeypatch.setattr(routes_mod, "check_github_update", _fake_check_github_update)
    monkeypatch.setattr(updater_mod.httpx, "Client", _FakeHttpxClient)

    # Trigger check-update?auto_download=true while worker is BUSY -> downloads & waits safely for idle!
    r_chk = client.get("/api/system/check-update?auto_download=true")
    assert r_chk.status_code == 200
    assert r_chk.json()["has_update"] is True
    assert r_chk.json()["can_auto_update"] is True

    # Poll until waiting_for_idle (max 3s)
    deadline = time.monotonic() + 3.0
    st = {}
    while time.monotonic() < deadline:
        st = client.get("/api/system/update/status").json()
        if st["state"] == "waiting_for_idle":
            break
        time.sleep(0.05)
    assert st["state"] == "waiting_for_idle"
    assert st["progress_pct"] == 100.0

    # While worker is busy, `POST /api/system/update/apply` refuses with HTTP 409 (never kills active render/upload!)
    r_busy = client.post("/api/system/update/apply", json={"force": False})
    assert r_busy.status_code == 409

    # Cancel idle-wait keeps the verified staged package ready for manual apply
    r_cancel = client.post("/api/system/update/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["state"] == "ready_to_apply"

    # Once worker becomes idle, apply_update(spawn_updater=False) writes UTF-8-BOM apply_update.ps1
    busy_flag["busy"] = False
    applied = mgr.apply_update(force=False, spawn_updater=False)
    assert applied["state"] == "applying"
    script_file = Path(applied["script_path"])
    assert script_file.is_file()
    raw_bytes = script_file.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for PowerShell 5.1 Chinese path safety

    # Settings toggle persists `auto_update`
    r_set = client.put("/api/settings", json={"values": {"auto_update": {"enabled": False, "auto_apply_when_idle": False}}})
    assert r_set.status_code == 200
    assert client.get("/api/system/status").json()["auto_update"] == {
        "enabled": False,
        "auto_apply_when_idle": False,
    }


def test_v11_wespeaker_unpadded_helper_contract():
    from app.pipeline import voiceprint as vp

    for helper in (vp._EXTRACT_HELPER_CODE, vp._BATCH_EXTRACT_HELPER_CODE):
        assert "diarizen_embed" not in helper
        assert "compute_fbank" in helper
        assert "loaded_model" in helper
        assert "WIN_SAMPLES = 16 * 16000" in helper
        assert "HOP_SAMPLES = 8 * 16000" in helper
        # Verify unpadded short clip call: compute_fbank called directly with weights matching fbank frames
        assert "weights = torch.ones((1, fbank.shape[1])" in helper
    # Batch helper loads the TorchScript model once outside the track loop
    assert vp._BATCH_EXTRACT_HELPER_CODE.index("with (loaded_model(") < vp._BATCH_EXTRACT_HELPER_CODE.index(
        "for tid, wav_list in groups.items():"
    )


def test_v11_nonoka_sync_pieces_and_status(tmp_path: Path):
    from app.pipeline.nonoka_sync import (
        compute_document_hash,
        compute_pieces_hash,
        inspect_nonoka_sync_status,
        join_pieces,
        normalize_pieces,
        pieces_to_dicts,
        remap_document_for_pieces,
        save_render_sync_state,
        src_to_out,
    )

    # Normalization, contiguous split joining, and full-span collapse
    norm = normalize_pieces(
        [{"t0": 10.0, "t1": 20.0}, {"t0": 20.02, "t1": 30.0}, {"t0": 50.0, "t1": 50.01}, {"t0": 40.0, "t1": 48.0}],
        duration_sec=60.0,
    )
    assert norm == [(10.0, 20.0), (20.0, 30.0), (40.0, 48.0)]
    joined = join_pieces(norm, duration_sec=60.0)
    assert joined == [(10.0, 30.0), (40.0, 48.0)]
    assert join_pieces([(0.0, 60.0)], duration_sec=60.0) == []

    # Time remapping
    assert round(src_to_out(joined, 5.0), 3) == 0.0
    assert round(src_to_out(joined, 15.0), 3) == 5.0
    assert round(src_to_out(joined, 35.0), 3) == 20.0
    assert round(src_to_out(joined, 44.0), 3) == 24.0
    assert round(src_to_out(joined, 99.0), 3) == 28.0

    src_doc = {
        "schema": 1,
        "rev": 1,
        "subtitles": [
            {"t0": 2.0, "t1": 4.0, "ja": "deleted", "zh": "被删掉"},
            {"t0": 12.0, "t1": 16.0, "ja": "keep1", "zh": "保留一"},
            {"t0": 32.0, "t1": 36.0, "ja": "gap", "zh": "空隙"},
            {"t0": 41.0, "t1": 45.0, "ja": "keep2", "zh": "保留二"},
        ],
        "tracks": [],
        "track_meta": {"name": "Main"},
        "styles": "",
        "effects": [],
    }
    remapped = remap_document_for_pieces(src_doc, joined)
    assert [s["zh"] for s in remapped["subtitles"]] == ["保留一", "保留二"]
    assert remapped["subtitles"][0]["t0"] == 2.0 and remapped["subtitles"][0]["t1"] == 6.0
    assert remapped["subtitles"][1]["t0"] == 21.0 and remapped["subtitles"][1]["t1"] == 25.0
    # Source document untouched!
    assert len(src_doc["subtitles"]) == 4

    # inspect_nonoka_sync_status: clean -> subtitle edit -> video cut
    ndata = tmp_path / "nonoka_data"
    media_id = "loc_aabbccddeeff"
    doc_dir = ndata / "documents" / media_id
    doc_dir.mkdir(parents=True)
    doc_file = doc_dir / "document.json"
    doc_file.write_text(json.dumps(src_doc, ensure_ascii=False), encoding="utf-8")
    lib_file = ndata / "library.json"
    lib_file.write_text(
        json.dumps([{"id": media_id, "duration": 60.0, "sourcePath": "source.mp4"}], ensure_ascii=False),
        encoding="utf-8",
    )
    wdir = tmp_path / "work"
    wdir.mkdir()
    save_render_sync_state(
        wdir,
        {
            "doc_rev": 1,
            "doc_hash": compute_document_hash(src_doc),
            "video_edit_pieces": [],
            "video_edit_hash": compute_pieces_hash([]),
            "effective_duration_sec": 60.0,
        },
    )

    clean = inspect_nonoka_sync_status(nonoka_data_dir=ndata, media_id=media_id, work_dir=wdir, source_duration_sec=60.0)
    assert clean["available"] is True and clean["has_changes"] is False

    # Edit subtitle text
    edited_doc = {**src_doc, "rev": 2, "subtitles": [{**src_doc["subtitles"][1], "zh": "已精修"}]}
    doc_file.write_text(json.dumps(edited_doc, ensure_ascii=False), encoding="utf-8")
    # Also cut video in library.json
    lib_file.write_text(
        json.dumps(
            [{"id": media_id, "duration": 60.0, "videoEdit": {"pieces": pieces_to_dicts(joined)}}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dirty = inspect_nonoka_sync_status(nonoka_data_dir=ndata, media_id=media_id, work_dir=wdir, source_duration_sec=60.0)
    assert dirty["has_changes"] is True
    assert dirty["subtitle_changed"] is True
    assert dirty["video_edit_changed"] is True
    assert dirty["effective_duration_sec"] == 28.0
    assert "2 段" in dirty["video_edit_summary"]


def test_v11_renderer_pieces_filter_graph_and_optional_real_ffmpeg(tmp_path: Path):
    import shutil
    import subprocess
    from app.adapters.nonoka_library import probe_media_info
    from app.pipeline.renderer import RenderConfig, VideoRenderer, build_pieces_filter_graph

    ass_file = tmp_path / "含中文字幕.ass"
    ass_file.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 180\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,Cut Test\n",
        encoding="utf-8-sig",
    )
    renderer = VideoRenderer(RenderConfig(prefer_nvenc=False, preset="ultrafast"))
    cmd = renderer.build_command(
        tmp_path / "in.mp4",
        ass_file,
        tmp_path / "out.mp4",
        use_nvenc=False,
        pieces=[(0.5, 1.5), (2.5, 3.5)],
        has_audio=True,
    )
    assert "-filter_complex" in cmd
    assert "[vo]" in cmd and "[ac]" in cmd
    graph = build_pieces_filter_graph([(0.5, 1.5), (2.5, 3.5)], ass_filter="ass='x'", has_audio=True)
    assert "concat=n=2:v=0:a=1[ac]" in graph
    assert "afade=t=in" in graph and "apad=whole_dur=1" in graph

    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        src_mp4 = tmp_path / "synth_4s.mp4"
        rc = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=320x180:d=4:r=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(src_mp4),
            ],
            check=False,
        ).returncode
        if rc == 0 and src_mp4.is_file():
            out_mp4 = tmp_path / "cut_out.mp4"
            res = renderer.render(src_mp4, ass_file, out_mp4, duration_sec=4.0, pieces=[(0.5, 1.5), (2.5, 3.5)], has_audio=True)
            assert res.output_path.is_file() and res.size_bytes > 1000
            out_dur, _w, _h = probe_media_info(out_mp4, ffprobe_bin="ffprobe")
            assert 1.7 <= out_dur <= 2.3


def test_v11_nonoka_process_match_library_preserve_and_open_restart(tmp_path: Path, monkeypatch):
    from app.adapters.nonoka_detector import is_nonoka_desktop_process_name
    from app.adapters.nonoka_library import register_in_nonoka_library
    from app.api import routes as routes_mod

    assert is_nonoka_desktop_process_name("Nonoka-Sub-X-0.9.3-windows-amd64.exe") is True
    assert is_nonoka_desktop_process_name("nonoka-x.exe") is True
    assert is_nonoka_desktop_process_name("custom-editor.exe", extra_exe_name=r"E:\tools\custom-editor.exe") is True
    assert is_nonoka_desktop_process_name("AutoYaki.exe") is False
    assert is_nonoka_desktop_process_name("python.exe") is False

    # register_in_nonoka_library must preserve existing user `videoEdit`
    ndata = tmp_path / "nonoka_data"
    ndata.mkdir()
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"video-bytes-for-fp")
    media_id = "loc_112233445566"
    first = register_in_nonoka_library(nonoka_data_dir=ndata, media_path=src_mp4, media_id=media_id, title="Old")
    lib_path = ndata / "library.json"
    entries = json.loads(lib_path.read_text(encoding="utf-8"))
    entries[0]["videoEdit"] = {"pieces": [{"t0": 1.0, "t1": 5.0}]}
    lib_path.write_text(json.dumps(entries), encoding="utf-8")
    second = register_in_nonoka_library(nonoka_data_dir=ndata, media_path=src_mp4, media_id=media_id, title="New")
    assert second["id"] == first["id"]
    assert second["title"] == "New"
    assert second["videoEdit"] == {"pieces": [{"t0": 1.0, "t1": 5.0}]}

    # Test open-in-nonoka restart ordering: terminate -> write library -> launch
    cfg = AppConfig(data_dir=tmp_path / "app_data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    fake_exe = tmp_path / "Nonoka-Sub-X-0.9.3-windows-amd64.exe"
    fake_exe.write_bytes(b"exe")
    repo.set_setting("nonoka", {"data_dir": str(ndata), "desktop_exe": str(fake_exe)})
    vdir = cfg.videos_dir / "youtube_open_test"
    vdir.mkdir(parents=True)
    (vdir / "source.mp4").write_bytes(b"video-bytes-for-fp")
    (vdir / "nonoka_document.json").write_text(json.dumps({"subtitles": [], "tracks": []}), encoding="utf-8")
    v, _created = repo.upsert_discovered_video(
        platform="youtube",
        video_id="open_test",
        vtuber_id=None,
        title_orig="Open Test",
        source_url="https://youtu.be/open_test",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(v.id, work_dir=str(vdir), nonoka_video_id=media_id)

    call_order: list[str] = []
    monkeypatch.setattr(routes_mod, "is_nonoka_desktop_running", lambda _exe="": True)
    monkeypatch.setattr(routes_mod, "terminate_nonoka_desktop", lambda _exe="", timeout_sec=5.0: (call_order.append("terminate"), True)[1])
    monkeypatch.setattr(routes_mod, "register_in_nonoka_library", lambda **_kw: (call_order.append("register"), {"id": media_id})[1])
    monkeypatch.setattr(routes_mod, "launch_nonoka_desktop", lambda _p: call_order.append("launch"))

    client = TestClient(app)
    resp = client.post(f"/api/videos/{v.id}/open-in-nonoka", json={"restart_if_running": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["restarted"] is True and body["was_running"] is True and body["launched"] is True
    assert call_order == ["terminate", "register", "launch"]


def test_v11_recolor_modes_and_startup_poll(tmp_path: Path, monkeypatch):
    from app.db.models import VtuberCreate
    from app.pipeline.nonoka_sync import compute_document_hash, compute_pieces_hash, load_render_sync_state, save_render_sync_state
    from app.worker.runner import EventHub, SerialWorker
    from app.worker.scheduler import PollScheduler

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    events = EventHub()
    ndata = tmp_path / "nonoka_data"
    media_id = "loc_deadbeef0001"
    (ndata / "documents" / media_id).mkdir(parents=True)
    repo.set_setting("nonoka", {"data_dir": str(ndata)})
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="TestHost",
            channel_id="UC_V11_HOST",
            channel_url="https://youtube.com/channel/UC_V11_HOST",
            primary_color="#3388FF",
        )
    )
    wdir = cfg.videos_dir / "youtube_recolor_v11"
    wdir.mkdir(parents=True)
    (wdir / "source.mp4").write_bytes(b"mp4")
    raw_doc = {
        "schema": 1,
        "rev": 1,
        "subtitles": [{"t0": 1.0, "t1": 3.0, "ja": "hi", "zh": "旧字幕"}, {"t0": 12.0, "t1": 15.0, "ja": "yo", "zh": "保留句"}],
        "tracks": [],
        "track_meta": {"name": "TestHost", "zh": {"hidden": False, "style": "Main_CN"}, "ja": {"hidden": False, "style": "Main_JP"}},
        "styles": "",
        "effects": [],
    }
    (ndata / "documents" / media_id / "document.json").write_text(json.dumps(raw_doc, ensure_ascii=False), encoding="utf-8")
    (ndata / "library.json").write_text(
        json.dumps([{"id": media_id, "duration": 30.0, "videoEdit": {"pieces": [{"t0": 10.0, "t1": 20.0}]}}]),
        encoding="utf-8",
    )
    v, _created = repo.upsert_discovered_video(
        platform="youtube",
        video_id="recolor_v11",
        vtuber_id=vtb.id,
        title_orig="Recolor V11",
        source_url="https://youtu.be/recolor_v11",
        duration_sec=30.0,
        status=VideoStatus.COLORING_ASS,
    )
    repo.update_video(v.id, work_dir=str(wdir), nonoka_video_id=media_id)

    # Simulate previous render before user edited Nonoka doc
    save_render_sync_state(
        wdir,
        {
            "doc_rev": 0,
            "doc_hash": "oldhash000000000",
            "auto_written_doc_hash": "oldhash000000000",
            "video_edit_pieces": [],
            "video_edit_hash": compute_pieces_hash([]),
            "effective_duration_sec": 30.0,
        },
    )

    class _FakeDet:
        def detect(self):
            from app.adapters.base import EngineDetectionResult
            from app.db.models import NonokaStatus

            return EngineDetectionResult(status=NonokaStatus.NOT_INSTALLED, message="disk-only", data_dir=str(ndata))

    class _FakeAdapter:
        def detect(self):
            return _FakeDet().detect()

        def stop_session(self):
            pass

    class _FakeRenderer:
        def __init__(self):
            self.last_pieces = None

        def render(self, _in, _ass, out_mp4, *, duration_sec=0.0, on_progress=None, cancel_event=None, pieces=None, has_audio=True):
            self.last_pieces = pieces
            out_mp4.write_bytes(b"rendered-cut")
            from app.pipeline.renderer import RenderResult

            return RenderResult(output_path=out_mp4, encoder_used="libx264", size_bytes=12)

    fake_renderer = _FakeRenderer()
    worker = SerialWorker(cfg, repo, events)
    worker._get_adapter = lambda: _FakeAdapter()  # type: ignore[method-assign]
    worker._get_renderer = lambda: fake_renderer  # type: ignore[method-assign]

    # Run Stage 3 (auto detects user edit in Nonoka -> preserves it!) + Stage 4 (cuts video!)
    client = TestClient(app)
    r_rec = client.post(f"/api/videos/{v.id}/recolor?mode=sync_nonoka")
    assert r_rec.status_code == 200
    assert worker._run_colorize(repo.get_video(v.id)) is True
    # Nonoka document MUST stay in original source coordinates (t0=12.0, NOT remapped to 2.0!)
    disk_after = json.loads((ndata / "documents" / media_id / "document.json").read_text(encoding="utf-8"))
    assert disk_after["subtitles"][1]["t0"] == 12.0
    # Exported ASS MUST be remapped to cut coordinates (0:00:02.00)
    ass_text = (wdir / "final.ass").read_text(encoding="utf-8-sig")
    assert "保留句" in ass_text and "被删掉" not in ass_text
    assert "0:00:02.00" in ass_text

    assert worker._run_render(repo.get_video(v.id)) is True
    assert fake_renderer.last_pieces == [(10.0, 20.0)]
    st_after = load_render_sync_state(wdir)
    assert st_after is not None and st_after["doc_hash"] == compute_document_hash(raw_doc)
    assert st_after["effective_duration_sec"] == 10.0

    # Startup auto-poll fires once when at least one VTuber is enabled
    import threading
    import time
    scheduler = PollScheduler(cfg, repo, events)
    polled_sources: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "trigger_poll_now",
        lambda skip_if_busy=False, source="manual": (polled_sources.append(source), {})[1],
    )
    stop_ev = threading.Event()
    scheduler.trigger_startup_poll_async(delay_sec=0.02, stop_event=stop_ev)
    deadline = time.monotonic() + 2.0
    while not polled_sources and time.monotonic() < deadline:
        time.sleep(0.02)
    assert polled_sources == ["startup"]

    # Re-entry guard: when lock held, skip_if_busy=True returns {}
    assert scheduler._poll_lock.acquire(blocking=False)
    try:
        # Call original implementation via unbound lookup
        res_busy = PollScheduler.trigger_poll_now(scheduler, skip_if_busy=True, source="startup")
        assert res_busy == {}
    finally:
        scheduler._poll_lock.release()



















