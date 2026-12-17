"""External subtitle engine adapters (Nonoka Sub X & standalone FineSub CLI)."""

from .base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from .finesub_adapter import FinesubDetector, FinesubExternalAdapter, parse_srt_to_edit_document
from .nonoka_detector import NonokaDetector
from .nonoka_library import (
    compute_nonoka_fingerprint,
    find_nonoka_desktop_exe,
    generate_nonoka_media_id,
    is_valid_nonoka_media_id,
    launch_nonoka_desktop,
    register_in_nonoka_library,
)
from .nonoka_sidecar import (
    ManagedNonokaAdapter,
    NonokaExternalAdapter,
    NonokaSessionManager,
    NonokaSidecarError,
)

__all__ = [
    "EngineDetectionResult",
    "FinesubDetector",
    "FinesubExternalAdapter",
    "ManagedNonokaAdapter",
    "NonokaDetector",
    "NonokaExternalAdapter",
    "NonokaSessionManager",
    "NonokaSidecarError",
    "SubtitleEngineAdapter",
    "SubtitleTaskRequest",
    "compute_nonoka_fingerprint",
    "find_nonoka_desktop_exe",
    "generate_nonoka_media_id",
    "is_valid_nonoka_media_id",
    "launch_nonoka_desktop",
    "parse_srt_to_edit_document",
    "register_in_nonoka_library",
]
