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
import logging
import socket
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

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

_MUTEX_NAME = "Global\\AutoYakiStandaloneInstanceMutex_v1"
_ERROR_ALREADY_EXISTS = 183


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
    if not handle:
        return 1
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None
    return int(handle)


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


def apply_win32_window_icon(window_title: str) -> None:
    """Apply multi-resolution app_icon.ico to the native Windows title bar & taskbar."""
    if sys.platform != "win32":
        return
    ico_path = resolve_asset_path("app_icon.ico")
    if ico_path is None:
        return
    user32 = ctypes.windll.user32
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    WM_SETICON = 0x0080
    ICON_SMALL = 0
    ICON_BIG = 1
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]

    small_icon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
    big_icon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
    if not small_icon and not big_icon:
        return

    for _ in range(60):
        hwnd = user32.FindWindowW(None, window_title)
        if hwnd:
            if small_icon:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small_icon)
            if big_icon:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big_icon)
            return
        time.sleep(0.1)


def main() -> int:
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        webbrowser.open("http://127.0.0.1:18920")
        return 0

    port = pick_port(18920)
    cfg = AppConfig(host="127.0.0.1", port=port)
    cfg.ensure_dirs()
    setup_windowed_logging(cfg.logs_dir)

    app = create_app(cfg, start_background=True)
    url = f"http://127.0.0.1:{port}"

    # log_config=None avoids uvicorn calling sys.stderr.isatty() in windowed mode
    server = uvicorn.Server(
        uvicorn.Config(app, host=cfg.host, port=cfg.port, log_level="warning", log_config=None)
    )
    server_thread = threading.Thread(target=server.run, name="auto-yaki-http", daemon=True)
    server_thread.start()

    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)

    try:
        import webview  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        webview = None

    try:
        import pystray  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        pystray = None

    try:
        if webview is not None:
            tray_icon = None
            try:
                window_title = "Auto-Yaki · VTB 熟肉自动化工作台"
                window = webview.create_window(
                    window_title,
                    url=url,
                    width=1340,
                    height=860,
                    min_size=(960, 640),
                )
                threading.Thread(
                    target=apply_win32_window_icon,
                    args=(window_title,),
                    daemon=True,
                ).start()
                should_quit = threading.Event()

                def _quit() -> None:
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

                    def _open_browser() -> None:
                        webbrowser.open(url)

                    def _on_closing() -> bool:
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
                            pystray.MenuItem("在浏览器打开", lambda _i, _m: _open_browser()),
                            pystray.MenuItem("安全退出", lambda _i, _m: _quit()),
                        ),
                    )
                    threading.Thread(target=tray_icon.run, daemon=True).start()

                webview.start(gui="edgechromium")
                server.should_exit = True
                server_thread.join(timeout=5.0)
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
                    pystray.MenuItem("安全退出", _quit_tray),
                ),
            )
            if hasattr(app.state, "updater"):
                app.state.updater.set_shutdown_callback(lambda: _quit_tray(icon))
            icon.run()
            server.should_exit = True
            server_thread.join(timeout=5.0)
            return 0

        if hasattr(app.state, "updater"):
            app.state.updater.set_shutdown_callback(lambda: setattr(server, "should_exit", True))
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
            server_thread.join(timeout=5.0)
        return 0
    finally:
        release_single_instance_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
