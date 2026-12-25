"""Regression tests for Bilibili collection (合集 / Season) fetching, persistence, and upload attachment."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.models import PublishMode, PublishTemplateCreate, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline import bilibili_season as season_mod
from app.pipeline import upload_orchestrator as orch_mod
from app.pipeline.bilibili_season import (
    add_video_to_bilibili_season,
    list_bilibili_seasons,
    load_biliup_web_credentials,
)
from app.pipeline.uploader import BiliupUploader, UploadRequest, UploadResult


def _write_cookies(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "cookie_info": {
            "cookies": [
                {"name": "SESSDATA", "value": "sess_abc"},
                {"name": "bili_jct", "value": "csrf_xyz"},
                {"name": "DedeUserID", "value": "123456"},
            ]
        },
        "token_info": {"mid": 123456, "access_token": "tok_123"},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_biliup_web_credentials_and_season_api_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookies_file = tmp_path / "biliup_cookies.json"
    _write_cookies(cookies_file)

    creds = load_biliup_web_credentials(cookies_file)
    assert creds.mid == 123456
    assert creds.csrf == "csrf_xyz"
    assert "SESSDATA=sess_abc" in creds.cookie_header

    posted_requests: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    class _Resp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return self._body

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str, params: dict[str, Any] | None = None) -> _Resp:
            if "creative/web/seasons" in url:
                return _Resp(
                    {
                        "code": 0,
                        "data": {
                            "total": 2,
                            "seasons": [
                                {
                                    "season": {"id": 1001, "title": "星街熟肉合集", "desc": "日常切片"},
                                    "sections": [{"id": 5001, "title": "正片", "epCount": 12}],
                                },
                                {
                                    "season": {"id": 1002, "title": "歌回精选合集", "desc": ""},
                                    "sections": [],
                                },
                            ],
                        },
                    }
                )
            if "creative/web/season" in url:
                sid = int((params or {}).get("id") or 0)
                if sid == 1002:
                    return _Resp(
                        {
                            "code": 0,
                            "data": {
                                "sections": {
                                    "sections": [
                                        {"id": 6001, "title": "正片", "epCount": 5},
                                        {"id": 6002, "title": "翻唱", "epCount": 3},
                                    ]
                                }
                            },
                        }
                    )
                return _Resp({"code": 0, "data": {"sections": {"sections": [{"id": 5001, "title": "正片"}]}}})
            if "x/web/archive/view" in url:
                return _Resp(
                    {
                        "code": 0,
                        "data": {
                            "archive": {"aid": 998877, "bvid": "BV1Season0001", "title": "测试稿件", "season_id": 0},
                            "videos": [{"cid": 445566, "title": "P1"}],
                        },
                    }
                )
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url: str, params: dict[str, Any] | None = None, json: dict[str, Any] | None = None) -> _Resp:
            posted_requests.append((url, dict(params or {}), dict(json or {})))
            return _Resp({"code": 0, "message": "0"})

    monkeypatch.setattr(httpx, "Client", _Client)

    seasons = list_bilibili_seasons(cookies_file)
    assert len(seasons) == 2
    assert seasons[0].id == 1001 and seasons[0].title == "星街熟肉合集" and seasons[0].ep_count == 12
    assert seasons[0].default_section_id == 5001
    assert seasons[1].id == 1002 and len(seasons[1].sections) == 2 and seasons[1].ep_count == 8

    res = add_video_to_bilibili_season(
        bvid="BV1Season0001",
        season_id=1002,
        section_id=6002,
        title="深夜翻唱",
        cookies_path=cookies_file,
        retries=1,
        retry_delay_sec=0.0,
    )
    assert res["ok"] is True
    assert res["section_id"] == 6002
    assert len(posted_requests) == 1
    url, params, body = posted_requests[0]
    assert "episodes/add" in url
    assert params["csrf"] == "csrf_xyz"
    assert body["sectionId"] == 6002
    assert body["episodes"][0]["aid"] == 998877
    assert body["episodes"][0]["cid"] == 445566
    assert body["episodes"][0]["title"] == "深夜翻唱"


def test_season_extra_fields_merge_override_and_post_upload_attach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    client = TestClient(app)

    # 1) Unconfigured cookies -> GET /api/bilibili/seasons degrades cleanly
    r_unconf = client.get("/api/bilibili/seasons")
    assert r_unconf.status_code == 200
    assert r_unconf.json()["configured"] is False
    assert r_unconf.json()["seasons"] == []

    _write_cookies(cfg.cookies_dir / "biliup_cookies.json")

    # 2) BiliupUploader merges is_only_self + season_id into a single --extra-fields JSON
    dummy_mp4 = tmp_path / "v.mp4"
    dummy_mp4.write_bytes(b"mp4")
    uploader = BiliupUploader(biliup_bin="biliup", cookies_path=cfg.cookies_dir / "biliup_cookies.json")
    cmd_priv_season = uploader.build_command(
        UploadRequest(
            video_path=dummy_mp4,
            title="私密加合集测试",
            source_url="https://www.youtube.com/watch?v=season00001",
            publish_mode=PublishMode.PRIVATE,
            season_id=1001,
        )
    )
    assert cmd_priv_season.count("--extra-fields") == 1
    extra_obj = json.loads(cmd_priv_season[cmd_priv_season.index("--extra-fields") + 1])
    assert extra_obj == {"is_only_self": 1, "season_id": 1001}

    # Explicit non-default section_id omits season_id from --extra-fields so post-upload targets exact section
    cmd_custom_sec = uploader.build_command(
        UploadRequest(
            video_path=dummy_mp4,
            title="指定小节测试",
            source_url="https://www.youtube.com/watch?v=season00001",
            publish_mode=PublishMode.PUBLIC,
            season_id=1002,
            section_id=6002,
        )
    )
    assert "--extra-fields" not in cmd_custom_sec

    # 3) Template/VTuber season inheritance + video-level explicit 0 ("不加入合集") override
    tpl = repo.create_publish_template(
        PublishTemplateCreate(name="合集模板", bili_season_id=1001, publish_mode=PublishMode.PUBLIC)
    )
    vtb = repo.create_vtuber(
        VtuberCreate(
            name="测试VTB",
            channel_id="UCseason00000000000001",
            channel_url="https://www.youtube.com/channel/UCseason00000000000001",
            publish_template_id=tpl.id,
            bili_season_id=1001,
        )
    )
    work_dir = cfg.videos_dir / "youtube_season00001"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "output.mp4").write_bytes(b"mp4")
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="season00001",
        source_url="https://www.youtube.com/watch?v=season00001",
        vtuber_id=vtb.id,
        title_orig="Season Clip",
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(rec.id, work_dir=str(work_dir), title_zh="【AI熟肉】合集测试")

    # Inherited season 1001 appears in dry-run command
    dry_inherit = client.post(f"/api/videos/{rec.id}/upload", json={"dry_run": True})
    assert dry_inherit.status_code == 200
    cmd_inh = dry_inherit.json()["command"]
    assert json.loads(cmd_inh[cmd_inh.index("--extra-fields") + 1])["season_id"] == 1001

    # Explicitly setting bili_season_id = 0 overrides template/VTuber season ("不加入合集")
    assert client.patch(f"/api/videos/{rec.id}", json={"bili_season_id": 0, "bili_section_id": None}).status_code == 200
    dry_none = client.post(f"/api/videos/{rec.id}/upload", json={"dry_run": True})
    assert dry_none.status_code == 200
    assert "--extra-fields" not in dry_none.json()["command"]

    # 4) Full background upload calls add_video_to_bilibili_season when season_id is chosen
    monkeypatch.setattr(BiliupUploader, "is_available", lambda self: True)
    attach_calls: list[dict[str, Any]] = []
    done_ev = threading.Event()

    def _fake_upload(self: BiliupUploader, req: UploadRequest, *, dry_run: bool = False, **kwargs: Any) -> UploadResult:
        return UploadResult(bvid="BV1Attached01", stdout_tail="ok", command=self.build_command(req), dry_run=dry_run)

    def _fake_attach(**kwargs: Any) -> dict[str, Any]:
        attach_calls.append(kwargs)
        done_ev.set()
        return {"ok": True, "already_bound": False, "season_id": kwargs["season_id"], "section_id": kwargs.get("section_id"), "message": "ok"}

    monkeypatch.setattr(BiliupUploader, "upload", _fake_upload)
    monkeypatch.setattr(orch_mod, "add_video_to_bilibili_season", _fake_attach)

    r_up = client.post(
        f"/api/videos/{rec.id}/upload",
        json={"publish_mode": "public", "delay_hours": 8, "season_id": 1002, "section_id": 6002, "dry_run": False},
    )
    assert r_up.status_code == 200
    assert done_ev.wait(timeout=3.0)
    assert len(attach_calls) == 1
    assert attach_calls[0]["bvid"] == "BV1Attached01"
    assert attach_calls[0]["season_id"] == 1002
    assert attach_calls[0]["section_id"] == 6002

    # 5) Manual post-upload attach endpoint POST /api/videos/{id}/season works on uploaded video
    from app.api import routes as routes_mod

    manual_calls: list[dict[str, Any]] = []

    def _fake_manual_attach(**kwargs: Any) -> dict[str, Any]:
        manual_calls.append(kwargs)
        return {"ok": True, "already_bound": False, "season_id": kwargs["season_id"], "section_id": kwargs.get("section_id"), "message": "已加入合集"}

    monkeypatch.setattr(routes_mod, "add_video_to_bilibili_season", _fake_manual_attach)
    # Wait briefly until background thread writes bvid
    import time

    for _ in range(30):
        v_now = repo.get_video(rec.id)
        if v_now and v_now.bvid:
            break
        time.sleep(0.05)
    r_attach = client.post(f"/api/videos/{rec.id}/season", json={"season_id": 1001, "section_id": None})
    assert r_attach.status_code == 200
    assert r_attach.json()["ok"] is True
    assert manual_calls[0]["bvid"] == "BV1Attached01"
    assert manual_calls[0]["season_id"] == 1001
