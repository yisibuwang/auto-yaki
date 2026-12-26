"""Windows startup (HKCU Run registry) toggle for Auto-Yaki."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Protocol

_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "AutoYaki"


class RegistryBackend(Protocol):
    def get_value(self, name: str) -> str | None: ...
    def set_value(self, name: str, value: str) -> None: ...
    def delete_value(self, name: str) -> None: ...


class _WinRegBackend:
    def get_value(self, name: str) -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, name)
                return str(val)
        except OSError:
            return None

    def set_value(self, name: str, value: str) -> None:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete_value(self, name: str) -> None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except (FileNotFoundError, OSError):
            pass


def _extract_command_executable(raw_cmd: str) -> str:
    text = (raw_cmd or "").strip()
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            return text[1:end].strip()
    return text.split(" ", 1)[0].strip()


def default_launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    launcher = Path(__file__).resolve().parents[3] / "desktop" / "launcher.py"
    return f'"{sys.executable}" "{launcher}"'


class AutostartManager:
    def __init__(self, backend: RegistryBackend | None = None) -> None:
        self._using_winreg = backend is None and sys.platform == "win32"
        self._backend = backend if backend is not None else (_WinRegBackend() if sys.platform == "win32" else None)

    @property
    def supported(self) -> bool:
        return self._backend is not None

    def is_enabled(self) -> bool:
        if self._backend is None:
            return False
        try:
            val = self._backend.get_value(_VALUE_NAME)
        except OSError:
            return False
        if not val:
            return False
        if self._using_winreg:
            exe = _extract_command_executable(val)
            if exe and not Path(exe).is_file():
                return False
        return True

    def set_enabled(self, enabled: bool, *, command: str | None = None) -> bool:
        if self._backend is None:
            return False
        try:
            if enabled:
                self._backend.set_value(_VALUE_NAME, command or default_launch_command())
                return True
            self._backend.delete_value(_VALUE_NAME)
            return False
        except OSError as exc:
            raise RuntimeError(f"修改开机自启注册表项失败（可能被权限或安全软件拦截）：{exc}") from exc
