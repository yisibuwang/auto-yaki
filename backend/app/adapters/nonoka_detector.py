"""External Nonoka Sub X installation detector and runtime gatekeeper.

Strictly decoupled: Auto-Yaki ships zero Nonoka Sub X code or models. It only
probes the user's independently installed Nonoka Sub X data directory (or an
explicitly configured path) and blocks AI features if unavailable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import psutil

from ..db.models import NonokaStatus
from ..system.process import hidden_subprocess_kwargs
from .base import EngineDetectionResult

_PROBE_CACHE: dict[tuple[str, float], bool] = {}

_PROBE_CODE = (
    "import sys; sys.version_info[:2] == (3, 12) or sys.exit(1); "
    "import httpx, pydantic"
)

_NONOKA_DESKTOP_PROCESS_NAMES = {
    "nonoka-x.exe",
    "nonoka x.exe",
    "nonoka sub x.exe",
    "nonoka-sub-x.exe",
    "nonoka.exe",
}
_NONOKA_DESKTOP_PREFIXES = (
    "nonoka-sub-x",
    "nonoka-x",
    "nonoka x",
    "nonoka sub x",
)


def is_nonoka_desktop_process_name(name: str, extra_exe_name: str = "") -> bool:
    """Match exact names, user-configured exe name, and versioned portable Nonoka Sub X binaries."""
    low = (name or "").strip().lower()
    if not low or not low.endswith(".exe"):
        return False
    if any(bad in low for bad in ("autoyaki", "auto-yaki", "python")):
        return False
    if low in _NONOKA_DESKTOP_PROCESS_NAMES:
        return True
    extra = Path(extra_exe_name).name.strip().lower() if extra_exe_name else ""
    if extra and extra.endswith(".exe") and low == extra:
        return True
    return any(low.startswith(pfx) for pfx in _NONOKA_DESKTOP_PREFIXES)


def default_nonoka_data_dir() -> Path | None:
    """Resolve the default Nonoka X data directory per upstream runtime.go."""
    env_dir = os.environ.get("NONOKA_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "Nonoka X"
        return None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Nonoka X"
    return Path.home() / ".local" / "share" / "Nonoka X"


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def resolve_runtime_dir(data_dir: Path) -> Path:
    """Read `<data_dir>/storage.json` for relocated runtimeDir, else `<data_dir>/runtime`."""
    storage_file = data_dir / "storage.json"
    if _safe_is_file(storage_file):
        try:
            payload = json.loads(storage_file.read_text(encoding="utf-8"))
            recorded = str(payload.get("runtimeDir") or "").strip()
            if recorded and Path(recorded).is_absolute():
                return Path(recorded)
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return data_dir / "runtime"


def find_latest_app_resources(data_dir: Path) -> Path | None:
    """Locate `<data_dir>/app-resources/<version>/nonoka_x` extracted by official desktop."""
    base = data_dir / "app-resources"
    if not _safe_is_dir(base):
        return None
    candidates: list[tuple[float, Path]] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return None
    for child in entries:
        if not _safe_is_dir(child):
            continue
        if child.name.endswith((".retired", ".unpack")):
            continue
        root = child / "nonoka_x"
        script = root / "scripts" / "run_local_sidecar.py"
        if _safe_is_file(script):
            try:
                mtime = script.stat().st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((mtime, root))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def find_bootstrap_python(data_dir: Path, extra_python: str = "") -> Path | None:
    """Resolve Nonoka's managed bootstrap Python 3.12 (or explicit override)."""
    candidates: list[Path] = []
    for raw in (extra_python, os.environ.get("NONOKA_PYTHON", "").strip()):
        if raw:
            candidates.append(Path(raw).expanduser())
    if sys.platform == "win32":
        candidates.append(data_dir / "bootstrap" / "launcher" / "Scripts" / "python.exe")
    else:
        candidates.append(data_dir / "bootstrap" / "launcher" / "bin" / "python3")

    for candidate in candidates:
        if _safe_is_file(candidate):
            return candidate
    return None


def probe_python_interpreter(python_path: Path, timeout_sec: float = 10.0) -> bool:
    """Verify the interpreter is Python 3.12 with httpx and pydantic (cached by mtime)."""
    try:
        mtime = python_path.stat().st_mtime
    except OSError:
        return False
    cache_key = (str(python_path), mtime)
    if cache_key in _PROBE_CACHE:
        return _PROBE_CACHE[cache_key]
    try:
        completed = subprocess.run(
            [str(python_path), "-c", _PROBE_CODE],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        ok = completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if ok:
        _PROBE_CACHE[cache_key] = True
    return ok


def list_nonoka_desktop_processes(desktop_exe: str = "") -> list[psutil.Process]:
    """Return active Nonoka Sub X GUI desktop processes."""
    matches: list[psutil.Process] = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            name = str(proc.info.get("name") or "")
            if is_nonoka_desktop_process_name(name, extra_exe_name=desktop_exe):
                matches.append(proc)
    except (psutil.Error, OSError):
        return matches
    return matches


def is_nonoka_desktop_running(desktop_exe: str = "") -> bool:
    """Check if the Nonoka Sub X GUI desktop executable is currently active."""
    return bool(list_nonoka_desktop_processes(desktop_exe=desktop_exe))


class NonokaDetector:
    """Detects an independently installed Nonoka Sub X environment."""

    def __init__(
        self,
        *,
        data_dir_override: str | Path | None = None,
        source_dir_override: str | Path | None = None,
        python_override: str | Path | None = None,
        desktop_exe_override: str | None = None,
        skip_process_check: bool = False,
        skip_python_probe: bool = False,
    ) -> None:
        self.data_dir_override = Path(data_dir_override).expanduser() if data_dir_override else None
        self.source_dir_override = Path(source_dir_override).expanduser() if source_dir_override else None
        self.python_override = str(python_override) if python_override else ""
        self.desktop_exe_override = str(desktop_exe_override or "")
        self.skip_process_check = skip_process_check
        self.skip_python_probe = skip_python_probe

    def detect(self) -> EngineDetectionResult:
        data_dir = self.data_dir_override or default_nonoka_data_dir()
        if data_dir is None or (not _safe_exists(data_dir) and not self.source_dir_override):
            return EngineDetectionResult(
                status=NonokaStatus.NOT_INSTALLED,
                message=(
                    "未检测到 Nonoka Sub X。请先独立安装官方 Nonoka Sub X 并至少启动一次，"
                    "或在设置中手动指定 Nonoka 数据目录。"
                ),
                data_dir=str(data_dir) if data_dir else "",
            )

        install_dir = resolve_runtime_dir(data_dir)

        # Locate sidecar script & engines dir: either extracted official app-resources
        # or an explicit source checkout directory configured by the user.
        resource_root: Path | None = None
        if self.source_dir_override and _safe_is_file(self.source_dir_override / "scripts" / "run_local_sidecar.py"):
            resource_root = self.source_dir_override.resolve()
        else:
            resource_root = find_latest_app_resources(data_dir)

        if resource_root is None:
            return EngineDetectionResult(
                status=NonokaStatus.NOT_INSTALLED,
                message=(
                    "检测到 Nonoka 数据目录，但未找到已释放的引擎脚本（app-resources）。"
                    "请先启动一次 Nonoka Sub X 完成初始化，或检查安装路径。"
                ),
                data_dir=str(data_dir),
                install_dir=str(install_dir),
            )

        sidecar_script = resource_root / "scripts" / "run_local_sidecar.py"
        engines_dir = resource_root / "engines"
        if not _safe_is_dir(engines_dir):
            engines_dir_str = ""
        else:
            engines_dir_str = str(engines_dir)

        python_path = find_bootstrap_python(data_dir, self.python_override)
        if python_path is None:
            return EngineDetectionResult(
                status=NonokaStatus.RUNTIME_INCOMPLETE,
                message=(
                    "已检测到 Nonoka Sub X，但尚未完成私有 Python 3.12 启动环境初始化。"
                    "请先打开 Nonoka Sub X 并在「运行环境」页面完成初始化。"
                ),
                data_dir=str(data_dir),
                install_dir=str(install_dir),
                sidecar_script=str(sidecar_script),
                engines_dir=engines_dir_str,
            )

        if not self.skip_python_probe and not probe_python_interpreter(python_path):
            return EngineDetectionResult(
                status=NonokaStatus.RUNTIME_INCOMPLETE,
                message=(
                    f"Nonoka Python 解释器校验失败（需 Python 3.12 且包含 httpx/pydantic）：{python_path}"
                ),
                data_dir=str(data_dir),
                install_dir=str(install_dir),
                python_path=str(python_path),
                sidecar_script=str(sidecar_script),
                engines_dir=engines_dir_str,
            )

        desktop_running = (
            False
            if self.skip_process_check
            else is_nonoka_desktop_running(desktop_exe=self.desktop_exe_override)
        )
        details: dict[str, Any] = {
            "has_storage_json": _safe_is_file(data_dir / "storage.json"),
            "has_runtime_layers": _safe_is_dir(install_dir / "layers"),
            "has_engines_dir": bool(engines_dir_str),
        }

        if desktop_running:
            return EngineDetectionResult(
                status=NonokaStatus.CONFLICT_DESKTOP_RUNNING,
                message="检测到 Nonoka Sub X 桌面端正在运行。为防止显卡资源冲突，AI 队列已自动暂停等待。",
                data_dir=str(data_dir),
                install_dir=str(install_dir),
                python_path=str(python_path),
                sidecar_script=str(sidecar_script),
                engines_dir=engines_dir_str,
                desktop_running=True,
                details=details,
            )

        return EngineDetectionResult(
            status=NonokaStatus.READY,
            message="Nonoka Sub X 外部引擎已就绪。",
            data_dir=str(data_dir),
            install_dir=str(install_dir),
            python_path=str(python_path),
            sidecar_script=str(sidecar_script),
            engines_dir=engines_dir_str,
            desktop_running=False,
            details=details,
        )
