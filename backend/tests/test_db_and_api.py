"""Tests for SQLite repository, deduplication, cleanup policies, and FastAPI endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.models import CleanupMode, VideoStatus
from app.main import create_app


def test_vtuber_crud_and_settings_cleanup_policy(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # System status should report nonoka state without crashing
    st = client.get("/api/system/status")
    assert st.status_code == 200
    body = st.json()
    assert "nonoka" in body
    assert body["worker"]["concurrency"] == 1
    assert body["cleanup_policy"]["mode"] == CleanupMode.KEEP_FOREVER.value

    # Create VTuber
    created = client.post(
        "/api/vtubers",
        json={
            "name": "测试VTB",
            "channel_id": "UC1234567890",
            "channel_url": "https://www.youtube.com/channel/UC1234567890",
            "primary_color": "#66CCFF",
            "allow_repost_confirmed": True,
        },
    )
    assert created.status_code == 201
    vtb = created.json()
    assert vtb["primary_color"] == "#66CCFF"

    # Duplicate channel returns 409
    dup = client.post(
        "/api/vtubers",
        json={
            "name": "测试VTB2",
            "channel_id": "UC1234567890",
            "channel_url": "https://www.youtube.com/channel/UC1234567890",
        },
    )
    assert dup.status_code == 409

    # Update cleanup policy to custom size limit (150 GB)
    upd = client.put(
        "/api/settings",
        json={
            "values": {
                "cleanup_policy": {
                    "mode": "max_size_gb",
                    "max_size_gb": 150.0,
                    "target_watermark_ratio": 0.85,
                    "max_age_days": 14,
                }
            }
        },
    )
    assert upd.status_code == 200
    assert upd.json()["cleanup_policy"]["mode"] == "max_size_gb"
    assert upd.json()["cleanup_policy"]["max_size_gb"] == 150.0


def test_video_dedup_cooldown_and_dry_run_upload(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    v1, created1 = repo.upsert_discovered_video(
        platform="youtube",
        video_id="dQw4w9WgXcQ",
        source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        vtuber_id=None,
        title_orig="Sample Clip",
        status=VideoStatus.WAITING_COOLDOWN,
        cooldown_until="2020-01-01T00:00:00Z",
    )
    assert created1 is True

    # Deduplication
    v2, created2 = repo.upsert_discovered_video(
        platform="youtube",
        video_id="dQw4w9WgXcQ",
        source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        vtuber_id=None,
    )
    assert created2 is False
    assert v2.id == v1.id

    # Cooldown promotion
    promoted = repo.promote_ready_cooldowns("2026-12-16T00:00:00Z")
    assert promoted == 1
    assert repo.get_video(v1.id).status == VideoStatus.QUEUED_DOWNLOAD

    # Pin keep_forever via API
    patched = client.patch(f"/api/videos/{v1.id}", json={"keep_forever": True, "title_zh": "【AI熟肉】测试切片"})
    assert patched.status_code == 200
    assert patched.json()["keep_forever"] is True

    # Dry-run upload verifies mandatory repost compliance flags
    up = client.post(
        f"/api/videos/{v1.id}/upload",
        json={"publish_mode": "scheduled", "delay_hours": 8, "dry_run": True},
    )
    assert up.status_code == 200
    cmd = up.json()["command"]
    assert "--copyright" in cmd and cmd[cmd.index("--copyright") + 1] == "2"
    assert "--source" in cmd and "dQw4w9WgXcQ" in cmd[cmd.index("--source") + 1]
    assert "--dtime" in cmd


def test_fastapi_serves_compiled_md3_spa(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "Auto-Yaki" in root.text
    assert "<div id=\"root\"></div>" in root.text

    # Unknown API routes must still return 404 JSON rather than index.html
    missing_api = client.get("/api/does-not-exist")
    assert missing_api.status_code == 404

