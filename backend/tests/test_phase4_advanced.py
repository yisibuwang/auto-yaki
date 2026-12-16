"""Phase 4 tests: WeSpeaker voiceprint matching, collab track coloring, crash recovery, and autostart."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.adapters.base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from app.config import AppConfig
from app.db.models import NonokaStatus, VideoStatus, VtuberCreate
from app.main import create_app
from app.pipeline.voiceprint import (
    EMBEDDING_DIM,
    VoiceprintEntry,
    cosine_similarity,
    match_tracks_to_vtubers,
    pack_embedding,
    unpack_embedding,
)
from app.system.autostart import AutostartManager
from app.worker.recovery import recover_interrupted_tasks
from app.worker.runner import EventHub, SerialWorker


def _basis_vec(index: int, dim: int = EMBEDDING_DIM) -> list[float]:
    v = [0.0] * dim
    v[index] = 1.0
    return v


def test_embedding_pack_unpack_and_cosine_matching() -> None:
    v1 = _basis_vec(0)
    v2 = _basis_vec(1)
    blob = pack_embedding(v1)
    assert len(blob) == EMBEDDING_DIM * 4
    assert unpack_embedding(blob) == v1
    assert cosine_similarity(v1, v1) == 1.0
    assert cosine_similarity(v1, v2) == 0.0

    bank = [
        VoiceprintEntry(vtuber_id=10, vtuber_name="星街测试", primary_color="#38BDF8", embedding=v1),
        VoiceprintEntry(vtuber_id=20, vtuber_name="樱巫女测试", primary_color="#FF7EB6", embedding=v2),
    ]
    # Almost aligned with v2 + mentioned in stream title
    mixed = [0.2 if i == 0 else (0.98 if i == 1 else 0.0) for i in range(EMBEDDING_DIM)]
    matches = match_tracks_to_vtubers(
        track_embeddings={"diar1": mixed},
        track_sample_lines={"diar1": ["にゃっはろー！"]},
        voiceprint_bank=bank,
        mentioned_text="miComet 联动歌回 樱巫女测试",
    )
    assert matches["diar1"].vtuber_id == 20
    assert matches["diar1"].vtuber_name == "樱巫女测试"
    assert matches["diar1"].primary_color == "#FF7EB6"
    assert matches["diar1"].method == "voiceprint"


class _BorderlineLLMAdapter(SubtitleEngineAdapter):
    def detect(self) -> EngineDetectionResult:
        return EngineDetectionResult(status=NonokaStatus.READY, message="ok")

    def start_session(self) -> dict[str, Any]:
        return {}

    def stop_session(self) -> None:
        return None

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        return {}

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        return {}

    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        return {}

    def get_document(self, video_id: str) -> dict[str, Any]:
        return {}

    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        return document

    def llm_complete(self, *, role: str, messages: list[dict[str, str]], max_tokens: int = 2048, temperature: float | None = None) -> dict[str, Any]:
        return {"content": json.dumps({"vtuber_id": 20})}


def test_voiceprint_borderline_llm_fallback() -> None:
    bank = [
        VoiceprintEntry(vtuber_id=10, vtuber_name="主机A", primary_color="#38BDF8", embedding=_basis_vec(0)),
        VoiceprintEntry(vtuber_id=20, vtuber_name="嘉宾B", primary_color="#A78BFA", embedding=_basis_vec(1)),
    ]
    # Cosine similarity ~0.50 with嘉宾B -> triggers borderline LLM fallback
    ambiguous = [0.5 if i == 1 else (0.866 if i == 2 else 0.0) for i in range(EMBEDDING_DIM)]
    matches = match_tracks_to_vtubers(
        track_embeddings={"diar1": ambiguous},
        track_sample_lines={"diar1": ["这是嘉宾B的专属口癖"]},
        voiceprint_bank=bank,
        adapter=_BorderlineLLMAdapter(),
    )
    assert matches["diar1"].vtuber_id == 20
    assert matches["diar1"].method == "llm_fallback"


def test_serial_worker_uses_voiceprint_bank_during_colorize(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo
    events = EventHub()

    host_vtb = repo.create_vtuber(
        VtuberCreate(
            name="主机VTB",
            channel_id="UC_HOST",
            channel_url="https://www.youtube.com/channel/UC_HOST",
            primary_color="#38BDF8",
        )
    )
    guest_vtb = repo.create_vtuber(
        VtuberCreate(
            name="联动嘉宾VTB",
            channel_id="UC_GUEST",
            channel_url="https://www.youtube.com/channel/UC_GUEST",
            primary_color="#A78BFA",
        )
    )
    repo.create_voiceprint(vtuber_id=host_vtb.id, sample_path="host.wav", embedding_blob=pack_embedding(_basis_vec(0)))
    repo.create_voiceprint(vtuber_id=guest_vtb.id, sample_path="guest.wav", embedding_blob=pack_embedding(_basis_vec(1)))

    wdir = cfg.videos_dir / "youtube_collab1"
    wdir.mkdir(parents=True)
    (wdir / "source.mp4").write_bytes(b"fake-media")
    (wdir / "source.info.json").write_text(json.dumps({"title": "联动杂谈 联动嘉宾VTB"}), encoding="utf-8")
    (wdir / "nonoka_document.json").write_text(
        json.dumps(
            {
                "rev": 1,
                "subtitles": [{"t0": 0.0, "t1": 3.0, "ja": "ホストです", "zh": "我是主台"}],
                "track_meta": {"name": "说话人 s0", "ja": {"hidden": False, "style": "origin"}, "zh": {"hidden": False, "style": "cn"}},
                "tracks": [
                    {
                        "id": "diar1",
                        "name": "说话人 s1",
                        "ja": {"hidden": False, "style": "origin"},
                        "zh": {"hidden": False, "style": "cn"},
                        "segs": [{"t0": 3.5, "t1": 7.0, "ja": "ゲストだよ", "zh": "我是嘉宾"}],
                    }
                ],
                "styles": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rec, _ = repo.upsert_discovered_video(
        platform="youtube",
        video_id="collab1",
        source_url="https://www.youtube.com/watch?v=collab1",
        vtuber_id=host_vtb.id,
        title_orig="联动杂谈",
        status=VideoStatus.COLORING_ASS,
    )
    repo.update_video(rec.id, work_dir=str(wdir))

    worker = SerialWorker(
        cfg,
        repo,
        events,
        adapter_factory=lambda: _BorderlineLLMAdapter(),
        embedding_extractor=lambda _p, _t0, _dur: _basis_vec(1),
    )
    assert worker.run_once() is True
    assert repo.get_video(rec.id).status == VideoStatus.RENDERING
    ass_text = (wdir / "final.ass").read_text(encoding="utf-8-sig")
    assert "Spk_diar1_CN,联动嘉宾VTB" in ass_text
    assert "&H00FA8BA7" in ass_text  # #A78BFA -> ASS BGR


def test_crash_recovery_resets_stranded_states(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    repo = app.state.repo

    v_dl, _ = repo.upsert_discovered_video(
        platform="youtube", video_id="dl1", source_url="https://youtu.be/dl1", vtuber_id=None, status=VideoStatus.DOWNLOADING
    )
    v_ai, _ = repo.upsert_discovered_video(
        platform="youtube", video_id="ai1", source_url="https://youtu.be/ai1", vtuber_id=None, status=VideoStatus.PROCESSING_AI
    )
    v_up, _ = repo.upsert_discovered_video(
        platform="youtube", video_id="up1", source_url="https://youtu.be/up1", vtuber_id=None, status=VideoStatus.UPLOADING
    )
    run = repo.create_task_run(v_ai.id, "ai")

    recovered = recover_interrupted_tasks(repo)
    assert recovered["DOWNLOADING->QUEUED_DOWNLOAD"] == 1
    assert recovered["PROCESSING_AI->QUEUED_AI"] == 1
    assert recovered["UPLOADING->PENDING_REVIEW"] == 1
    assert recovered["interrupted_runs"] == 1
    assert repo.get_video(v_dl.id).status == VideoStatus.QUEUED_DOWNLOAD
    assert repo.get_video(v_ai.id).status == VideoStatus.QUEUED_AI
    assert repo.get_video(v_up.id).status == VideoStatus.PENDING_REVIEW
    assert repo.list_task_runs(v_ai.id)[0].status == "interrupted"
    assert run.id >= 1


class _MemoryRegistry:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_value(self, name: str) -> str | None:
        return self.store.get(name)

    def set_value(self, name: str, value: str) -> None:
        self.store[name] = value

    def delete_value(self, name: str) -> None:
        self.store.pop(name, None)


def test_voiceprint_api_and_autostart_manager(tmp_path: Path) -> None:
    mgr = AutostartManager(backend=_MemoryRegistry())
    assert mgr.supported is True
    assert mgr.is_enabled() is False
    assert mgr.set_enabled(True, command='"C:\\AutoYaki.exe"') is True
    assert mgr.is_enabled() is True
    assert mgr.set_enabled(False) is False
    assert mgr.is_enabled() is False

    cfg = AppConfig(data_dir=tmp_path / "data")
    app = create_app(cfg, start_background=False)
    client = TestClient(app)

    vtb = client.post(
        "/api/vtubers",
        json={"name": "声纹测试", "channel_id": "UC_VP1", "channel_url": "https://youtube.com/channel/UC_VP1"},
    ).json()

    enrolled = client.post(
        f"/api/vtubers/{vtb['id']}/voiceprints",
        json={
            "filename": "clip.wav",
            "content_base64": base64.b64encode(b"RIFFfakewav").decode("ascii"),
            "precomputed_embedding": _basis_vec(3),
        },
    )
    assert enrolled.status_code == 201
    vp_id = enrolled.json()["id"]
    assert enrolled.json()["dim"] == EMBEDDING_DIM

    listed = client.get(f"/api/vtubers/{vtb['id']}/voiceprints")
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    deleted = client.delete(f"/api/voiceprints/{vp_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
