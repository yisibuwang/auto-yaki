"""Zero-dependency native Windows Open File dialog via Win32 comdlg32.GetOpenFileNameW."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

_OFN_NOCHANGEDIR = 0x00000008
_OFN_PATHMUSTEXIST = 0x00000800
_OFN_FILEMUSTEXIST = 0x00001000
_OFN_EXPLORER = 0x00080000


class _OPENFILENAMEW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", wintypes.DWORD),
        ("hwndOwner", wintypes.HWND),
        ("hInstance", wintypes.HINSTANCE),
        ("lpstrFilter", wintypes.LPCWSTR),
        ("lpstrCustomFilter", wintypes.LPWSTR),
        ("nMaxCustFilter", wintypes.DWORD),
        ("nFilterIndex", wintypes.DWORD),
        ("lpstrFile", wintypes.LPWSTR),
        ("nMaxFile", wintypes.DWORD),
        ("lpstrFileTitle", wintypes.LPWSTR),
        ("nMaxFileTitle", wintypes.DWORD),
        ("lpstrInitialDir", wintypes.LPCWSTR),
        ("lpstrTitle", wintypes.LPCWSTR),
        ("Flags", wintypes.DWORD),
        ("nFileOffset", wintypes.WORD),
        ("nFileExtension", wintypes.WORD),
        ("lpstrDefExt", wintypes.LPCWSTR),
        ("lCustData", wintypes.LPARAM),
        ("lpfnHook", ctypes.c_void_p),
        ("lpTemplateName", wintypes.LPCWSTR),
        ("pvReserved", ctypes.c_void_p),
        ("dwReserved", wintypes.DWORD),
        ("FlagsEx", wintypes.DWORD),
    ]


def pick_local_file(*, kind: str = "video") -> str:
    """Open a native Windows file chooser dialog and return the chosen file path (or '' if cancelled)."""
    if sys.platform != "win32":
        return ""

    if kind == "image":
        title = "选择本地封面图片"
        file_filter = "图片文件 (*.jpg;*.jpeg;*.png;*.webp)\0*.jpg;*.jpeg;*.png;*.webp\0所有文件 (*.*)\0*.*\0\0"
    else:
        title = "选择要导入工作流的本地视频文件"
        file_filter = (
            "视频文件 (*.mp4;*.mkv;*.webm;*.mov;*.flv;*.m4v;*.ts)\0"
            "*.mp4;*.mkv;*.webm;*.mov;*.flv;*.m4v;*.ts\0"
            "所有文件 (*.*)\0*.*\0\0"
        )

    buf = ctypes.create_unicode_buffer(4096)
    ofn = _OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(_OPENFILENAMEW)
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow() or ctypes.windll.user32.GetActiveWindow()
        if hwnd:
            ofn.hwndOwner = hwnd
    except Exception:  # noqa: BLE001
        pass
    ofn.lpstrFilter = file_filter
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = title
    ofn.Flags = _OFN_EXPLORER | _OFN_FILEMUSTEXIST | _OFN_PATHMUSTEXIST | _OFN_NOCHANGEDIR

    get_open_file_name = ctypes.windll.comdlg32.GetOpenFileNameW
    get_open_file_name.argtypes = [ctypes.POINTER(_OPENFILENAMEW)]
    get_open_file_name.restype = wintypes.BOOL

    # Initialize COM STA on FastAPI worker thread for Explorer shell extensions inside the dialog
    coinit_ok = False
    try:
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        coinit_ok = hr in (0, 1)  # S_OK or S_FALSE
    except Exception:  # noqa: BLE001
        coinit_ok = False
    try:
        ok = get_open_file_name(ctypes.byref(ofn))
        return buf.value.strip() if ok else ""
    finally:
        if coinit_ok:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass
