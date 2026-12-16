"""Tests for YouTube monitor filtering, 4-gate downloader builder, and biliup uploader."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from app.db.models import PublishMode, VideoStatus, VtuberRecord
from app.pipeline.downloader import DownloadConfig, YouTubeDownloader
from app.pipeline.monitor import DiscoveredVideo, decide_initial_status, parse_youtube_rss
from app.pipeline.uploader import BiliupUploader, UploadRequest

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <yt:videoId>abc123XYZ00</yt:videoId>
    <title>Test Singing Stream</title>
    <published>2026-12-16T10:00:00+00:00</published>
  </entry>
</feed>
"""


def _dummy_vtb(long_policy: str = "skip") -> VtuberRecord:
    return VtuberRecord(
        id=1,
        name="TestVTB",
        channel_id="UC_TEST",
        channel_url="https://www.youtube.com/channel/UC_TEST",
        max_auto_duration_sec=2700,
        long_video_policy=long_policy,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def test_parse_youtube_rss() -> None:
    items = parse_youtube_rss(SAMPLE_RSS)
    assert len(items) == 1
    assert items[0].video_id == "abc123XYZ00"
    assert items[0].source_url == "https://www.youtube.com/watch?v=abc123XYZ00"


def test_monitor_skips_live_upcoming_and_members() -> None:
    vtb = _dummy_vtb()
    for live_status in ("is_live", "is_upcoming"):
        st, _, reason = decide_initial_status(
            DiscoveredVideo(video_id="v1", title="t", source_url="https://youtu.be/v1", live_status=live_status),
            vtb,
        )
        assert st == VideoStatus.SKIPPED
        assert live_status in reason

    st_mem, _, _ = decide_initial_status(
        DiscoveredVideo(video_id="v2", title="t", source_url="https://youtu.be/v2", availability="subscriber_only"),
        vtb,
    )
    assert st_mem == VideoStatus.SKIPPED


def test_monitor_enforces_post_stream_cooldown_and_long_video_skip() -> None:
    vtb = _dummy_vtb(long_policy="skip")
    now = datetime(2026, 12, 16, 12, 10, 0, tzinfo=timezone.utc)
    end_ts = int(datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp())

    st, cooldown_until, _ = decide_initial_status(
        DiscoveredVideo(
            video_id="v3",
            title="Ended Stream",
            source_url="https://youtu.be/v3",
            live_status="was_live",
            release_timestamp=end_ts,
            duration_sec=1800,
        ),
        vtb,
        cooldown_minutes=20,
        now=now,
    )
    assert st == VideoStatus.WAITING_COOLDOWN
    assert cooldown_until == "2026-12-16T12:20:00Z"

    st_long, _, reason = decide_initial_status(
        DiscoveredVideo(
            video_id="v4",
            title="4h Stream",
            source_url="https://youtu.be/v4",
            duration_sec=14400,
        ),
        vtb,
        now=now,
    )
    assert st_long == VideoStatus.SKIPPED
    assert "duration=" in reason


def test_downloader_four_gates_command_builder(tmp_path: Path) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    pot_home = tmp_path / "pot"
    (pot_home / "build").mkdir(parents=True)
    (pot_home / "build" / "generate_once.js").write_text("// stub", encoding="utf-8")
    fake_node = tmp_path / "node.exe"
    fake_node.write_text("", encoding="utf-8")

    dl = YouTubeDownloader(
        DownloadConfig(
            cookies_file=str(cookies),
            pot_server_home=str(pot_home),
            pot_plugin_dir=str(pot_home),
            node_bin=str(fake_node),
            proxy="http://127.0.0.1:7898",
        )
    )
    cmd, env, four_gates = dl.build_command("https://www.youtube.com/watch?v=test", tmp_path / "work")
    assert four_gates is True
    assert "--cookies" in cmd
    assert "--remote-components" in cmd and "ejs:github" in cmd
    assert any("mweb,default" in arg for arg in cmd)
    assert str(pot_home) in env.get("PYTHONPATH", "")


def test_biliup_uploader_command_enforces_repost_and_private_mode(tmp_path: Path) -> None:
    mp4 = tmp_path / "output.mp4"
    mp4.write_bytes(b"fake")
    uploader = BiliupUploader(cookies_path=tmp_path / "cookies.json")
    cmd = uploader.build_command(
        UploadRequest(
            video_path=mp4,
            title="【AI熟肉】测试",
            source_url="https://www.youtube.com/watch?v=abc123",
            publish_mode=PublishMode.PRIVATE,
        )
    )
    assert "--copyright" in cmd and cmd[cmd.index("--copyright") + 1] == "2"
    assert "--source" in cmd and cmd[cmd.index("--source") + 1] == "https://www.youtube.com/watch?v=abc123"
    assert "--extra-fields" in cmd
