"""Windows standalone desktop launcher for Auto-Yaki.

Features:
- Windows single-instance Mutex lock (prevents duplicate instances & GPU OOM).
- Safe log redirection for PyInstaller `--windowed` mode where stdout/stderr are None.
- Embedded FastAPI Core Daemon on loopback `127.0.0.1`.
- Native Edge WebView2 window (`pywebview`) + system tray (`pystray`) so closing
  the window keeps background monitoring/rendering alive.
- Graceful fallback to system tray + default browser if WebView2 fails to initialize.
"""

from __future__ import annotations

import ctypes
import inspect
import json
import logging
import socket
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn
from PIL import Image, ImageDraw

# Ensure `backend/` is importable when launched from repo root
if not getattr(sys, "frozen", False):
    _REPO_ROOT = Path(__file__).resolve().parents[1]
    _BACKEND_DIR = _REPO_ROOT / "backend"
    if _BACKEND_DIR.is_dir() and str(_BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(_BACKEND_DIR))

from app.config import AppConfig  # noqa: E402
from app.main import create_app  # noqa: E402

_MUTEX_NAME = "Local\\AutoYakiStandaloneInstanceMutex_v1"
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5
_WINDOW_STATE_LOCK = threading.Lock()


def _runtime_port_file(data_dir: Path) -> Path:
    return data_dir / "runtime_port"


def _read_running_port(data_dir: Path, fallback: int = 18920) -> int:
    try:
        raw = _runtime_port_file(data_dir).read_text(encoding="utf-8").strip()
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    except (OSError, ValueError):
        pass
    return fallback


def _write_running_port(data_dir: Path, port: int) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        path = _runtime_port_file(data_dir)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(str(int(port)), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _clear_running_port(data_dir: Path) -> None:
    try:
        _runtime_port_file(data_dir).unlink(missing_ok=True)
    except OSError:
        pass


def setup_windowed_logging(logs_dir: Path) -> None:
    """Prevent crashes under PyInstaller `--windowed` where sys.stdout/stderr are None."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "desktop.log"
    stream = open(log_file, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")],
    )


def acquire_single_instance_mutex() -> int | None:
    """Acquire a Windows named mutex; returns handle or None if another instance exists."""
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    last_err = ctypes.get_last_error()
    if not handle:
        if last_err == _ERROR_ACCESS_DENIED:
            return None
        return 1
    if last_err == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None
    return int(handle)


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
    except Exception:  # noqa: BLE001
        pass


def _shutdown_backend(app: Any, server: uvicorn.Server, server_thread: threading.Thread) -> None:
    """Stop WS clients, uvicorn, scheduler, worker, upload threads, and Nonoka sidecars cleanly."""
    try:
        if hasattr(app.state, "events") and hasattr(app.state.events, "close"):
            app.state.events.close()
    except Exception:  # noqa: BLE001
        pass
    server.should_exit = True
    server_thread.join(timeout=8.0)
    # Hard idempotent safeguard in case uvicorn exited early or timed out before lifespan teardown
    for attr, method in (
        ("scheduler", "stop"),
        ("worker", "stop"),
        ("nonoka_sessions", "shutdown"),
    ):
        try:
            obj = getattr(app.state, attr, None)
            if obj is not None:
                getattr(obj, method)()
        except Exception:  # noqa: BLE001
            pass


def release_single_instance_mutex(handle: int | None) -> None:
    """Explicitly release the Windows Mutex before process exit so auto-update relaunch never collides."""
    if sys.platform != "win32" or not handle or handle == 1:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:  # noqa: BLE001
        pass


def pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def resolve_asset_path(name: str) -> Path | None:
    """Locate bundled desktop assets in frozen (`_MEIPASS`) or dev checkout."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / name)
    candidates.append(Path(__file__).resolve().parent / "assets" / name)
    for path in candidates:
        if path.is_file():
            return path
    return None


def create_tray_icon_image() -> Image.Image:
    icon_png = resolve_asset_path("app_icon.png")
    if icon_png is not None:
        try:
            with Image.open(icon_png) as im:
                return im.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        except OSError:
            pass
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=16, fill=(76, 87, 169, 255))
    draw.ellipse((20, 20, 44, 44), fill=(255, 255, 255, 255))
    return img


def apply_win32_dark_titlebar(window_title: str, dark: bool) -> bool:
    """Toggle Windows 10/11 native immersive dark titlebar (`DWMWA_USE_IMMERSIVE_DARK_MODE`)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        user32.FindWindowW.restype = ctypes.c_void_p
        hwnd = user32.FindWindowW(None, window_title)
        if not hwnd:
            return False
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # 20 = Win11/Win10 2004+, 19 = older Win10
            hr = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if hr == 0:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _load_window_state(state_path: Path) -> dict[str, Any]:
    defaults: dict[str, Any] = {"width": 1340, "height": 860, "x": None, "y": None, "dark_theme": False}
    if not state_path.is_file():
        return defaults
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
        w = int(raw.get("width") or 1340)
        h = int(raw.get("height") or 860)
        defaults["width"] = max(960, min(3840, w))
        defaults["height"] = max(640, min(2160, h))
        defaults["dark_theme"] = bool(raw.get("dark_theme", False))
        rx, ry = raw.get("x"), raw.get("y")
        if isinstance(rx, (int, float)) and isinstance(ry, (int, float)):
            ix, iy = int(rx), int(ry)
            # Guard against off-screen positions (e.g., after disconnecting a secondary monitor)
            vx, vy, vw, vh = 0, 0, 3840, 2160
            if sys.platform == "win32":
                try:
                    u32 = ctypes.windll.user32
                    vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
                    vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
                    vw = int(u32.GetSystemMetrics(78)) or 1920  # SM_CXVIRTUALSCREEN
                    vh = int(u32.GetSystemMetrics(79)) or 1080  # SM_CYVIRTUALSCREEN
                except Exception:  # noqa: BLE001
                    pass
            if vx - 80 <= ix <= vx + vw - 200 and vy - 20 <= iy <= vy + vh - 120:
                defaults["x"] = ix
                defaults["y"] = iy
    except Exception:  # noqa: BLE001
        pass
    return defaults


def _save_window_state(state_path: Path, patch: dict[str, Any]) -> None:
    with _WINDOW_STATE_LOCK:
        try:
            cur: dict[str, Any] = {}
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cur = loaded
            cur.update(patch)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_path.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(state_path)
        except Exception:  # noqa: BLE001
            pass


def apply_win32_window_icon(window_title: str, *, dark_titlebar: bool = False) -> None:
    """Apply multi-resolution app_icon.ico and initial dark/light titlebar to native Windows window."""
    if sys.platform != "win32":
        return
    ico_path = resolve_asset_path("app_icon.ico")
    user32 = ctypes.windll.user32
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    WM_SETICON = 0x0080
    ICON_SMALL = 0
    ICON_BIG = 1
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]

    small_icon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE) if ico_path else None
    big_icon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE) if ico_path else None

    for _ in range(60):
        hwnd = user32.FindWindowW(None, window_title)
        if hwnd:
            if small_icon:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small_icon)
            if big_icon:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big_icon)
            apply_win32_dark_titlebar(window_title, dark_titlebar)
            return
        time.sleep(0.1)


def main() -> int:
    default_cfg = AppConfig()
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        running_port = _read_running_port(default_cfg.data_dir, fallback=18920)
        webbrowser.open(f"http://127.0.0.1:{running_port}")
        return 0

    port = pick_port(18920)
    cfg = AppConfig(host="127.0.0.1", port=port)
    cfg.ensure_dirs()
    _write_running_port(cfg.data_dir, port)
    setup_windowed_logging(cfg.logs_dir)

    app = create_app(cfg, start_background=True)
    url = f"http://127.0.0.1:{port}"

    # log_config=None avoids uvicorn calling sys.stderr.isatty() in windowed mode;
    # timeout_graceful_shutdown ensures open /ws/events never blocks lifespan teardown.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=cfg.host,
            port=cfg.port,
            log_level="warning",
            log_config=None,
            timeout_graceful_shutdown=2,
        )
    )
    server_thread = threading.Thread(target=server.run, name="auto-yaki-http", daemon=True)
    server_thread.start()

    server_ready = False
    for _ in range(100):
        if not server_thread.is_alive():
            break
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                server_ready = True
                break
        time.sleep(0.1)

    if not server_ready:
        err_msg = (
            f"Auto-Yaki 本地后台服务未能在端口 {port} 启动成功，请查看日志文件：\n"
            f"{cfg.logs_dir / 'desktop.log'}"
        )
        logging.error(err_msg)
        _show_error_dialog("Auto-Yaki 启动失败", err_msg)
        _shutdown_backend(app, server, server_thread)
        _clear_running_port(cfg.data_dir)
        release_single_instance_mutex(mutex)
        return 1

    try:
        import webview  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        webview = None

    try:
        import pystray  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        pystray = None

    try:
        def _toggle_queue_pause(_icon=None, _item=None) -> None:
            try:
                if app.state.worker.snapshot().get("paused"):
                    app.state.worker.resume()
                else:
                    app.state.worker.pause()
            except Exception:  # noqa: BLE001
                pass

        def _trigger_tray_poll(_icon=None, _item=None) -> None:
            threading.Thread(
                target=lambda: app.state.scheduler.trigger_poll_now(skip_if_busy=True, source="tray"),
                name="tray-poll",
                daemon=True,
            ).start()

        def _queue_toggle_label(_item=None) -> str:
            try:
                return "恢复任务队列" if app.state.worker.snapshot().get("paused") else "暂停任务队列"
            except Exception:  # noqa: BLE001
                return "暂停/恢复队列"

        window_state_path = cfg.data_dir / "window_state.json"

        if webview is not None:
            tray_icon = None
            try:
                window_title = "Auto-Yaki · VTB 熟肉自动化工作台"
                win_state = _load_window_state(window_state_path)

                class _DesktopJsApi:
                    def set_theme(self, dark: bool) -> bool:
                        is_dark = bool(dark)
                        _save_window_state(window_state_path, {"dark_theme": is_dark})
                        return apply_win32_dark_titlebar(window_title, is_dark)

                win_kwargs: dict[str, Any] = {
                    "url": url,
                    "width": win_state["width"],
                    "height": win_state["height"],
                    "min_size": (960, 640),
                    "js_api": _DesktopJsApi(),
                }
                if win_state["x"] is not None and win_state["y"] is not None:
                    win_kwargs["x"] = win_state["x"]
                    win_kwargs["y"] = win_state["y"]

                window = webview.create_window(window_title, **win_kwargs)
                threading.Thread(
                    target=apply_win32_window_icon,
                    args=(window_title,),
                    kwargs={"dark_titlebar": bool(win_state.get("dark_theme"))},
                    daemon=True,
                ).start()
                should_quit = threading.Event()

                def _persist_geometry() -> None:
                    try:
                        w = int(getattr(window, "width", 0) or 0)
                        h = int(getattr(window, "height", 0) or 0)
                        x = getattr(window, "x", None)
                        y = getattr(window, "y", None)
                        if w >= 960 and h >= 640:
                            patch: dict[str, Any] = {"width": w, "height": h}
                            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                                patch["x"] = int(x)
                                patch["y"] = int(y)
                            _save_window_state(window_state_path, patch)
                    except Exception:  # noqa: BLE001
                        pass

                def _quit() -> None:
                    _persist_geometry()
                    should_quit.set()
                    if tray_icon is not None:
                        try:
                            tray_icon.stop()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        window.destroy()
                    except Exception:  # noqa: BLE001
                        pass

                if hasattr(app.state, "updater"):
                    app.state.updater.set_shutdown_callback(_quit)

                if pystray is not None:
                    def _show() -> None:
                        window.show()
                        try:
                            window.restore()
                        except Exception:  # noqa: BLE001
                            pass

                    def _open_browser() -> None:
                        webbrowser.open(url)

                    def _on_closing() -> bool:
                        _persist_geometry()
                        if should_quit.is_set():
                            return True
                        window.hide()
                        return False

                    window.events.closing += _on_closing
                    tray_icon = pystray.Icon(
                        "auto-yaki",
                        create_tray_icon_image(),
                        "Auto-Yaki (后台运行中)",
                        menu=pystray.Menu(
                            pystray.MenuItem("打开工作台", lambda _i, _m: _show(), default=True),
                            pystray.MenuItem("立即追更频道", _trigger_tray_poll),
                            pystray.MenuItem(_queue_toggle_label, _toggle_queue_pause),
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem("在浏览器打开", lambda _i, _m: _open_browser()),
                            pystray.MenuItem("安全退出", lambda _i, _m: _quit()),
                        ),
                    )
                    threading.Thread(target=tray_icon.run, daemon=True).start()
                else:
                    window.events.closing += lambda: (_persist_geometry(), True)[1]

                start_kwargs: dict[str, Any] = {"gui": "edgechromium"}
                try:
                    start_params = inspect.signature(webview.start).parameters
                    if "private_mode" in start_params:
                        start_kwargs["private_mode"] = False
                    if "storage_path" in start_params:
                        wv_dir = cfg.data_dir / "webview2"
                        wv_dir.mkdir(parents=True, exist_ok=True)
                        start_kwargs["storage_path"] = str(wv_dir)
                except (TypeError, ValueError, OSError):
                    pass
                webview.start(**start_kwargs)
                _shutdown_backend(app, server, server_thread)
                return 0
            except Exception:  # noqa: BLE001
                if tray_icon is not None:
                    try:
                        tray_icon.stop()
                    except Exception:  # noqa: BLE001
                        pass
                logging.error("WebView2 failed, falling back to browser + tray:\n%s", traceback.format_exc())

        webbrowser.open(url)
        if pystray is not None:
            stop_flag = threading.Event()

            def _quit_tray(icon, _item=None) -> None:
                stop_flag.set()
                try:
                    icon.stop()
                except Exception:  # noqa: BLE001
                    pass

            icon = pystray.Icon(
                "auto-yaki",
                create_tray_icon_image(),
                f"Auto-Yaki ({url})",
                menu=pystray.Menu(
                    pystray.MenuItem("打开工作台", lambda _i, _m: webbrowser.open(url), default=True),
                    pystray.MenuItem("立即追更频道", _trigger_tray_poll),
                    pystray.MenuItem(_queue_toggle_label, _toggle_queue_pause),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("安全退出", _quit_tray),
                ),
            )
            if hasattr(app.state, "updater"):
                app.state.updater.set_shutdown_callback(lambda: _quit_tray(icon))
            icon.run()
            _shutdown_backend(app, server, server_thread)
            return 0

        if hasattr(app.state, "updater"):
            app.state.updater.set_shutdown_callback(lambda: setattr(server, "should_exit", True))
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        _shutdown_backend(app, server, server_thread)
        return 0
    finally:
        _clear_running_port(cfg.data_dir)
        release_single_instance_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
