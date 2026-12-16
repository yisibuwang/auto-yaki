"""External subtitle engine adapters."""

from .base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from .nonoka_detector import NonokaDetector
from .nonoka_sidecar import NonokaExternalAdapter, NonokaSidecarError

__all__ = [
    "EngineDetectionResult",
    "NonokaDetector",
    "NonokaExternalAdapter",
    "NonokaSidecarError",
    "SubtitleEngineAdapter",
    "SubtitleTaskRequest",
]
