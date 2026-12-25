"""Tests for UX optimizations:
1. Video disk flags (`has_local_dir`, `has_video_file`) for review workbench filtering
2. Queue batch-delete API (`POST /api/videos/batch-delete`) with active-task guard & optional folder cleanup
3. Storage cleanup zero-usage omission, subtitle/archive deletion options, and empty-dir pruning
4. YouTube RSS 503 resilience (browser headers, retry, UU-playlist RSS fallback, yt-dlp fallback, friendly error)
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.models import CleanupMode, CleanupPolicy, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import monitor as monitor_mod
from app.pipeline.cleaner import DiskCleaner
from app.pipeline.monitor import YouTubeMonitor, format_poll_error


SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <yt:videoId>freshVid001</yt:videoId>
    <title>Fresh Stream</title>
    <published>2026-12-25T08:00:00+00:00</published>
  </entry>
</feed>
"""


def test_video_list_exposes_disk_flags_and_batch_delete(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    # 1) Video with mp4 on disk -> has_local_dir=True, has_video_file=True
    dir_ready = cfg.videos_dir / "youtube_ready001"
    dir_ready.mkdir(parents=True, exist_ok=True)
    (dir_ready / "output.mp4").write_bytes(b"mp4-bytes")
    v_ready, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="ready001",
        source_url="https://www.youtube.com/watch?v=ready001",
        vtuber_id=None,
        title_orig="Ready Video",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(v_ready.id, work_dir=str(dir_ready))

    # 2) Archived/cleaned video with only subtitle archive -> has_local_dir=True, has_video_file=False
    dir_cleaned = cfg.videos_dir / "youtube_clean001"
    dir_cleaned.mkdir(parents=True, exist_ok=True)
    (dir_cleaned / "final.ass").write_text("[Script Info]\n", encoding="utf-8")
    v_cleaned, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="clean001",
        source_url="https://www.youtube.com/watch?v=clean001",
        vtuber_id=None,
        title_orig="Cleaned Video",
        status=VideoStatus.CLEANED,
    )
    repo.update_video(v_cleaned.id, work_dir=str(dir_cleaned))

    # 3) Skipped video with no folder -> has_local_dir=False, has_video_file=False
    v_skip_empty, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="skip001",
        source_url="https://www.youtube.com/watch?v=skip001",
        vtuber_id=None,
        title_orig="Skipped Empty",
        status=VideoStatus.SKIPPED,
    )

    # 4) Active downloading video -> protected from batch delete
    v_active, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="active001",
        source_url="https://www.youtube.com/watch?v=active001",
        vtuber_id=None,
        title_orig="Active Video",
        status=VideoStatus.DOWNLOADING,
    )

    listed = {item["video_id"]: item for item in client.get("/api/videos").json()}
    assert listed["ready001"]["has_local_dir"] is True
    assert listed["ready001"]["has_video_file"] is True
    assert listed["clean001"]["has_local_dir"] is True
    assert listed["clean001"]["has_video_file"] is False
    assert listed["skip001"]["has_local_dir"] is False
    assert listed["skip001"]["has_video_file"] is False

    # Batch delete only active video -> 409
    r_conflict = client.post("/api/videos/batch-delete", json={"video_row_ids": [v_active.id]})
    assert r_conflict.status_code == 409

    # Batch delete mixed (cleaned + skip_empty + active) with delete_files=True
    r_batch = client.post(
        "/api/videos/batch-delete",
        json={"video_row_ids": [v_cleaned.id, v_skip_empty.id, v_active.id], "delete_files": True},
    )
    assert r_batch.status_code == 200
    body = r_batch.json()
    assert set(body["deleted_ids"]) == {v_cleaned.id, v_skip_empty.id}
    assert body["files_deleted_ids"] == [v_cleaned.id]
    assert body["skipped_active_ids"] == [v_active.id]
    assert not dir_cleaned.exists()
    assert repo.get_video(v_cleaned.id) is None
    assert repo.get_video(v_skip_empty.id) is None
    assert repo.get_video(v_active.id) is not None

    # Batch delete records only preserves disk files
    r_rec_only = client.post(
        "/api/videos/batch-delete",
        json={"video_row_ids": [v_ready.id], "delete_files": False},
    )
    assert r_rec_only.status_code == 200
    assert r_rec_only.json()["deleted_ids"] == [v_ready.id]
    assert r_rec_only.json()["files_deleted_ids"] == []
    assert dir_ready.is_dir() and (dir_ready / "output.mp4").is_file()


def test_storage_hides_zero_usage_and_supports_subtitle_deletion(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    # Zero-usage video (no folder / 0 B)
    v_zero, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="zero001",
        source_url="https://www.youtube.com/watch?v=zero001",
        vtuber_id=None,
        title_orig="Zero Usage",
        status=VideoStatus.SKIPPED,
    )

    # Archive-only video (0 B large media, non-zero subtitles/info)
    dir_arch = cfg.videos_dir / "youtube_arch001"
    dir_arch.mkdir(parents=True, exist_ok=True)
    (dir_arch / "final.ass").write_text("[Script Info]\nTitle: Test\n", encoding="utf-8")
    (dir_arch / "source.info.json").write_text('{"id":"arch001"}', encoding="utf-8")
    v_arch, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="arch001",
        source_url="https://www.youtube.com/watch?v=arch001",
        vtuber_id=None,
        title_orig="Archive Only",
        status=VideoStatus.CLEANED,
    )
    repo.update_video(v_arch.id, work_dir=str(dir_arch))

    # Full video (large media + subtitles)
    dir_full = cfg.videos_dir / "youtube_full001"
    dir_full.mkdir(parents=True, exist_ok=True)
    (dir_full / "source.mp4").write_bytes(b"m" * 4096)
    (dir_full / "final.ass").write_text("[Script Info]\n", encoding="utf-8")
    (dir_full / "final.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    v_full, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="full001",
        source_url="https://www.youtube.com/watch?v=full001",
        vtuber_id=None,
        title_orig="Full Video",
        status=VideoStatus.UPLOADED,
    )
    repo.update_video(v_full.id, work_dir=str(dir_full))

    # 1) GET /api/storage must omit zero-usage video
    st1 = client.get("/api/storage").json()
    ids1 = {item["video_row_id"] for item in st1["items"]}
    assert v_zero.id not in ids1
    assert ids1 == {v_arch.id, v_full.id}

    # 2) Delete subtitles ONLY on archive-only video -> empties dir & disappears from storage
    r_sub_arch = client.post(
        "/api/storage/cleanup",
        json={"video_row_ids": [v_arch.id], "delete_media": False, "delete_archives": True},
    )
    assert r_sub_arch.status_code == 200
    assert r_sub_arch.json()["freed_bytes"] > 0
    assert not dir_arch.exists()
    st2 = client.get("/api/storage").json()
    assert {item["video_row_id"] for item in st2["items"]} == {v_full.id}

    # 3) Delete subtitles ONLY on full video -> deletes .ass/.srt but preserves source.mp4 & UPLOADED status
    r_sub_full = client.post(
        "/api/storage/cleanup",
        json={"video_row_ids": [v_full.id], "delete_media": False, "delete_archives": True},
    )
    assert r_sub_full.status_code == 200
    assert not (dir_full / "final.ass").exists()
    assert not (dir_full / "final.srt").exists()
    assert (dir_full / "source.mp4").is_file()
    assert repo.get_video(v_full.id).status == VideoStatus.UPLOADED  # type: ignore[union-attr]

    # 4) Delete both media and archives via policy with delete_archives=True
    (dir_full / "final.ass").write_text("[Script Info]\n", encoding="utf-8")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE videos SET updated_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z", v_full.id))
    repo.set_setting(
        "cleanup_policy",
        CleanupPolicy(mode=CleanupMode.MAX_AGE_DAYS, max_age_days=1, delete_archives=True).model_dump(),
    )
    rep = DiskCleaner(repo, cfg.videos_dir).run_policy()
    assert v_full.id in rep.cleaned_video_ids
    assert not dir_full.exists()
    assert repo.get_video(v_full.id).status == VideoStatus.CLEANED  # type: ignore[union-attr]
    assert client.get("/api/storage").json()["items"] == []


def test_youtube_rss_503_retry_playlist_fallback_and_ytdlp_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    channel_id = "UCzNXpqpdvlibmNc1JpM1o4g"
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="Lunlun",
            channel_id=channel_id,
            channel_url=f"https://www.youtube.com/channel/{channel_id}",
        )
    )
    with repo.db.transaction() as conn:
        conn.execute("UPDATE vtubers SET created_at = ? WHERE id = ?", ("2026-12-20T00:00:00Z", vtb.id))
    vtb = repo.get_vtuber(vtb.id)
    assert vtb is not None

    # Scenario A: channel_id RSS returns 503 on first try, 200 on retry (and sends User-Agent header)
    seen_headers: list[dict[str, str]] = []
    calls_a = {"n": 0}

    class _ClientRetryOk:
        def __init__(self, **kwargs: Any) -> None:
            seen_headers.append(dict(kwargs.get("headers") or {}))

        def __enter__(self) -> "_ClientRetryOk":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            calls_a["n"] += 1
            req = httpx.Request("GET", url)
            if calls_a["n"] == 1:
                return httpx.Response(503, text="Service Unavailable", request=req)
            return httpx.Response(200, text=SAMPLE_ATOM_XML, request=req)

    monkeypatch.setattr(httpx, "Client", _ClientRetryOk)
    mon_a = YouTubeMonitor(repo, rss_retries=3, rss_backoff_base=0.0)
    res_a = mon_a.fetch_rss_candidates(channel_id)
    assert len(res_a) == 1 and res_a[0].video_id == "freshVid001"
    assert calls_a["n"] == 2
    assert "Mozilla" in seen_headers[0].get("User-Agent", "")

    # Scenario B: channel_id RSS always returns 503 -> falls back to playlist_id=UU... RSS
    requested_urls_b: list[str] = []

    class _ClientPlaylistFallback:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_ClientPlaylistFallback":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            requested_urls_b.append(url)
            req = httpx.Request("GET", url)
            if "playlist_id=UU" in url:
                return httpx.Response(200, text=SAMPLE_ATOM_XML, request=req)
            return httpx.Response(503, text="Service Unavailable", request=req)

    monkeypatch.setattr(httpx, "Client", _ClientPlaylistFallback)
    mon_b = YouTubeMonitor(repo, rss_retries=2, rss_backoff_base=0.0)
    res_b = mon_b.fetch_rss_candidates(channel_id)
    assert len(res_b) == 1 and res_b[0].video_id == "freshVid001"
    assert any("playlist_id=UUzNXpqpdvlibmNc1JpM1o4g" in u for u in requested_urls_b)

    # Scenario C: ALL RSS URLs return 503 -> falls back to yt-dlp --flat-playlist + baseline protection
    class _ClientAlways503:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_ClientAlways503":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            req = httpx.Request("GET", url)
            return httpx.Response(503, text="Service Unavailable", request=req)

    monkeypatch.setattr(httpx, "Client", _ClientAlways503)
    monitor_mod._BASELINE_SKIPPED_CACHE.clear()

    def _fake_flat_playlist(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--flat-playlist" in cmd
        lines = [
            json.dumps({"id": "oldVid00001", "title": "Old Archive"}),
            json.dumps({"id": "newVid00002", "title": "New Upload"}),
        ]
        return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines), stderr="")

    monkeypatch.setattr(monitor_mod.subprocess, "run", _fake_flat_playlist)
    mon_c = YouTubeMonitor(repo, rss_retries=2, rss_backoff_base=0.0, cooldown_minutes=0)
    probe_calls: list[str] = []

    def _fake_probe(url: str, timeout: float = 30.0) -> dict[str, Any]:
        probe_calls.append(url)
        if "oldVid00001" in url:
            return {"duration": 600, "live_status": "not_live", "availability": "public", "upload_date": "20261101"}
        return {"duration": 600, "live_status": "not_live", "availability": "public", "upload_date": "20261224"}

    monkeypatch.setattr(mon_c, "probe_video_metadata", _fake_probe)
    inserted = mon_c.poll_vtuber(vtb, probe_metadata=True)
    assert inserted == ["newVid00002"]
    assert repo.get_video_by_external_id("youtube", "oldVid00001") is None
    assert repo.get_video_by_external_id("youtube", "newVid00002") is not None
    assert repo.get_vtuber(vtb.id).last_poll_status == "ok"  # type: ignore[union-attr]

    # Second poll should NOT re-probe the cached pre-baseline video
    probe_calls.clear()
    inserted2 = mon_c.poll_vtuber(vtb, probe_metadata=True)
    assert inserted2 == []
    assert probe_calls == []

    # Scenario D: When yt-dlp fallback also fails -> friendly Chinese error preserving "503"
    def _fake_ytdlp_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: network unreachable")

    monkeypatch.setattr(monitor_mod.subprocess, "run", _fake_ytdlp_fail)
    summary_d = mon_c.poll_all(probe_metadata=False)
    assert summary_d[vtb.name] == []
    failed_vtb = repo.get_vtuber(vtb.id)
    assert failed_vtb is not None
    assert failed_vtb.last_poll_status == "error"
    assert "503" in failed_vtb.last_poll_error
    assert "YouTube" in failed_vtb.last_poll_error
    assert "developer.mozilla.org" not in failed_vtb.last_poll_error

    # Verify format_poll_error handles raw httpx 503 cleanly
    req = httpx.Request("GET", f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    err = httpx.HTTPStatusError(
        "Server error '503 Service Unavailable' for url 'https://www.youtube.com/feeds/videos.xml?...'",
        request=req,
        response=httpx.Response(503, request=req),
    )
    formatted = format_poll_error(err)
    assert "HTTP 503" in formatted
    assert "暂时不可用" in formatted
