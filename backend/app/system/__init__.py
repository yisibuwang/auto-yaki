"""Operating-system level helpers (Windows autostart & hidden subprocesses)."""

from .autostart import AutostartManager
from .process import hidden_subprocess_kwargs

__all__ = ["AutostartManager", "hidden_subprocess_kwargs"]
