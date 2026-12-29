"""Tests for optional AI Bilibili timeline summaries, chapters, OpenAI fallback, and delayed comment pinning."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.db.database import Database
from app.db.models import PublishMode, PublishTemplateCreate, VideoStatus
from app.db.repository import Repository
from app.main import create_app
from app.pipeline.bilibili_timeline import (
    dispatch_pending_timeline_for_video,
    post_and_pin_timeline_comment,
    submit_video_chapters,
)
from app.pipeline.chapters import (
    MAX_BILI_COMMENT_CHARS,
    TimelineConfig,
    TimelineItem,
    TimelinePublishOptions,
    TimelineSummaryDocument,
    extract_youtube_chapters,
    format_bili_timestamp,
    generate_timeline_summary,
    inspect_timeline_staleness,
    load_effective_subtitle_context,
    normalize_chapters,
    normalize_timeline_config,
    render_comment_parts,
    resolve_effective_timeline_config,
    save_timeline_summary,
)
from app.pipeline.cleaner import DiskCleaner
from app.pipeline.metadata import build_compliant_description
from app.pipeline.nonoka_sync import compute_document_hash, compute_pieces_hash, save_render_plan
from app.system.diagnostics import build_diagnostics_zip
from app.worker.runner import EventHub, SerialWorker
from app.worker.scheduler import PollScheduler


class _FakeLlmAdapter:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def llm_complete(
        self,
        *,
        role: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"role": role, "messages": messages, "max_tokens": max_tokens})
        content = self.responses.pop(0) if self.responses else "{}"
        return {"content": content, "model": "fake-gemini"}


def _write_fake_bili_cookies(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "cookie_info": {
            "cookies": [
                {"name": "SESSDATA", "value": "sess_demo_value", "expires": 2000000000},
                {"name": "bili_jct", "value": "csrf_token_xyz", "expires": 2000000000},
                {"name": "DedeUserID", "value": "123456", "expires": 2000000000},
            ]
        },
        "token_info": {"mid": 123456},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_sample_doc(lines: list[tuple[float, float, str, str]]) -> dict[str, Any]:
    main_subs = []
    guest_subs = []
    for t0, t1, spk, zh in lines:
        if spk == "星街":
            main_subs.append({"t0": t0, "t1": t1, "zh": zh, "ja": ""})
        else:
            guest_subs.append({"t0": t0, "t1": t1, "zh": zh, "ja": ""})
    tracks = []
    if guest_subs:
        tracks.append({"id": "s1", "name": "樱巫女", "segs": guest_subs})
    return {
        "schema": 1,
        "rev": 1,
        "video_id": "loc_demo",
        "title": "Demo",
        "track_meta": {"name": "星街"},
        "subtitles": main_subs,
        "tracks": tracks,
        "effects": [],
        "styles": "",
    }


def test_default_disabled_and_zero_side_effects_in_post_process_and_diagnostics(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    repo = Repository(db)
    events = EventHub()

    # Defaults are all safely OFF
    eff = resolve_effective_timeline_config(repo.get_setting("timeline", {}))
    assert eff.enabled is False
    assert eff.auto_post_comment is False
    assert eff.enable_chapters is False
    assert eff.auto_submit_chapters is False
    assert eff.include_in_desc is False

    # Saving custom key must be redacted in diagnostics export
    repo.set_setting(
        "timeline",
        normalize_timeline_config(
            {
                "enabled": False,
                "custom_llm_base_url": "https://api.example.com/v1",
                "custom_llm_api_key": "sk-super-secret-key-999999",
                "custom_llm_model": "deepseek-chat",
            }
        ),
    )
    zip_bytes, _ = build_diagnostics_zip(
        config=cfg,
        repo=repo,
        system_snapshot={"timeline": {"enabled": False}},
        recent_events=[],
    )
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        summary_txt = zf.read("summary.json").decode("utf-8")
    assert "sk-super-secret-key-999999" not in summary_txt
    assert "***REDACTED***" in summary_txt

    # Scheduler timeline dispatch is an immediate no-op when nothing is pending
    sched = PollScheduler(cfg, repo, events)
    assert sched.trigger_timeline_dispatch_now() == []

    # Post-processing skips timeline generation completely when enabled=False
    work_dir = cfg.videos_dir / "youtube_vid_off"
    work_dir.mkdir(parents=True, exist_ok=True)
    doc = _make_sample_doc([(5.0, 10.0, "星街", "大家好"), (20.0, 25.0, "樱巫女", "第一问开始")])
    (work_dir / "nonoka_document.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="vid_off",
        source_url="https://youtu.be/vid_off",
        vtuber_id=None,
        title_orig="Test Stream",
        duration_sec=1800,
        status=VideoStatus.POST_PROCESSING,
    )
    repo.update_video(vid.id, work_dir=str(work_dir))

    worker = SerialWorker(cfg, repo, events)
    with patch("app.worker.runner.generate_timeline_summary") as mock_gen:
        assert worker._run_post_processing(repo.get_video(vid.id)) is True  # type: ignore[arg-type]
        mock_gen.assert_not_called()
    assert not (work_dir / "timeline_summary.json").is_file()
    assert repo.get_video(vid.id).status == VideoStatus.PENDING_REVIEW  # type: ignore[union-attr]


def test_remapped_subtitle_timestamps_staleness_and_youtube_chapters(tmp_path: Path) -> None:
    work_dir = tmp_path / "vid_cut"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Original video has 0..60s waiting room (deleted), 60..120s kept, 120..180s break (deleted), 180..300s kept
    doc = _make_sample_doc(
        [
            (10.0, 20.0, "星街", "待机中（将被剪掉）"),
            (75.0, 80.0, "星街", "第一问：最喜欢的食物"),
            (150.0, 160.0, "星街", "中场休息（将被剪掉）"),
            (210.0, 218.0, "樱巫女", "第二问：平时休息做什么"),
        ]
    )
    (work_dir / "nonoka_document.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    pieces = [(60.0, 120.0), (180.0, 300.0)]
    save_render_plan(
        work_dir,
        {
            "doc_hash": compute_document_hash(doc),
            "video_edit_pieces": [{"t0": 60.0, "t1": 120.0}, {"t0": 180.0, "t1": 300.0}],
            "video_edit_hash": compute_pieces_hash(pieces),
            "effective_duration_sec": 180.0,
        },
    )
    (work_dir / "source.info.json").write_text(
        json.dumps(
            {
                "chapters": [
                    {"start_time": 0, "end_time": 60, "title": "Waiting"},
                    {"start_time": 65, "end_time": 120, "title": "Q1 Food"},
                    {"start_time": 190, "end_time": 300, "title": "Q2 Hobby"},
                ]
            }
        ),
        encoding="utf-8",
    )

    ctx = load_effective_subtitle_context(work_dir)
    utts = ctx["utterances"]
    # Deleted segments are dropped; kept segments map 75->15 and 210->90
    assert len(utts) == 2
    assert round(utts[0].t0) == 15
    assert utts[0].speaker == "星街"
    assert round(utts[1].t0) == 90
    assert utts[1].speaker == "樱巫女"

    yt_ch = extract_youtube_chapters(
        work_dir,
        video_edit_pieces=ctx["video_edit_pieces"],
        effective_duration_sec=ctx["effective_duration_sec"],
    )
    assert [c["title"] for c in yt_ch] == ["Q1 Food", "Q2 Hobby"]
    assert yt_ch[0]["start_sec"] == 5
    assert yt_ch[1]["start_sec"] == 70

    # Anchoring uses seg_id real timestamp (ignoring hallucinated "99:59" time from LLM)
    fake_llm = _FakeLlmAdapter(
        [
            json.dumps(
                {
                    "resolved_mode": "qa_list",
                    "detected_type": "30问杂谈",
                    "items": [
                        {"seg_id": 1, "time": "99:59", "label": "Q1 最喜欢的食物", "detail": "爱吃拉面", "importance": 4},
                        {"seg_id": 2, "time": "88:88", "label": "Q2 休息做什么", "detail": "", "importance": 4},
                    ],
                    "chapters": [
                        {"seg_id": 1, "time": "00:15", "title": "Q1 饮食偏好"},
                        {"seg_id": 2, "time": "01:30", "title": "Q2 日常生活"},
                    ],
                    "warnings": [],
                },
                ensure_ascii=False,
            )
        ]
    )
    tl_cfg = TimelineConfig(enabled=True, lead_in_sec=1, enable_chapters=True, chapters_min_gap_sec=15)
    summary = generate_timeline_summary(
        work_dir=work_dir,
        cfg=tl_cfg,
        title="双人30问",
        vtuber_names=["星街", "樱巫女"],
        adapter=fake_llm,  # type: ignore[arg-type]
    )
    assert summary.used_youtube_chapters is True
    assert summary.items[0].start_sec == 14  # 15 - 1 lead_in
    assert summary.items[1].start_sec == 89  # 90 - 1 lead_in
    assert summary.chapters[0].from_sec == 0  # Auto-anchored to 00:00
    assert summary.chapters[-1].to_sec == 180

    # Staleness check detects edit change cleanly
    stale, _ = inspect_timeline_staleness(work_dir, summary)
    assert stale is False
    save_render_plan(
        work_dir,
        {
            "doc_hash": compute_document_hash(doc),
            "video_edit_pieces": [{"t0": 30.0, "t1": 300.0}],
            "video_edit_hash": compute_pieces_hash([(30.0, 300.0)]),
            "effective_duration_sec": 270.0,
        },
    )
    stale_after, reason = inspect_timeline_staleness(work_dir, summary)
    assert stale_after is True
    assert "剪辑" in reason


def test_30_questions_comment_splitting_and_chapter_merging() -> None:
    items = [
        TimelineItem(
            id=f"it_{i}",
            start_sec=i * 120,
            label=f"Q{i} 这是第{i}个关于平时直播趣事与个人喜好的详细问题",
            detail=f"聊到了非常搞笑的第{i}个幕后小故事细节",
            importance=4,
            selected=True,
        )
        for i in range(1, 31)
    ]

    # Split policy guarantees every chunk <= 1000 chars with ASCII ':' timestamps
    split_parts = render_comment_parts(items, overflow_policy="split_reply")
    assert len(split_parts) >= 2
    assert all(len(p) <= MAX_BILI_COMMENT_CHARS for p in split_parts)
    assert "02:00 Q1 " in split_parts[0]
    assert "续 1" in split_parts[1]

    # Compact policy fits into a single <= 1000 char comment
    compact_parts = render_comment_parts(items, overflow_policy="compact")
    assert len(compact_parts) == 1
    assert len(compact_parts[0]) <= MAX_BILI_COMMENT_CHARS

    # 30 questions auto-merge into <= 8 clean continuous progress-bar chapters starting at 00:00
    chapters = normalize_chapters(
        [],
        fallback_items=items,
        duration_sec=3800.0,
        max_count=8,
        min_gap_sec=30,
        max_title_len=12,
        resolved_mode="qa_list",
        merge_qa=True,
    )
    assert 3 <= len(chapters) <= 8
    assert chapters[0].from_sec == 0
    assert chapters[-1].to_sec == 3800
    for i in range(len(chapters) - 1):
        assert chapters[i].to_sec == chapters[i + 1].from_sec
        assert (chapters[i + 1].from_sec - chapters[i].from_sec) >= 30
    assert all(len(c.title) <= 12 and ":" not in c.title for c in chapters)
    assert format_bili_timestamp(3665) == "01:01:05"


def test_long_transcript_triggers_map_reduce_and_custom_openai_fallback(tmp_path: Path) -> None:
    work_dir = tmp_path / "long_stream"
    work_dir.mkdir(parents=True, exist_ok=True)
    # Generate enough Chinese text to exceed 20KB windowing when tested with monkeypatched limit,
    # and verify custom OpenAI-compatible HTTP client works with adapter=None (FineSub CLI mode).
    lines = [(float(i * 10), float(i * 10 + 8), "星街", f"第{i}段直播聊天内容今天发生了超级有趣的事情哈哈哈哈" * 3) for i in range(1, 220)]
    doc = _make_sample_doc(lines)
    (work_dir / "nonoka_document.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    call_count = 0

    def _fake_post(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert url == "https://mock.llm.local/v1/chat/completions"
        req = httpx.Request("POST", url)
        # First N calls are map windows; final call is reduce
        body = kwargs.get("json") or {}
        prompt_text = body["messages"][-1]["content"]
        if "候选列表" in prompt_text:
            content = json.dumps(
                {
                    "resolved_mode": "highlights",
                    "detected_type": "超长联动直播",
                    "items": [
                        {"seg_id": 5, "label": "开场闲聊", "detail": "", "importance": 3},
                        {"seg_id": 150, "label": "爆笑翻车名场面", "detail": "笑到喘不过气", "importance": 5},
                    ],
                    "warnings": [],
                },
                ensure_ascii=False,
            )
        else:
            content = json.dumps(
                {
                    "detected_type": "超长联动直播",
                    "candidates": [
                        {"seg_id": 5, "label": "开场闲聊", "importance": 3},
                        {"seg_id": 150, "label": "爆笑翻车名场面", "importance": 5},
                    ],
                },
                ensure_ascii=False,
            )
        return httpx.Response(
            200,
            request=req,
            json={"model": "deepseek-chat", "choices": [{"message": {"content": content}}]},
        )

    tl_cfg = TimelineConfig(
        enabled=True,
        llm_provider_mode="nonoka_first",
        custom_llm_base_url="https://mock.llm.local/v1",
        custom_llm_api_key="sk-test-key",
        custom_llm_model="deepseek-chat",
    )
    with patch("app.pipeline.chapters.CUSTOM_OPENAI_SAFE_PROMPT_BYTES", 15_000), patch.object(
        httpx.Client, "post", _fake_post
    ):
        res = generate_timeline_summary(
            work_dir=work_dir,
            cfg=tl_cfg,
            title="超长联动",
            adapter=None,  # Simulates FineSub CLI or Nonoka desktop conflict
        )
    assert call_count >= 3  # At least 2 map windows + 1 reduce pass
    assert res.provider_used == "custom_openai"
    assert res.model_used == "deepseek-chat"
    assert len(res.items) == 2


def test_bilibili_comment_idempotent_pin_retry_and_chapters_fail_soft(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    cookies_path = cfg.cookies_dir / "biliup_cookies.json"
    _write_fake_bili_cookies(cookies_path)

    db = Database(cfg.db_path)
    repo = Repository(db)
    work_dir = cfg.videos_dir / "youtube_bili_test"
    work_dir.mkdir(parents=True, exist_ok=True)

    vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="bili_test",
        source_url="https://youtu.be/bili_test",
        vtuber_id=None,
        title_orig="Bili Test",
        duration_sec=1200,
        status=VideoStatus.UPLOADED,
    )
    repo.update_video(
        vid.id,
        bvid="BV1xx411c7m9",
        work_dir=str(work_dir),
        timeline_comment_status="pending",
        timeline_chapters_status="pending",
        timeline_queued_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )

    summary = TimelineSummaryDocument(
        items=[
            TimelineItem(id="it_1", start_sec=10, label="Q1 开场", selected=True),
            TimelineItem(id="it_2", start_sec=300, label="Q2 爆笑梗", selected=True),
        ],
        chapters=normalize_chapters(
            [{"from_sec": 0, "title": "开场"}, {"from_sec": 300, "title": "核心杂谈"}],
            duration_sec=1200,
        ),
        publish_options=TimelinePublishOptions(
            auto_post_comment=True,
            auto_pin_comment=True,
            enable_chapters=True,
            auto_submit_chapters=True,
        ),
        effective_duration_sec=1200,
    )
    save_timeline_summary(work_dir, summary)

    # 1) When video is still under review (62004), stays pending (never fails)
    def _mock_get_not_ready(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, request=httpx.Request("GET", url), json={"code": 62004, "message": "审核中"})

    with patch.object(httpx.Client, "get", _mock_get_not_ready):
        res1 = dispatch_pending_timeline_for_video(
            repo=repo,
            video=repo.get_video(vid.id),  # type: ignore[arg-type]
            work_dir=work_dir,
            cookies_path=cookies_path,
        )
    assert res1["comment"]["not_ready"] is True
    assert repo.get_video(vid.id).timeline_comment_status == "pending"  # type: ignore[union-attr]

    # 2) Video goes public -> comment posts (64-bit rpid), pin fails transiently, chapters endpoint returns 404
    posted_calls: list[str] = []

    def _mock_get_ready(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        if "/x/v2/reply/main" in str(url):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={
                    "code": 0,
                    "data": {
                        "cursor": {"all_count": 1},
                        "top": {"upper": {"rpid_str": "250123456789012345"}},
                        "top_replies": [{"rpid_str": "250123456789012345"}],
                        "replies": [],
                    },
                },
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"code": 0, "data": {"aid": 998877, "cid": 665544, "duration": 1200, "state": 0}},
        )

    pin_attempt = 0

    def _mock_post_partial(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal pin_attempt
        posted_calls.append(url)
        req = httpx.Request("POST", url)
        if url.endswith("/reply/add"):
            return httpx.Response(200, request=req, json={"code": 0, "data": {"rpid_str": "250123456789012345"}})
        if url.endswith("/reply/top"):
            pin_attempt += 1
            # Exhaust all 4 attempts in the first dispatch tick, then succeed on the next tick
            if pin_attempt <= 4:
                return httpx.Response(200, request=req, json={"code": -404, "message": "啥都木有"})
            return httpx.Response(200, request=req, json={"code": 0, "message": "0"})
        if url.endswith("/card/submit"):
            return httpx.Response(404, request=req, text="not found")
        return httpx.Response(400, request=req, json={"code": -1})

    with patch.object(httpx.Client, "get", _mock_get_ready), patch.object(
        httpx.Client, "post", _mock_post_partial
    ), patch("app.pipeline.bilibili_timeline.time.sleep", return_value=None):
        dispatch_pending_timeline_for_video(
            repo=repo,
            video=repo.get_video(vid.id),  # type: ignore[arg-type]
            work_dir=work_dir,
            cookies_path=cookies_path,
        )
        v_mid = repo.get_video(vid.id)
        assert v_mid is not None
        assert v_mid.status == VideoStatus.UPLOADED  # Never rolled back
        assert v_mid.timeline_comment_status == "posted"
        assert v_mid.timeline_comment_rpid == "250123456789012345"
        assert v_mid.timeline_chapters_status == "failed"
        assert "复制" in v_mid.timeline_chapters_error

        # 3) Next scheduler tick retries pin ONLY — MUST NOT call /reply/add again!
        posted_calls.clear()
        dispatch_pending_timeline_for_video(
            repo=repo,
            video=v_mid,
            work_dir=work_dir,
            cookies_path=cookies_path,
        )
        assert not any(u.endswith("/reply/add") for u in posted_calls)
        assert any(u.endswith("/reply/top") for u in posted_calls)
        v_done = repo.get_video(vid.id)
        assert v_done is not None
        assert v_done.timeline_comment_status == "pinned"
        assert v_done.timeline_comment_error == ""

    # 4) Timeout beyond max_wait_hours cleanly stops polling (both pending and posted)
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=80)).isoformat().replace("+00:00", "Z")
    repo.update_video(vid.id, timeline_comment_status="pending", timeline_queued_at=old_ts)
    dispatch_pending_timeline_for_video(
        repo=repo,
        video=repo.get_video(vid.id),  # type: ignore[arg-type]
        work_dir=work_dir,
        cookies_path=cookies_path,
    )
    assert repo.get_video(vid.id).timeline_comment_status == "skipped"  # type: ignore[union-attr]

    repo.update_video(vid.id, timeline_comment_status="posted", timeline_queued_at=old_ts)
    dispatch_pending_timeline_for_video(
        repo=repo,
        video=repo.get_video(vid.id),  # type: ignore[arg-type]
        work_dir=work_dir,
        cookies_path=cookies_path,
    )
    assert repo.get_video(vid.id).timeline_comment_status == "failed"  # type: ignore[union-attr]

    # 5) Automatic in-call retry recovers immediately when Bilibili returns transient -404 right after /reply/add
    in_call_pin_attempts = 0
    in_call_add_attempts = 0

    def _mock_post_transient_404(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal in_call_pin_attempts, in_call_add_attempts
        req = httpx.Request("POST", url)
        if url.endswith("/reply/add"):
            in_call_add_attempts += 1
            return httpx.Response(200, request=req, json={"code": 0, "data": {"rpid_str": "328273460544"}})
        if url.endswith("/reply/top"):
            in_call_pin_attempts += 1
            if in_call_pin_attempts < 3:
                return httpx.Response(200, request=req, json={"code": -404, "message": "啥都木有"})
            return httpx.Response(200, request=req, json={"code": 0, "message": "0"})
        return httpx.Response(400, request=req, json={"code": -1})

    def _mock_get_ready_transient(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        if "/x/v2/reply/main" in str(url):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={
                    "code": 0,
                    "data": {
                        "cursor": {"all_count": 1},
                        "top": {"upper": {"rpid_str": "328273460544"}},
                        "top_replies": [{"rpid_str": "328273460544"}],
                        "replies": [],
                    },
                },
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"code": 0, "data": {"aid": 998877, "cid": 665544, "duration": 1200, "state": 0}},
        )

    with patch.object(httpx.Client, "get", _mock_get_ready_transient), patch.object(
        httpx.Client, "post", _mock_post_transient_404
    ), patch("app.pipeline.bilibili_timeline.time.sleep", return_value=None):
        auto_pin_res = post_and_pin_timeline_comment(
            bvid="BV1xx411c7m9",
            comment_parts=["📌 本期空降目录\n00:10 开场"],
            cookies_path=cookies_path,
            auto_pin=True,
        )
    assert auto_pin_res["ok"] is True
    assert auto_pin_res["status"] == "pinned"
    assert auto_pin_res["verified"] is True
    assert in_call_add_attempts == 1
    assert in_call_pin_attempts == 3


def test_bilibili_comment_swallow_detection_recheck_repost_and_safe_prompt(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    cookies_path = cfg.cookies_dir / "biliup_cookies.json"
    _write_fake_bili_cookies(cookies_path)

    db = Database(cfg.db_path)
    repo = Repository(db)
    work_dir = cfg.videos_dir / "youtube_swallow_test"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Verify AI prompt explicitly instructs Bilibili anti-swallow wording rules
    doc = _make_sample_doc([(5.0, 10.0, "星街", "开场聊个话题"), (60.0, 70.0, "樱巫女", "搞笑互动")])
    (work_dir / "nonoka_document.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    fake_llm = _FakeLlmAdapter(
        [
            json.dumps(
                {
                    "resolved_mode": "highlights",
                    "detected_type": "日常杂谈",
                    "items": [{"seg_id": 1, "label": "开场闲聊", "importance": 4}],
                },
                ensure_ascii=False,
            )
        ]
    )
    generate_timeline_summary(
        work_dir=work_dir,
        cfg=TimelineConfig(enabled=True),
        title="测试杂谈",
        adapter=fake_llm,  # type: ignore[arg-type]
    )
    sent_prompt = "\n".join(m["content"] for m in fake_llm.calls[0]["messages"])
    assert "静默吞评" in sent_prompt and "反杀" in sent_prompt

    vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="swallow_test",
        source_url="https://youtu.be/swallow_test",
        vtuber_id=None,
        title_orig="Swallow Test",
        duration_sec=1200,
        status=VideoStatus.UPLOADED,
    )
    repo.update_video(vid.id, bvid="BV1swallow999", work_dir=str(work_dir))

    summary = TimelineSummaryDocument(
        items=[TimelineItem(id="it_1", start_sec=10, label="温和标题", selected=True)],
        publish_options=TimelinePublishOptions(auto_post_comment=True, auto_pin_comment=True),
        effective_duration_sec=1200,
    )
    save_timeline_summary(work_dir, summary)

    # 1) Bilibili returns code=0 for both /reply/add and /reply/top, but public /reply/main has 0 comments (swallowed!)
    def _mock_get_empty_public(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        if "/x/v2/reply/main" in str(url):
            assert "Cookie" not in self.headers  # Public perspective must be cookie-free
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={"code": 0, "data": {"cursor": {"all_count": 0}, "top": {"upper": None}, "top_replies": None, "replies": None}},
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"code": 0, "data": {"aid": 556677, "cid": 889900, "duration": 1200, "state": 0}},
        )

    def _mock_post_swallowed(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", url)
        if url.endswith("/reply/add"):
            return httpx.Response(200, request=req, json={"code": 0, "data": {"rpid_str": "111111111111", "reply": None}})
        if url.endswith("/reply/top"):
            return httpx.Response(200, request=req, json={"code": 0, "message": "0"})
        return httpx.Response(400, request=req, json={"code": -1})

    with patch.object(httpx.Client, "get", _mock_get_empty_public), patch.object(
        httpx.Client, "post", _mock_post_swallowed
    ), patch("app.pipeline.bilibili_timeline.time.sleep", return_value=None):
        res_swallow = dispatch_pending_timeline_for_video(
            repo=repo,
            video=repo.get_video(vid.id),  # type: ignore[arg-type]
            work_dir=work_dir,
            cookies_path=cookies_path,
            force_comment=True,
        )
    assert res_swallow["comment"]["ok"] is False
    assert res_swallow["comment"]["status"] == "hidden"
    v_hidden = repo.get_video(vid.id)
    assert v_hidden is not None
    assert v_hidden.timeline_comment_status == "hidden"
    assert v_hidden.timeline_comment_rpid == ""
    assert "吞评" in v_hidden.timeline_comment_error

    # 2) Simulate an existing record stuck at status='pinned' with dead rpid='111111111111'.
    #    Manual re-check (force_comment=True) detects missing rpid, reposts '222222222222', pins, and verifies!
    repo.update_video(vid.id, timeline_comment_status="pinned", timeline_comment_rpid="111111111111", timeline_comment_error="")
    live_pinned_rpid = ""
    post_events: list[str] = []

    def _mock_get_dynamic_public(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        if "/x/v2/reply/main" in str(url):
            top_upper = {"rpid_str": live_pinned_rpid} if live_pinned_rpid else None
            top_list = [top_upper] if top_upper else []
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={"code": 0, "data": {"cursor": {"all_count": len(top_list)}, "top": {"upper": top_upper}, "top_replies": top_list, "replies": []}},
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"code": 0, "data": {"aid": 556677, "cid": 889900, "duration": 1200, "state": 0}},
        )

    def _mock_post_recover(self: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal live_pinned_rpid
        post_events.append(url)
        req = httpx.Request("POST", url)
        if url.endswith("/reply/add"):
            return httpx.Response(200, request=req, json={"code": 0, "data": {"rpid_str": "222222222222", "reply": {"rpid": 222222222222}}})
        if url.endswith("/reply/top"):
            live_pinned_rpid = str((kwargs.get("data") or {}).get("rpid") or "")
            return httpx.Response(200, request=req, json={"code": 0, "message": "0"})
        return httpx.Response(400, request=req, json={"code": -1})

    with patch.object(httpx.Client, "get", _mock_get_dynamic_public), patch.object(
        httpx.Client, "post", _mock_post_recover
    ), patch("app.pipeline.bilibili_timeline.time.sleep", return_value=None):
        res_recover = dispatch_pending_timeline_for_video(
            repo=repo,
            video=repo.get_video(vid.id),  # type: ignore[arg-type]
            work_dir=work_dir,
            cookies_path=cookies_path,
            force_comment=True,
        )
        assert res_recover["comment"]["ok"] is True
        assert res_recover["comment"]["status"] == "pinned"
        assert res_recover["comment"]["rpid"] == "222222222222"
        assert any(u.endswith("/reply/add") for u in post_events)
        assert any(u.endswith("/reply/top") for u in post_events)
        v_rec = repo.get_video(vid.id)
        assert v_rec is not None
        assert v_rec.timeline_comment_status == "pinned"
        assert v_rec.timeline_comment_rpid == "222222222222"

        # 3) Subsequent re-check when comment IS publicly pinned makes zero POST calls (strict idempotency)
        post_events.clear()
        res_verify = dispatch_pending_timeline_for_video(
            repo=repo,
            video=v_rec,
            work_dir=work_dir,
            cookies_path=cookies_path,
            force_comment=True,
        )
        assert res_verify["comment"]["ok"] is True
        assert res_verify["comment"]["verified"] is True
        assert "核验通过" in res_verify["comment"]["message"]
        assert post_events == []


def test_api_routes_template_override_desc_placeholder_and_cleaner_protection(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    # 1) Save timeline settings without touching other settings; reject invalid URL
    bad = client.put("/api/settings", json={"values": {"timeline": {"custom_llm_base_url": "ftp://bad"}}})
    assert bad.status_code == 400

    ok_save = client.put(
        "/api/settings",
        json={
            "values": {
                "timeline": {
                    "enabled": True,
                    "enable_chapters": True,
                    "llm_provider_mode": "custom_openai",
                    "custom_llm_base_url": "https://api.example.com/v1",
                    "custom_llm_api_key": "sk-abc",
                    "custom_llm_model": "gemini-2.5-flash",
                }
            }
        },
    )
    assert ok_save.status_code == 200
    assert ok_save.json()["timeline"]["enabled"] is True
    assert ok_save.json()["timeline"]["enable_chapters"] is True

    sys_status = client.get("/api/system/status").json()
    assert sys_status["timeline"]["enabled"] is True
    assert sys_status["timeline"]["custom_llm_configured"] is True
    assert "custom_llm_api_key" not in sys_status["timeline"]

    # 2) Template override roundtrip
    tpl_resp = client.post(
        "/api/publish-templates",
        json={
            "name": "30问杂谈专属模板",
            "desc_template": "{summary}\n\n{timeline}\n\n原链接：{source_url}",
            "timeline_override": {"enabled": True, "default_mode": "qa_list", "enable_chapters": True},
        },
    )
    assert tpl_resp.status_code == 201
    assert tpl_resp.json()["timeline_override"]["default_mode"] == "qa_list"

    # `{timeline}` placeholder cleans up neatly when empty, and inserts when populated
    desc_empty = build_compliant_description(
        "简介",
        source_url="https://youtu.be/abc",
        author="A",
        published_at="2026-12-27",
        orig_title="Title",
        desc_template="{summary}\n\n{timeline}\n\n原链接：{source_url}",
        timeline_outline="",
    )
    assert "{timeline}" not in desc_empty
    assert "\n\n\n" not in desc_empty
    desc_full = build_compliant_description(
        "简介",
        source_url="https://youtu.be/abc",
        author="A",
        published_at="2026-12-27",
        orig_title="Title",
        desc_template="{summary}\n\n{timeline}\n\n原链接：{source_url}",
        timeline_outline="── 本期时间轴 ──\n00:00 开场",
    )
    assert "00:00 开场" in desc_full
    assert "https://youtu.be/abc" in desc_full

    # 3) Video timeline GET / generate / PUT + DiskCleaner archive protection
    repo: Repository = app.state.repo
    work_dir = cfg.videos_dir / "youtube_api_tl"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "final.srt").write_text(
        "1\n00:00:05,000 --> 00:00:10,000\n大家好\n\n2\n00:02:00,000 --> 00:02:10,000\n第一问开始\n",
        encoding="utf-8",
    )
    (work_dir / "output.mp4").write_bytes(b"0" * 2048)

    vid, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="api_tl",
        source_url="https://youtu.be/api_tl",
        vtuber_id=None,
        title_orig="API Timeline Test",
        duration_sec=600,
        status=VideoStatus.PENDING_REVIEW,
    )
    repo.update_video(vid.id, work_dir=str(work_dir))

    r_get0 = client.get(f"/api/videos/{vid.id}/timeline")
    assert r_get0.status_code == 200
    assert r_get0.json()["exists"] is False
    assert r_get0.json()["has_subtitles"] is True

    orig_post = httpx.Client.post

    def _mock_openai_post(self: httpx.Client, url: Any, **kwargs: Any) -> httpx.Response:
        if "api.example.com" not in str(url):
            return orig_post(self, url, **kwargs)
        return httpx.Response(
            200,
            request=httpx.Request("POST", str(url)),
            json={
                "model": "gemini-2.5-flash",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "resolved_mode": "qa_list",
                                    "detected_type": "杂谈问答",
                                    "items": [
                                        {"seg_id": 1, "label": "开场打招呼", "importance": 3},
                                        {"seg_id": 2, "label": "Q1 正式开始", "importance": 5},
                                    ],
                                    "chapters": [
                                        {"seg_id": 1, "title": "开场"},
                                        {"seg_id": 2, "title": "问答环节"},
                                    ],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
            },
        )

    with patch.object(httpx.Client, "post", _mock_openai_post):
        r_test_llm = client.post("/api/settings/timeline/test-llm", json={})
        assert r_test_llm.status_code == 200
        assert r_test_llm.json()["ok"] is True

        r_gen = client.post(f"/api/videos/{vid.id}/timeline/generate", json={"mode": "qa_list"})
    assert r_gen.status_code == 200
    gen_data = r_gen.json()
    assert gen_data["exists"] is True
    assert len(gen_data["summary"]["items"]) == 2
    assert len(gen_data["summary"]["chapters"]) == 2
    assert gen_data["comment_parts"]

    # Manual edit via PUT
    edited_items = gen_data["summary"]["items"]
    edited_items[1]["label"] = "Q1 手动精修标题"
    r_put = client.put(
        f"/api/videos/{vid.id}/timeline",
        json={"items": edited_items, "renormalize_chapters": True},
    )
    assert r_put.status_code == 200
    assert "Q1 手动精修标题" in r_put.json()["comment_parts"][0]

    # DiskCleaner deletes output.mp4 on uploaded video while preserving timeline_summary.json
    uploaded_vid = repo.update_video(vid.id, status=VideoStatus.UPLOADED, bvid="BV1xx411c7m9")
    assert uploaded_vid is not None
    DiskCleaner(repo, cfg.videos_dir).clean_video(
        uploaded_vid,
        delete_media=True,
        delete_archives=False,
        force=True,
    )
    assert not (work_dir / "output.mp4").is_file()
    assert (work_dir / "timeline_summary.json").is_file()

    # Manual publish-comment endpoint works end-to-end and returns pinned status
    _write_fake_bili_cookies(cfg.cookies_dir / "biliup_cookies.json")
    orig_get = httpx.Client.get

    def _mock_bili_get(self: httpx.Client, url: Any, **kwargs: Any) -> httpx.Response:
        if "api.bilibili.com" not in str(url):
            return orig_get(self, url, **kwargs)
        if "/x/v2/reply/main" in str(url):
            return httpx.Response(
                200,
                request=httpx.Request("GET", str(url)),
                json={
                    "code": 0,
                    "data": {
                        "cursor": {"all_count": 1},
                        "top": {"upper": {"rpid_str": "987654321098765432"}},
                        "top_replies": [{"rpid_str": "987654321098765432"}],
                        "replies": [],
                    },
                },
            )
        return httpx.Response(
            200,
            request=httpx.Request("GET", str(url)),
            json={"code": 0, "data": {"aid": 12345, "cid": 67890, "duration": 600, "state": 0}},
        )

    def _mock_bili_post(self: httpx.Client, url: Any, **kwargs: Any) -> httpx.Response:
        u = str(url)
        if "api.bilibili.com" not in u:
            return orig_post(self, url, **kwargs)
        req = httpx.Request("POST", u)
        if u.endswith("/reply/add"):
            return httpx.Response(200, request=req, json={"code": 0, "data": {"rpid_str": "987654321098765432"}})
        if u.endswith("/reply/top"):
            return httpx.Response(200, request=req, json={"code": 0, "message": "0"})
        return httpx.Response(400, request=req, json={"code": -1})

    with patch.object(httpx.Client, "get", _mock_bili_get), patch.object(
        httpx.Client, "post", _mock_bili_post
    ), patch("app.pipeline.bilibili_timeline.time.sleep", return_value=None):
        r_pub = client.post(f"/api/videos/{vid.id}/timeline/publish-comment")
    assert r_pub.status_code == 200
    assert r_pub.json()["ok"] is True
    assert r_pub.json()["timeline"]["publish_state"]["comment_status"] == "pinned"
    assert r_pub.json()["timeline"]["publish_state"]["comment_rpid"] == "987654321098765432"
