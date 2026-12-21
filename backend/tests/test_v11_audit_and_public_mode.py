"""Regression tests for V1.1 PublishMode.PUBLIC and full-project bug audit fixes."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.models import PublishMode, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import notifier as notifier_mod
from app.pipeline.notifier import NotificationConfig, Notifier
from app.pipeline.renderer import escape_ffmpeg_filter_path
from app.pipeline.uploader import BiliupUploader, UploadRequest, UploadResult
from app.system.diagnostics import redact_text
from app.system.proxy import apply_httpx_proxy_kwargs, normalize_proxy_url
from app.system.updater import AppUpdateManager
from app.worker import runner as runner_mod


def _make_app(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)
    return cfg, app, client


def test_public_publish_mode_command_and_api(tmp_path: Path, monkeypatch: Any) -> None:
    video_file = tmp_path / "final.mp4"
    video_file.write_bytes(b"mp4data")

    # 1) BiliupUploader.build_command omits --dtime and --extra-fields for PUBLIC
    uploader = BiliupUploader(biliup_bin="biliup", cookies_path=tmp_path / "cookies.json")
    cmd = uploader.build_command(
        UploadRequest(
            video_path=video_file,
            title="【AI熟肉】公开发布测试",
            source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            publish_mode=PublishMode.PUBLIC,
            delay_hours=8,
            tid=27,
            tags=["VTuber"],
        )
    )
    assert "--copyright" in cmd and cmd[cmd.index("--copyright") + 1] == "2"
    assert "--source" in cmd and "dQw4w9WgXcQ" in cmd[cmd.index("--source") + 1]
    assert "--dtime" not in cmd
    assert "--extra-fields" not in cmd

    # 2) API upload: public with delay_hours=0 succeeds; scheduled with delay_hours=0 returns 400 (Chinese)
    cfg, app, client = _make_app(tmp_path)
    repo = app.state.repo
    work_dir = cfg.videos_dir / "yt_pub_1"
    work_dir.mkdir(parents=True, exist_ok=True)
    rendered = work_dir / "output.mp4"
    rendered.write_bytes(b"rendered")
    cfg.cookies_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cookies_dir / "biliup_cookies.json").write_text('{"token_info":{"mid":12345}}', encoding="utf-8")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="yt_pub_1",
        vtuber_id=None,
        source_url="https://www.youtube.com/watch?v=pubtest001",
        title_orig="Public Mode Test",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(
        rec.id,
        work_dir=str(work_dir),
        title_zh="公开发布标题",
        status=VideoStatus.PENDING_REVIEW,
    )

    monkeypatch.setattr(BiliupUploader, "is_available", lambda self: True)
    done_ev = threading.Event()
    captured_modes: list[PublishMode] = []

    def _fake_upload(self: BiliupUploader, req: UploadRequest, *, dry_run: bool = False, **kwargs: Any) -> UploadResult:
        if dry_run:
            return UploadResult(bvid="", stdout_tail="dry", command=self.build_command(req), dry_run=True)
        captured_modes.append(req.publish_mode)
        done_ev.set()
        return UploadResult(bvid="BV1Public0001", stdout_tail="ok", command=self.build_command(req), dry_run=False)

    monkeypatch.setattr(BiliupUploader, "upload", _fake_upload)

    # Scheduled mode with delay_hours=0 -> friendly Chinese HTTP 400
    r_bad = client.post(
        f"/api/videos/{rec.id}/upload",
        json={"publish_mode": "scheduled", "delay_hours": 0, "tid": 27, "tags": ["VTuber"], "dry_run": False},
    )
    assert r_bad.status_code == 400
    assert "4" in r_bad.json()["detail"] and "48" in r_bad.json()["detail"]

    # Public mode with delay_hours=0 -> succeeds
    r_pub = client.post(
        f"/api/videos/{rec.id}/upload",
        json={"publish_mode": "public", "delay_hours": 0, "tid": 27, "tags": ["VTuber"], "dry_run": False},
    )
    assert r_pub.status_code == 200
    assert done_ev.wait(timeout=3.0)
    assert captured_modes == [PublishMode.PUBLIC]

    # 3) Publish template supports publish_mode="public"
    r_tpl = client.post(
        "/api/publish-templates",
        json={
            "name": "立刻公开模板",
            "publish_mode": "public",
            "delay_hours": 8,
            "tid": 27,
            "tags": ["VTuber"],
        },
    )
    assert r_tpl.status_code == 201
    assert r_tpl.json()["publish_mode"] == "public"


def test_vtuber_patch_ignores_null_fields_and_template_integrity(tmp_path: Path) -> None:
    _, app, client = _make_app(tmp_path)
    repo = app.state.repo

    vtb = repo.create_vtuber(
        VtuberCreate(
            name="TestVTB",
            channel_id="UC1234567890",
            channel_url="https://www.youtube.com/channel/UC1234567890",
            bili_tags=["VTuber", "切片"],
        )
    )

    r_patch = client.patch(f"/api/vtubers/{vtb.id}", json={"bili_tags": None, "name": None})
    assert r_patch.status_code == 200
    r_list = client.get("/api/vtubers")
    assert r_list.status_code == 200
    found = [row for row in r_list.json() if row["id"] == vtb.id][0]
    assert found["name"] == "TestVTB"
    assert found["bili_tags"] == ["VTuber", "切片"]

    # Template duplicate name -> 409, and 404 update must not wipe existing is_default
    r_t1 = client.post("/api/publish-templates", json={"name": "TplA", "is_default": True})
    r_t2 = client.post("/api/publish-templates", json={"name": "TplB", "is_default": False})
    assert r_t1.status_code == 201 and r_t2.status_code == 201
    t1_id = r_t1.json()["id"]
    t2_id = r_t2.json()["id"]

    r_dup = client.patch(f"/api/publish-templates/{t2_id}", json={"name": "TplA"})
    assert r_dup.status_code == 409

    r_404 = client.patch("/api/publish-templates/999999", json={"is_default": True})
    assert r_404.status_code == 404
    t1_after = repo.get_publish_template(t1_id)
    assert t1_after is not None and t1_after.is_default is True


def test_settings_validation_rejects_bad_cleanup_and_monitor_values(tmp_path: Path) -> None:
    _, _, client = _make_app(tmp_path)

    r_bad_cleanup = client.put("/api/settings", json={"values": {"cleanup_policy": {"mode": "invalid_mode"}}})
    assert r_bad_cleanup.status_code == 400

    r_empty_cooldown = client.put(
        "/api/settings", json={"values": {"monitor": {"post_stream_cooldown_minutes": ""}}}
    )
    assert r_empty_cooldown.status_code == 200
    assert r_empty_cooldown.json()["monitor"]["post_stream_cooldown_minutes"] == 20

    r_bad_cooldown = client.put(
        "/api/settings", json={"values": {"monitor": {"post_stream_cooldown_minutes": "abc"}}}
    )
    assert r_bad_cooldown.status_code == 400


def test_escape_ffmpeg_filter_path_handles_apostrophe() -> None:
    escaped = escape_ffmpeg_filter_path(Path("C:/Users/O'Connor/sub.ass"))
    assert r"'\\\''" in escaped
    assert "O'Connor" not in escaped


def test_proxy_normalization_and_httpx_kwargs() -> None:
    raw = "http=http://127.0.0.1:7890;https=http://127.0.0.1:7890"
    assert normalize_proxy_url(raw) == "http://127.0.0.1:7890"

    kw_direct: dict[str, Any] = {}
    apply_httpx_proxy_kwargs(kw_direct, "DIRECT")
    assert kw_direct.get("trust_env") is False
    assert "proxy" not in kw_direct

    kw_bad: dict[str, Any] = {}
    apply_httpx_proxy_kwargs(kw_bad, "ftp=127.0.0.1:21;")
    assert "proxy" not in kw_bad

    # Verify socksio is installed and usable with httpx SOCKS5 proxy
    with httpx.Client(proxy="socks5://127.0.0.1:7890", trust_env=False):
        pass


def test_redact_text_masks_telegram_bot_url() -> None:
    raw = "Request failed: https://api.telegram.org/bot123456:ABCdef_XYZ/sendMessage?chat_id=1"
    masked = redact_text(raw)
    assert "123456:ABCdef_XYZ" not in masked
    assert "https://api.telegram.org/bot***REDACTED***/sendMessage" in masked


def test_post_processing_preserves_user_edits_and_skips_duplicate_auto_upload(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg, app, _ = _make_app(tmp_path)
    repo = app.state.repo
    worker = app.state.worker

    vtb = repo.create_vtuber(
        VtuberCreate(
            name="AutoVTB",
            channel_id="UCauto123456",
            channel_url="https://www.youtube.com/channel/UCauto123456",
            auto_upload=True,
            allow_repost_confirmed=True,
        )
    )
    work_dir = cfg.videos_dir / "yt_keep_meta"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "source.info.json").write_text(
        json.dumps({"title": "Orig JP", "description": "Orig Desc"}),
        encoding="utf-8",
    )
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="yt_keep_meta",
        vtuber_id=vtb.id,
        source_url="https://www.youtube.com/watch?v=keepmeta01",
        title_orig="Orig JP",
        status=VideoStatus.RENDERING,
    )
    repo.update_video(
        rec.id,
        work_dir=str(work_dir),
        title_zh="用户自定义标题",
        desc_zh="用户自定义简介",
        bvid="BV1AlreadyDone",
    )

    translate_called = False
    upload_called = False

    def _boom_translate(*args: Any, **kwargs: Any):
        nonlocal translate_called
        translate_called = True
        raise AssertionError("translate_metadata should be skipped when both title_zh and desc_zh exist")

    def _boom_upload(*args: Any, **kwargs: Any):
        nonlocal upload_called
        upload_called = True
        raise AssertionError("start_bilibili_upload should be skipped when video.bvid is already set")

    monkeypatch.setattr(runner_mod, "translate_metadata", _boom_translate)
    monkeypatch.setattr(runner_mod, "start_bilibili_upload", _boom_upload)
    monkeypatch.setattr(runner_mod, "send_configured_notification", lambda *args, **kwargs: None)

    video = repo.get_video(rec.id)
    assert video is not None
    assert worker._run_post_processing(video) is True
    assert translate_called is False
    assert upload_called is False

    updated = repo.get_video(rec.id)
    assert updated is not None
    assert updated.title_zh == "用户自定义标题"
    assert updated.desc_zh == "用户自定义简介"
    assert updated.status == VideoStatus.PENDING_REVIEW


def test_updater_guards_concurrent_apply_and_honors_cancel(tmp_path: Path) -> None:
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    stage_root = tmp_path / "stage"
    payload_dir = stage_root / "AutoYaki"
    payload_dir.mkdir(parents=True)
    (payload_dir / "AutoYaki.exe").write_bytes(b"exe")

    mgr = AppUpdateManager(
        logs_dir=tmp_path / "logs",
        is_busy_fn=lambda: False,
        install_dir_override=install_dir,
        countdown_seconds=1,
    )
    mgr._stage_root = stage_root
    mgr._payload_dir = payload_dir
    mgr._state.update({"state": "ready_to_apply", "version": "V1.2"})

    # 1) Reject concurrent apply_update while state == "applying"
    mgr.apply_update(force=True, spawn_updater=False)
    with pytest.raises(RuntimeError, match="正在执行中"):
        mgr.apply_update(force=True, spawn_updater=False)

    # 2) Cancel before _wait_and_auto_apply must not enter waiting_for_idle
    mgr._state.update({"state": "idle", "version": "V1.2"})
    mgr._is_busy_fn = lambda: True
    mgr._cancel_event.set()
    mgr._wait_and_auto_apply()
    assert mgr.get_status()["state"] != "waiting_for_idle"


def test_notifier_isolates_per_channel_failures(monkeypatch: Any) -> None:
    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def post(self, url: str, json: dict[str, Any] | None = None) -> httpx.Response:
            req = httpx.Request("POST", url)
            if "api.telegram.org" in url:
                return httpx.Response(500, json={"ok": False, "description": "boom"}, request=req)
            return httpx.Response(200, json={"code": 0}, request=req)

    monkeypatch.setattr(notifier_mod.httpx, "Client", _FakeClient)
    notifier = Notifier(
        NotificationConfig(
            telegram_bot_token="123:abc",
            telegram_chat_id="999",
            discord_webhook_url="https://discord.com/api/webhooks/1/tok",
            generic_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc",
        )
    )
    delivered = notifier.send("Title", "Body")
    assert "discord" in delivered
    assert "feishu" in delivered
    assert "telegram" not in delivered
