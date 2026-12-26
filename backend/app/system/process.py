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


def _kill_pid_windows_taskkill(pid: int, timeout_sec: float = 3.0) -> None:
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(1.0, float(timeout_sec)),
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def terminate_process_tree(proc: subprocess.Popen[Any], *, timeout_sec: float = 3.0) -> None:
    """Terminate a subprocess and all of its descendants cleanly across Windows and POSIX."""
    # Avoid PID reuse hazards when the process has already been reaped
    if proc.poll() is not None:
        return
    pid = getattr(proc, "pid", None)
    if not pid:
        try:
            proc.terminate()
        except OSError:
            pass
        return

    try:
        import psutil
    except ImportError:
        if sys.platform == "win32":
            _kill_pid_windows_taskkill(int(pid), timeout_sec=timeout_sec)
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
        if sys.platform == "win32":
            _kill_pid_windows_taskkill(int(pid), timeout_sec=timeout_sec)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return

    # On Windows, suspend parent before snapshotting children so it cannot spawn orphan grandchildren mid-kill
    if sys.platform == "win32":
        try:
            parent.suspend()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass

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
            _gone2, still_alive = psutil.wait_procs(alive, timeout=1.0)
            if still_alive:
                _kill_pid_windows_taskkill(int(pid), timeout_sec=2.0)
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


def run_subprocess_tree(
    cmd: list[str],
    *,
    timeout: float | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    encoding: str = "utf-8",
    errors: str = "replace",
    extra_kwargs: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess with full process-tree termination on timeout (prevents Windows pipe hangs)."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": encoding,
        "errors": errors,
        "cwd": cwd,
        "env": env,
        **hidden_subprocess_kwargs(),
    }
    if extra_kwargs:
        kwargs.update(extra_kwargs)

    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout or "", stderr or "")
    except subprocess.TimeoutExpired as exc:
        terminate_process_tree(proc, timeout_sec=3.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
        raise exc
    except BaseException:
        terminate_process_tree(proc, timeout_sec=2.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        raise
