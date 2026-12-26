"""Tests for full optimization batch:
1. Queue task priority boost (`POST /api/videos/{id}/priority`) & `next_queued_video` ordering
2. Task detail endpoint `GET /api/videos/{id}` safe `log_tail` extraction
3. VTuber filter rules (`skip_shorts`, `min_auto_duration_sec`, include/exclude title keywords)
4. Batch URL & playlist enqueue (`POST /api/videos/enqueue-batch`)
5. Tool version detection + check-updates endpoint
6. Proxy connectivity test endpoint (`POST /api/system/test-proxy`)
7. YouTube Netscape Cookies expiration detection (`expired`, `expiring_soon`, `expires_at`)
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import routes as routes_mod
from app.config import AppConfig
from app.db.models import VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import tool_installer as ti_mod
from app.pipeline.monitor import DiscoveredVideo, decide_initial_status


def test_queue_priority_and_detail_log_tail(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    v1, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="prio0000001",
        source_url="https://www.youtube.com/watch?v=prio0000001",
        vtuber_id=None,
        title_orig="First Queued",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )
    v2, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="prio0000002",
        source_url="https://www.youtube.com/watch?v=prio0000002",
        vtuber_id=None,
        title_orig="Second Queued",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )

    # Default FIFO selects v1 first
    nxt0 = repo.next_queued_video((VideoStatus.QUEUED_DOWNLOAD,))
    assert nxt0 is not None and nxt0.id == v1.id

    # Pin v2 via API -> v2 jumps ahead of v1
    r_pin = client.post(f"/api/videos/{v2.id}/priority", json={"pinned": True})
    assert r_pin.status_code == 200
    assert r_pin.json()["priority"] > 0
    nxt1 = repo.next_queued_video((VideoStatus.QUEUED_DOWNLOAD,))
    assert nxt1 is not None and nxt1.id == v2.id

    # Unpin v2 -> returns to FIFO order
    r_unpin = client.post(f"/api/videos/{v2.id}/priority", json={"pinned": False})
    assert r_unpin.status_code == 200
    assert r_unpin.json()["priority"] == 0
    nxt2 = repo.next_queued_video((VideoStatus.QUEUED_DOWNLOAD,))
    assert nxt2 is not None and nxt2.id == v1.id

    # Task runs log_tail: safe file inside data_dir is read, outside path is ignored
    safe_log = cfg.logs_dir / "stage_download.log"
    safe_log.write_text("line1\nline2\nfinished ok\n", encoding="utf-8")
    outside_log = tmp_path / "secret_outside.log"
    outside_log.write_text("SECRET_SHOULD_NOT_LEAK", encoding="utf-8")

    run_safe = repo.create_task_run(v1.id, "download", log_path=str(safe_log))
    repo.finish_task_run(run_safe.id, status="completed", progress_pct=100.0)
    run_outside = repo.create_task_run(v1.id, "ai", log_path=str(outside_log))
    repo.finish_task_run(run_outside.id, status="failed", error_detail="boom")

    detail = client.get(f"/api/videos/{v1.id}").json()
    runs_by_id = {r["id"]: r for r in detail["runs"]}
    assert "finished ok" in runs_by_id[run_safe.id]["log_tail"]
    assert runs_by_id[run_outside.id]["log_tail"] == ""


def test_vtuber_filter_rules_crud_and_monitor_enforcement(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    resp = client.post(
        "/api/vtubers",
        json={
            "name": "过滤测试VTB",
            "channel_id": "UC_FILTER_000000000001",
            "channel_url": "https://www.youtube.com/channel/UC_FILTER_000000000001",
            "skip_shorts": True,
            "min_auto_duration_sec": 120,
            "title_include_keywords": "歌枠, 雑談",
            "title_exclude_keywords": "メン限, 告知",
        },
    )
    assert resp.status_code == 201
    vtb_id = resp.json()["id"]
    vtb = repo.get_vtuber(vtb_id)
    assert vtb is not None
    assert vtb.skip_shorts is True
    assert vtb.min_auto_duration_sec == 120

    # 1) Shorts URL skipped
    st, _, reason = decide_initial_status(
        DiscoveredVideo(
            video_id="short000001",
            title="歌枠 #shorts",
            source_url="https://www.youtube.com/shorts/short000001",
            duration_sec=45,
        ),
        vtb,
    )
    assert st == VideoStatus.SKIPPED and "Shorts" in reason

    # 2) Below min duration skipped
    st2, _, reason2 = decide_initial_status(
        DiscoveredVideo(
            video_id="short000002",
            title="【雑談】简短通知",
            source_url="https://www.youtube.com/watch?v=short000002",
            duration_sec=90,
        ),
        vtb,
    )
    assert st2 == VideoStatus.SKIPPED and "120s" in reason2

    # 3) Excluded keyword skipped even when include keyword matches
    st3, _, reason3 = decide_initial_status(
        DiscoveredVideo(
            video_id="excl0000003",
            title="【メン限】深夜歌枠",
            source_url="https://www.youtube.com/watch?v=excl0000003",
            duration_sec=1800,
        ),
        vtb,
    )
    assert st3 == VideoStatus.SKIPPED and "メン限" in reason3

    # 4) Missing include keyword skipped
    st4, _, reason4 = decide_initial_status(
        DiscoveredVideo(
            video_id="game0000004",
            title="【APEX】耐久配信",
            source_url="https://www.youtube.com/watch?v=game0000004",
            duration_sec=1800,
        ),
        vtb,
    )
    assert st4 == VideoStatus.SKIPPED and "关键词" in reason4

    # 5) Matching video passes cleanly
    st5, _, reason5 = decide_initial_status(
        DiscoveredVideo(
            video_id="good0000005",
            title="【歌枠】クリスマス弾き語り",
            source_url="https://www.youtube.com/watch?v=good0000005",
            duration_sec=1800,
        ),
        vtb,
    )
    assert st5 == VideoStatus.QUEUED_DOWNLOAD and reason5 == ""


def test_batch_enqueue_with_playlist_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    monkeypatch.setattr(routes_mod, "resolve_tool_executable", lambda tool, *a, **kw: f"stub-{tool}")
    monkeypatch.setattr(
        routes_mod,
        "expand_playlist_video_urls",
        lambda url, **kw: (
            [
                "https://www.youtube.com/watch?v=plVid000001",
                "https://www.youtube.com/watch?v=plVid000002",
            ],
            "",
        ),
    )

    def _fake_probe(url: str, **kw: Any) -> tuple[dict[str, Any], str]:
        vid = url.split("v=")[-1][:11]
        return (
            {
                "id": vid,
                "title": f"Title {vid}",
                "duration": 300,
                "live_status": "not_live",
                "availability": "public",
            },
            "",
        )

    monkeypatch.setattr(routes_mod, "probe_single_video_url", _fake_probe)

    resp = client.post(
        "/api/videos/enqueue-batch",
        json={
            "urls": [
                "https://www.youtube.com/playlist?list=PL_DEMO_12345",
                "https://youtu.be/single00003",
                "not-a-valid-url",
            ]
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["expanded_from_playlists"] == 2
    assert len(body["added"]) == 3
    assert len(body["failed"]) == 1
    added_ids = {v["video_id"] for v in body["added"]}
    assert added_ids == {"plVid000001", "plVid000002", "single00003"}


def test_tool_version_proxy_test_and_cookie_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Tool version detection & check-updates API
    fake_ytdlp = cfg.tools_dir / "yt-dlp" / "yt-dlp.exe"
    fake_ytdlp.parent.mkdir(parents=True, exist_ok=True)
    fake_ytdlp.write_bytes(b"stub")
    ti_mod.invalidate_tool_version_cache()

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="2026.11.01\n", stderr="")

    monkeypatch.setattr(ti_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        routes_mod,
        "check_tool_latest_version",
        lambda tid, **kw: "2026.12.25" if tid == "yt-dlp" else "",
    )

    assert ti_mod.detect_tool_version("yt-dlp", str(fake_ytdlp)) == "2026.11.01"
    r_chk = client.post("/api/tools/check-updates")
    assert r_chk.status_code == 200
    yt_item = next(item for item in r_chk.json()["catalog"] if item["id"] == "yt-dlp")
    assert yt_item["version"] == "2026.11.01"
    assert yt_item["latest_version"] == "2026.12.25"
    assert yt_item["has_update"] is True

    # 2) Proxy connectivity test endpoint
    class _FakeProbeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeProbeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            req = httpx.Request("GET", url)
            if "youtube.com" in url:
                return httpx.Response(204, request=req)
            return httpx.Response(200, json={"code": 0}, request=req)

    monkeypatch.setattr(routes_mod.httpx, "Client", _FakeProbeClient)
    r_proxy = client.post(
        "/api/system/test-proxy",
        json={"proxy_mode": "custom", "proxy": "http://127.0.0.1:7890"},
    )
    assert r_proxy.status_code == 200
    pbody = r_proxy.json()
    assert pbody["effective_proxy"] == "http://127.0.0.1:7890"
    assert pbody["youtube"]["ok"] is True
    assert pbody["youtube"]["status_code"] == 204
    assert pbody["bilibili"]["ok"] is True

    # 3) YouTube Netscape Cookies expiry detection (expired vs expiring_soon vs valid)
    now = int(time.time())
    expired_txt = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{now - 3600}\tSID\told_val\n"
    r_exp = client.put("/api/settings/cookies/youtube", json={"content": expired_txt})
    assert r_exp.status_code == 200
    assert r_exp.json()["expired"] is True
    assert "过期" in r_exp.json()["warning"]

    soon_txt = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{now + 3 * 86400}\t__Secure-3PSID\tsoon_val\n"
    r_soon = client.put("/api/settings/cookies/youtube", json={"content": soon_txt})
    assert r_soon.status_code == 200
    assert r_soon.json()["expired"] is False
    assert r_soon.json()["expiring_soon"] is True
    assert r_soon.json()["expires_at"] != ""

    valid_txt = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{now + 90 * 86400}\tSID\tgood_val\n"
    r_valid = client.put("/api/settings/cookies/youtube", json={"content": valid_txt})
    assert r_valid.status_code == 200
    assert r_valid.json()["expired"] is False
    assert r_valid.json()["expiring_soon"] is False
    assert r_valid.json()["warning"] == ""
