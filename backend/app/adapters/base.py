"""Abstract subtitle engine adapter interfaces."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field

from ..db.models import NonokaStatus


class EngineDetectionResult(BaseModel):
    """Health and installation state of the external subtitle engine."""

    status: NonokaStatus
    message: str
    data_dir: str = ""
    install_dir: str = ""
    python_path: str = ""
    sidecar_script: str = ""
    engines_dir: str = ""
    desktop_running: bool = False
    details: dict[str, Any] = Field(default_factory=dict)

    @property
    def can_run_ai(self) -> bool:
        return self.status == NonokaStatus.READY


class SubtitleTaskRequest(BaseModel):
    """Normalized request handed to any external subtitle engine adapter."""

    media_path: Path
    video_id: str
    title: str = ""
    duration_sec: float = 0.0
    fingerprint: str = ""
    target: str = "final-srt"
    language: str = "ja"
    device: str = "cuda"
    gpu_tier: str = "auto"
    separate: bool = True
    diarization: str = "acoustics"
    diarization_max_speakers: int | None = None
    projection: str = "document"
    knowledge: str = "read"
    knowledge_subjects: list[str | dict[str, Any]] = Field(default_factory=list)
    transcription_engine: str | None = None
    llm_model: str = ""
    correction_media: str = "audio"  # text | audio | video
    correction_retrieval: str = "none"  # none | local | native
    correction_difficulty: str = "intermediate"  # quality | intermediate | efficiency
    correction_fast: str = "auto"  # auto | off
    correction_extra_style: str = ""
    correction_extra_info: str = ""
    cleanup_intermediate: bool = False


class SubtitleEngineAdapter(ABC):
    """Boundary separating Auto-Yaki from any external subtitle engine."""

    @abstractmethod
    def detect(self) -> EngineDetectionResult:
        """Check whether the external engine is installed and ready."""

    @abstractmethod
    def start_session(self) -> dict[str, Any]:
        """Start the engine session and return capabilities."""

    @abstractmethod
    def stop_session(self) -> None:
        """Stop the engine session and release resources."""

    @abstractmethod
    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        """Submit an asynchronous transcription/translation task."""

    def resume_task(self, task_id: str) -> dict[str, Any]:
        """Resume an interrupted task in-place reusing cached cloud ASR & LLM checkpoints."""
        raise NotImplementedError("This subtitle engine adapter does not support task resume")

    def retry_task(self, task_id: str) -> dict[str, Any]:
        """Retry a failed or cancelled task in-place reusing cached cloud ASR & LLM checkpoints."""
        raise NotImplementedError("This subtitle engine adapter does not support task retry")

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Request cancellation of a running task on the external engine."""
        raise NotImplementedError("This subtitle engine adapter does not support task cancel")

    def list_tasks(self, limit: int = 100) -> dict[str, Any]:
        """List recent tasks managed by the external engine."""
        return {"tasks": []}

    @abstractmethod
    def get_task_status(self, task_id: str) -> dict[str, Any]:
        """Fetch current task status snapshot."""

    @abstractmethod
    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        """Fetch incremental task events after cursor."""

    @abstractmethod
    def get_document(self, video_id: str) -> dict[str, Any]:
        """Read the projected subtitle document (subtitles, tracks, styles)."""

    @abstractmethod
    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        """Save an updated subtitle document with optimistic rev lock."""

    @abstractmethod
    def llm_complete(
        self,
        *,
        role: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Invoke the engine's routed LLM endpoint."""
