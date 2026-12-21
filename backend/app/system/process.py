"""Cross-platform subprocess helpers to suppress console windows on Windows GUI builds."""

from __future__ import annotations

import subprocess
import sys
from typing import Any, Iterable


def hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return Windows flags (`CREATE_NO_WINDOW` + `SW_HIDE`) to prevent black console flashes."""
    if sys.platform != "win32":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": startupinfo,
    }


def _dedup_procs(procs: Iterable[Any]) -> list[Any]:
    seen: set[int] = set()
    result: list[Any] = []
    for proc in procs:
        pid = getattr(proc, "pid", None)
        if pid is None or pid in seen:
            continue
        seen.add(int(pid))
        result.append(proc)
    return result


def terminate_process_tree(proc: subprocess.Popen[Any], *, timeout_sec: float = 3.0) -> None:
    """Terminate a subprocess and all of its descendants cleanly across Windows and POSIX."""
    pid = getattr(proc, "pid", None)
    if not pid:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return

    try:
        import psutil
    except ImportError:
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=max(1.0, float(timeout_sec)),
                    check=False,
                    **hidden_subprocess_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                pass
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=max(0.2, float(timeout_sec)))
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            except OSError:
                pass
        return

    try:
        parent = psutil.Process(int(pid))
    except psutil.NoSuchProcess:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return
    except psutil.AccessDenied:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return

    try:
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        children = []

    if sys.platform == "win32":
        for child in reversed(children):
            try:
                child.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
        if children:
            psutil.wait_procs(children, timeout=min(0.4, max(0.1, float(timeout_sec))))
        try:
            more_children = parent.children(recursive=True) if parent.is_running() else []
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            more_children = []
        targets = _dedup_procs([*children, *more_children, parent])
        for target in _dedup_procs([*reversed(more_children), parent]):
            try:
                target.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
        _gone, alive = psutil.wait_procs(targets, timeout=max(0.2, float(timeout_sec)))
        for target in alive:
            try:
                target.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
        if alive:
            psutil.wait_procs(alive, timeout=1.0)
        return

    targets = _dedup_procs([*reversed(children), parent])
    for target in targets:
        try:
            target.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    _gone, alive = psutil.wait_procs(targets, timeout=max(0.2, float(timeout_sec)))
    for target in alive:
        try:
            target.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    if alive:
        psutil.wait_procs(alive, timeout=1.0)
