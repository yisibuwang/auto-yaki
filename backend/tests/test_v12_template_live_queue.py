"""Regression tests for V1.2:
1. Video-level publish template & VTuber override persistence, cover refresh, and upload resolution.
2. Live/upcoming stream graceful deferral (WAITING_COOLDOWN) and automatic recovery after stream ends.
3. Expanded default video list limit and V1.2 version reporting.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import AppConfig
from app.db.models import PublishMode, PublishTemplateCreate, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import monitor as monitor_mod
from app.pipeline.downloader import DownloadResult, YouTubeDownloader
from app.pipeline.monitor import DiscoveredVideo, YouTubeMonitor
from app.system.updater import APP_VERSION
from app.worker import runner as runner_mod


def _make_app(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    return cfg, app, client


def test_video_publish_template_and_vtuber_switch_persists_and_applies_to_upload(tmp_path: Path) -> None:
    cfg, app, client = _make_app(tmp_path)
    repo = app.state.repo

    tpl_a = repo.create_publish_template(
        PublishTemplateCreate(
            name="模板A",
            title_prefix="【A熟肉】",
            title_template="{prefix}{vtuber_name}｜{title_zh}",
            desc_template="{summary}\n原作者：{author}\n原链接：{source_url}",
            bili_tid=21,
            bili_tags=["VTuberA", "日常"],
            publish_mode=PublishMode.PRIVATE,
            delay_hours=8,
        )
    )
    tpl_b = repo.create_publish_template(
        PublishTemplateCreate(
            name="模板B",
            title_prefix="【B歌回】",
            title_template="{prefix}{vtuber_name}｜{title_zh}",
            desc_template="B模板专属简介\n{summary}\n原作者：{author}\n原链接：{source_url}",
            bili_tid=31,
            bili_tags=["VTuberB", "翻唱"],
            publish_mode=PublishMode.PUBLIC,
            delay_hours=12,
        )
    )

    vtb_a = repo.create_vtuber(
        VtuberCreate(
            name="星街A",
            channel_id="UCaaaaaaaaaaaaaaaaaaaaaa",
            channel_url="https://www.youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa",
            primary_color="#38BDF8",
            badge_text="A角标",
            bili_tid=21,
            bili_tags=["VTuberA", "日常"],
            publish_template_id=tpl_a.id,
        )
    )
    vtb_b = repo.create_vtuber(
        VtuberCreate(
            name="樱巫女B",
            channel_id="UCbbbbbbbbbbbbbbbbbbbbbb",
            channel_url="https://www.youtube.com/channel/UCbbbbbbbbbbbbbbbbbbbbbb",
            primary_color="#FF4D8D",
            badge_text="",
            bili_tid=31,
            bili_tags=["VTuberB", "翻唱"],
            publish_template_id=tpl_b.id,
        )
    )

    work_dir = cfg.videos_dir / "youtube_tplswitch01"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "output.mp4").write_bytes(b"mp4")
    Image.new("RGB", (1280, 720), (20, 60, 140)).save(work_dir / "source.jpg", format="JPEG", quality=95)

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="tplswitch01",
        source_url="https://www.youtube.com/watch?v=tplswitch01",
        vtuber_id=vtb_a.id,
        title_orig="Midnight Song",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(
        rec.id,
        work_dir=str(work_dir),
        title_zh="【A熟肉】星街A｜深夜歌唱",
        title_zh_raw="深夜歌唱",
        desc_zh="摘要内容\n原作者：星街A\n原链接：https://www.youtube.com/watch?v=tplswitch01",
        summary_zh_raw="摘要内容",
    )

    # 1) Switch ONLY publish_template_id on the video (while still linked to VTB A) -> upload must prefer Template B!
    r_tpl_only = client.patch(
        f"/api/videos/{rec.id}",
        json={"publish_template_id": tpl_b.id},
    )
    assert r_tpl_only.status_code == 200
    assert r_tpl_only.json()["publish_template_id"] == tpl_b.id

    dry1 = client.post(f"/api/videos/{rec.id}/upload", json={"dry_run": True})
    assert dry1.status_code == 200
    cmd1 = dry1.json()["command"]
    assert cmd1[cmd1.index("--tid") + 1] == "31"
    assert cmd1[cmd1.index("--tag") + 1] == "VTuberB,翻唱"
    assert "--extra-fields" not in cmd1  # Template B is PUBLIC, not VTB A's PRIVATE
    assert "--dtime" not in cmd1

    # 2) Switch full review fields (VTuber B + Template B + custom title/desc/tid/tags/scheduled mode)
    r_full = client.patch(
        f"/api/videos/{rec.id}",
        json={
            "vtuber_id": vtb_b.id,
            "publish_template_id": tpl_b.id,
            "title_zh": "【B歌回】樱巫女B｜深夜歌唱",
            "desc_zh": "B模板专属简介\n摘要内容\n原作者：樱巫女B\n原链接：https://www.youtube.com/watch?v=tplswitch01",
            "bili_tid": 130,
            "bili_tags": ["樱巫女B", "歌回"],
            "publish_mode": "scheduled",
            "delay_hours": 14,
            "keep_forever": True,
        },
    )
    assert r_full.status_code == 200

    # Cover badge was re-rendered cleanly for VTB B (blank badge_text -> clean blue pixel at top-left)
    assert (work_dir / "cover_marked.jpg").is_file()
    with Image.open(work_dir / "cover_marked.jpg") as im:
        r, g, b = im.getpixel((90, 60))
        assert b > 100 and r < 60

    # Reloading review bundle preserves EVERY switched field (nothing reverts to VTB A!)
    bundle = client.get(f"/api/videos/{rec.id}/review").json()
    assert bundle["vtuber"]["id"] == vtb_b.id
    assert bundle["video"]["publish_template_id"] == tpl_b.id
    assert bundle["video"]["bili_tid"] == 130
    assert bundle["video"]["bili_tags"] == ["樱巫女B", "歌回"]
    assert bundle["video"]["publish_mode"] == "scheduled"
    assert bundle["video"]["delay_hours"] == 14

    # Dry-run upload uses the persisted switched fields cleanly
    dry2 = client.post(f"/api/videos/{rec.id}/upload", json={"dry_run": True})
    assert dry2.status_code == 200
    cmd2 = dry2.json()["command"]
    assert cmd2[cmd2.index("--title") + 1] == "【B歌回】樱巫女B｜深夜歌唱"
    assert "原作者：樱巫女B" in cmd2[cmd2.index("--desc") + 1]
    assert cmd2[cmd2.index("--tid") + 1] == "130"
    assert cmd2[cmd2.index("--tag") + 1] == "樱巫女B,歌回"
    assert "--dtime" in cmd2
    assert "--extra-fields" not in cmd2

    # Deleting Template B safely clears videos.publish_template_id without breaking the video
    assert client.delete(f"/api/publish-templates/{tpl_b.id}").status_code == 200
    after_del = repo.get_video(rec.id)
    assert after_del is not None and after_del.publish_template_id is None


def test_post_processing_saves_raw_metadata_and_prefers_video_template(tmp_path: Path, monkeypatch: Any) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    worker = app.state.worker

    tpl_a = repo.create_publish_template(
        PublishTemplateCreate(name="旧模板A", title_prefix="【旧A】", bili_tid=21)
    )
    tpl_b = repo.create_publish_template(
        PublishTemplateCreate(name="新模板B", title_prefix="【新B】", bili_tid=31)
    )
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="星街彗星",
            channel_id="UC5CwaMl1eIgY8h02uZw7u8A",
            channel_url="https://www.youtube.com/channel/UC5CwaMl1eIgY8h02uZw7u8A",
            publish_template_id=tpl_a.id,
        )
    )
    work_dir = cfg.videos_dir / "yt_raw_meta"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.info.json").write_text(
        json.dumps({"title": "JP Title", "description": "JP Desc", "uploader": "星街彗星"}),
        encoding="utf-8",
    )
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="yt_raw_meta",
        vtuber_id=vtb.id,
        source_url="https://www.youtube.com/watch?v=yt_raw_meta",
        title_orig="JP Title",
        status=VideoStatus.POST_PROCESSING,
    )
    repo.update_video(rec.id, work_dir=str(work_dir), publish_template_id=tpl_b.id)
    monkeypatch.setattr(runner_mod, "send_configured_notification", lambda *args, **kwargs: None)

    v = repo.get_video(rec.id)
    assert v is not None
    assert worker._run_post_processing(v) is True

    updated = repo.get_video(rec.id)
    assert updated is not None
    assert updated.status == VideoStatus.PENDING_REVIEW
    assert updated.title_zh.startswith("【新B】")
    assert updated.title_zh_raw == "JP Title"


def test_upcoming_live_probe_stderr_not_enqueued_and_failed_live_auto_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo

    vtb = repo.create_vtuber(
        VtuberCreate(
            name="直播VTB",
            channel_id="UClive1234567890123456",
            channel_url="https://www.youtube.com/channel/UClive1234567890123456",
        )
    )
    monitor = YouTubeMonitor(repo, yt_dlp_bin="yt-dlp", cooldown_minutes=20, live_recheck_minutes=10)

    # 1) yt-dlp exits 1 on upcoming live event -> poll_vtuber must NOT enqueue it as QUEUED_DOWNLOAD
    monkeypatch.setattr(
        monitor,
        "fetch_rss_candidates",
        lambda cid: [
            DiscoveredVideo(
                video_id="UPCOMING001",
                title="预约直播",
                source_url="https://www.youtube.com/watch?v=UPCOMING001",
                published_at="2026-12-24T12:00:00Z",
            )
        ],
    )

    def _fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="ERROR: [youtube] UPCOMING001: This live event will begin in 2 hours.",
        )

    monkeypatch.setattr(monitor_mod.subprocess, "run", _fake_subprocess_run)
    inserted = monitor.poll_vtuber(vtb, probe_metadata=True)
    assert inserted == []
    assert repo.get_video_by_external_id("youtube", "UPCOMING001") is None

    # 2) Existing FAILED video caused by upcoming/live error automatically recovers via recover_live_videos()
    failed_rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="FAILEDLIVE1",
        source_url="https://www.youtube.com/watch?v=FAILEDLIVE1",
        vtuber_id=vtb.id,
        title_orig="Old Live",
        status=VideoStatus.FAILED,
        error_msg="yt-dlp failed (exit 1):\nERROR: [youtube] FAILEDLIVE1: This live event will begin in 3 hours.",
    )

    # First poll: stream is now live -> moved from FAILED to WAITING_COOLDOWN (no longer FAILED!)
    monkeypatch.setattr(
        monitor,
        "probe_video_metadata",
        lambda url: {"live_status": "is_live", "availability": "public", "duration": 0, "title": "直播中"},
    )
    recovered_while_live = monitor.recover_live_videos()
    assert recovered_while_live == []
    mid_state = repo.get_video(failed_rec.id)
    assert mid_state is not None
    assert mid_state.status == VideoStatus.WAITING_COOLDOWN
    assert mid_state.live_status == "is_live"
    assert mid_state.cooldown_until != ""

    # Second poll: stream has ended (`was_live`, finished >20 min ago) -> automatically promoted to QUEUED_DOWNLOAD!
    monkeypatch.setattr(
        monitor,
        "probe_video_metadata",
        lambda url: {
            "live_status": "was_live",
            "availability": "public",
            "duration": 1200,
            "title": "直播回放已完成",
            "release_timestamp": 1700000000,
        },
    )
    recovered_after_end = monitor.recover_live_videos()
    assert recovered_after_end == ["FAILEDLIVE1"]
    final_state = repo.get_video(failed_rec.id)
    assert final_state is not None
    assert final_state.status == VideoStatus.QUEUED_DOWNLOAD
    assert final_state.live_status == "was_live"
    assert final_state.duration_sec == 1200
    assert final_state.title_orig == "直播回放已完成"
    assert final_state.error_msg == ""


def test_worker_download_defers_live_error_and_rechecks_until_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    worker = app.state.worker

    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="LIVEFLOW001",
        source_url="https://www.youtube.com/watch?v=LIVEFLOW001",
        vtuber_id=None,
        title_orig="Live Event",
        status=VideoStatus.QUEUED_DOWNLOAD,
    )

    # 1) Download fails because stream hasn't started -> deferred to WAITING_COOLDOWN, NOT FAILED
    def _fail_upcoming(self: YouTubeDownloader, url: str, work_dir: Path, **kwargs: Any) -> DownloadResult:
        raise RuntimeError("yt-dlp failed (exit 1):\nERROR: [youtube] LIVEFLOW001: This live event will begin in 45 minutes.")

    monkeypatch.setattr(YouTubeDownloader, "download", _fail_upcoming)
    assert worker.run_once() is True

    after_defer = repo.get_video(rec.id)
    assert after_defer is not None
    assert after_defer.status == VideoStatus.WAITING_COOLDOWN
    assert after_defer.live_status == "is_upcoming"
    assert after_defer.retry_count == 0
    assert after_defer.cooldown_until != ""

    # 2) Cooldown expires, worker re-probes and sees `is_live` -> re-deferred without invoking download()
    repo.update_video(rec.id, cooldown_until="2020-01-01T00:00:00Z")
    assert repo.promote_ready_cooldowns("2026-12-24T18:00:00Z") == 1

    download_called = False

    def _boom_download(self: YouTubeDownloader, url: str, work_dir: Path, **kwargs: Any) -> DownloadResult:
        nonlocal download_called
        download_called = True
        work_dir.mkdir(parents=True, exist_ok=True)
        out = work_dir / "source.mp4"
        out.write_bytes(b"mp4-vod")
        return DownloadResult(video_path=out)

    monkeypatch.setattr(YouTubeDownloader, "download", _boom_download)
    monkeypatch.setattr(
        runner_mod,
        "probe_single_video_url",
        lambda url, **kw: ({"live_status": "is_live", "title": "正在直播"}, ""),
    )
    assert worker.run_once() is True
    assert download_called is False
    still_waiting = repo.get_video(rec.id)
    assert still_waiting is not None
    assert still_waiting.status == VideoStatus.WAITING_COOLDOWN
    assert still_waiting.live_status == "is_live"

    # 3) Stream finishes (`was_live`, past cooldown) -> worker proceeds to download and advances to QUEUED_AI!
    repo.update_video(rec.id, cooldown_until="2020-01-01T00:00:00Z")
    assert repo.promote_ready_cooldowns("2026-12-24T18:00:00Z") == 1
    monkeypatch.setattr(
        runner_mod,
        "probe_single_video_url",
        lambda url, **kw: (
            {
                "live_status": "was_live",
                "title": "回放已就绪",
                "duration": 900,
                "release_timestamp": 1700000000,
            },
            "",
        ),
    )
    assert worker.run_once() is True
    assert download_called is True
    ready_ai = repo.get_video(rec.id)
    assert ready_ai is not None
    assert ready_ai.status == VideoStatus.QUEUED_AI
    assert ready_ai.live_status == "was_live"
    assert ready_ai.duration_sec == 900


def test_v12_version_and_expanded_video_list_limit(tmp_path: Path) -> None:
    _, app, client = _make_app(tmp_path)
    repo = app.state.repo

    assert APP_VERSION == "V1.3"
    st = client.get("/api/system/status").json()
    assert st["app_version"] == "V1.3"

    for i in range(120):
        repo.upsert_discovered_video(
            platform="youtube",
            video_id=f"vid_{i:04d}",
            source_url=f"https://www.youtube.com/watch?v=vid_{i:04d}",
            vtuber_id=None,
            title_orig=f"Video {i}",
            status=VideoStatus.PENDING_REVIEW,
        )
    listed = client.get("/api/videos").json()
    assert len(listed) == 120
