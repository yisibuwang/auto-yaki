"""GitHub Releases update checker & transactional Windows self-updater for Auto-Yaki.

Safety invariants:
- Strictly preserves the user's portable `data/` directory (SQLite DB, cookies, videos,
  voiceprints, tools, logs) across every upgrade.
- Validates download URLs against GitHub HTTPS hosts, verifies optional SHA-256 digests,
  guards against Zip-Slip path traversal, and verifies `AutoYaki.exe` inside the staged bundle.
- Refuses to overwrite a non-frozen source development checkout.
- Never kills an active download/AI/render/upload job: waits cleanly until the worker is idle
  (unless explicitly forced), runs a cancellable countdown, swaps files via a hidden detached
  transactional PowerShell script with automatic rollback on error, and relaunches `AutoYaki.exe`.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .process import hidden_subprocess_kwargs
from .proxy import apply_httpx_proxy_kwargs

APP_VERSION = "V1.3"
GITHUB_REPO = "yisibuwang/auto-yaki"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

DEFAULT_AUTO_UPDATE_CONFIG: dict[str, Any] = {
    "enabled": True,
    "auto_apply_when_idle": True,
}

_VER_NUM_RE = re.compile(r"\d+")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_UPDATE_HOST_SUFFIXES = (
    "github.com",
    "githubusercontent.com",
)


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    """Normalize version strings like 'V1.0', 'v1.0.0', '1.2.3-beta' into comparable integer tuples."""
    core = raw.strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    nums = [int(n) for n in _VER_NUM_RE.findall(core)]
    if not nums:
        return (0,)
    # Trim trailing zeros so V1.0 == v1.0.0
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    return parse_version_tuple(latest) > parse_version_tuple(current)


def is_self_update_supported() -> bool:
    """Self-replacement is only enabled on frozen Windows standalone builds (`AutoYaki.exe`)."""
    return bool(sys.platform == "win32" and getattr(sys, "frozen", False))


def resolve_install_dir() -> Path | None:
    """Return the directory containing frozen `AutoYaki.exe`, or None in dev mode."""
    if not is_self_update_supported():
        return None
    exe = Path(sys.executable).resolve()
    return exe.parent if exe.is_file() else None


def is_allowed_update_url(url: str) -> bool:
    """Allow only HTTPS downloads hosted on official GitHub / GitHub Release CDN domains."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == sfx or host.endswith("." + sfx) for sfx in _ALLOWED_UPDATE_HOST_SUFFIXES)


def select_windows_release_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best Windows standalone `.zip` asset from a GitHub Release `assets` list."""
    candidates: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        low = name.lower()
        if not name or not low.endswith(".zip") or not is_allowed_update_url(url):
            continue
        if any(bad in low for bad in ("source", "src", "sha256", "checksum", "sig", "darwin", "macos", "linux")):
            continue
        has_brand = 1 if ("autoyaki" in low or "auto-yaki" in low) else 0
        has_win64 = 1 if any(tok in low for tok in ("win64", "windows", "amd64", "x64")) else 0
        has_win = 1 if "win" in low else 0
        size = int(asset.get("size") or 0)
        candidates.append(((has_brand * has_win64, has_brand, has_win, size), asset))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _extract_asset_sha256(asset: dict[str, Any]) -> str:
    raw = str(asset.get("digest") or "").strip()
    if raw.lower().startswith("sha256:"):
        cand = raw.split(":", 1)[1].strip()
        if _SHA256_HEX_RE.match(cand):
            return cand.lower()
    return ""


def check_github_update(
    *,
    current_version: str = APP_VERSION,
    proxy: str = "",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Query GitHub Releases API for the latest published version and Windows zip asset."""
    self_supported = is_self_update_supported()
    base_extra = {
        "asset_name": "",
        "asset_url": "",
        "asset_size": 0,
        "asset_sha256": "",
        "self_update_supported": self_supported,
        "can_auto_update": False,
    }
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Auto-Yaki/{current_version.lstrip('vV')}",
        },
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)

    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(GITHUB_LATEST_API_URL)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"检查更新失败（请检查网络或代理设置）：{exc}",
            **base_extra,
        }

    if resp.status_code == 404:
        return {
            "status": "up_to_date",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"当前已是最新版本（{current_version}）。",
            **base_extra,
        }

    if resp.status_code >= 400:
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": f"GitHub API 返回状态码 {resp.status_code}，请稍后重试。",
            **base_extra,
        }

    try:
        data = resp.json()
    except ValueError:
        return {
            "status": "error",
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": GITHUB_RELEASES_URL,
            "published_at": "",
            "message": "解析 GitHub Release 响应失败。",
            **base_extra,
        }

    tag = str(data.get("tag_name") or "").strip() or current_version
    release_name = str(data.get("name") or tag).strip()
    release_notes = str(data.get("body") or "").strip()
    release_url = str(data.get("html_url") or GITHUB_RELEASES_URL).strip()
    published_at = str(data.get("published_at") or "").strip()
    has_update = is_newer_version(tag, current_version)

    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    win_asset = select_windows_release_asset(assets)
    asset_name = str(win_asset.get("name") or "") if win_asset else ""
    asset_url = str(win_asset.get("browser_download_url") or "") if win_asset else ""
    asset_size = int(win_asset.get("size") or 0) if win_asset else 0
    asset_sha256 = _extract_asset_sha256(win_asset) if win_asset else ""
    can_auto_update = bool(has_update and asset_url and self_supported)

    if has_update:
        if can_auto_update:
            msg = f"发现新版本 {tag}（当前 {current_version}），支持自动下载并替换更新。"
        elif asset_url:
            msg = f"发现新版本 {tag}（当前 {current_version}），当前为源码运行环境，请手动更新或使用打包版。"
        else:
            msg = f"发现新版本 {tag}（当前 {current_version}），未在 Release 附件中找到 Windows 压缩包，请前往 GitHub 查看。"
    else:
        msg = f"当前已是最新版本（{current_version}）。"

    return {
        "status": "update_available" if has_update else "up_to_date",
        "current_version": current_version,
        "latest_version": tag,
        "has_update": has_update,
        "release_name": release_name,
        "release_notes": release_notes[:2000],
        "release_url": release_url,
        "published_at": published_at,
        "message": msg,
        "asset_name": asset_name,
        "asset_url": asset_url,
        "asset_size": asset_size,
        "asset_sha256": asset_sha256,
        "self_update_supported": self_supported,
        "can_auto_update": can_auto_update,
    }


def safe_extract_update_zip(zip_path: Path, dest_dir: Path, *, exe_name: str = "AutoYaki.exe") -> Path:
    """Safely extract a release zip (with Zip-Slip guard) and return the payload root containing `AutoYaki.exe`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member = info.filename.replace("\\", "/")
            if not member or member.startswith("/") or ":" in member.split("/")[0]:
                raise ValueError(f"更新包包含非法路径：{info.filename}")
            target = (resolved_dest / member).resolve()
            if target != resolved_dest and resolved_dest not in target.parents:
                raise ValueError(f"检测到路径穿越攻击风险：{info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 256)

    # Locate `AutoYaki.exe` either directly at root or inside a single wrapper folder (e.g. `AutoYaki/`)
    payload_root: Path | None = None
    if (resolved_dest / exe_name).is_file():
        payload_root = resolved_dest
    else:
        for child in sorted(resolved_dest.iterdir()):
            if child.is_dir() and (child / exe_name).is_file():
                payload_root = child
                break

    if payload_root is None:
        raise ValueError(f"更新包中未找到 {exe_name}，已中止替换以保护现有程序。")
    if (payload_root / exe_name).stat().st_size == 0:
        raise ValueError(f"更新包中的 {exe_name} 为空文件，已中止替换。")

    # Absolute data-preservation guard: never allow any release zip to overwrite user `data/`
    leaked_data = payload_root / "data"
    if leaked_data.exists():
        if leaked_data.is_dir():
            shutil.rmtree(leaked_data, ignore_errors=True)
        else:
            leaked_data.unlink(missing_ok=True)

    return payload_root


def _ps_quote(value: str) -> str:
    escaped = value
    for ch in ("'", "\u2018", "\u2019", "\u201a", "\u201b"):
        escaped = escaped.replace(ch, ch + ch)
    return "'" + escaped + "'"


def _sanitize_asset_name(raw_name: str, fallback: str = "AutoYaki-update.zip") -> str:
    cleaned = Path((raw_name or "").replace("\\", "/")).name.strip()
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def build_windows_updater_script(
    *,
    parent_pid: int,
    install_dir: Path,
    payload_dir: Path,
    stage_root: Path,
    log_path: Path,
    exe_name: str = "AutoYaki.exe",
) -> str:
    """Generate a self-contained transactional PowerShell swap script with rollback and auto-relaunch."""
    return f"""$ErrorActionPreference = 'Stop'
$ParentPid = {int(parent_pid)}
$InstallDir = {_ps_quote(str(install_dir.resolve()))}
$PayloadDir = {_ps_quote(str(payload_dir.resolve()))}
$StageRoot = {_ps_quote(str(stage_root.resolve()))}
$LogPath = {_ps_quote(str(log_path.resolve()))}
$ExeName = {_ps_quote(exe_name)}
$BackupDir = Join-Path $InstallDir '.update_backup_tmp'

function Write-Log([string]$Msg) {{
    try {{
        $logParent = Split-Path -Parent $LogPath
        if ($logParent -and -not (Test-Path -LiteralPath $logParent)) {{
            [System.IO.Directory]::CreateDirectory($logParent) | Out-Null
        }}
        $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        Add-Content -LiteralPath $LogPath -Value "[$ts] $Msg" -Encoding UTF8
    }} catch {{}}
}}

Write-Log "Auto-Yaki updater started. ParentPid=$ParentPid InstallDir=$InstallDir PayloadDir=$PayloadDir"

# 1. Wait cleanly for parent AutoYaki.exe to exit and release WebView2 / DLL / Mutex handles
for ($i = 0; $i -lt 120; $i++) {{
    $proc = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
    if (-not $proc) {{ break }}
    Start-Sleep -Milliseconds 500
}}
Start-Sleep -Milliseconds 1500

# 2. Wait until AutoYaki.exe is no longer locked by OS / AV
$exePath = Join-Path $InstallDir $ExeName
$unlocked = $false
for ($try = 0; $try -lt 25; $try++) {{
    if (-not (Test-Path -LiteralPath $exePath)) {{
        $unlocked = $true
        break
    }}
    try {{
        $fs = [System.IO.File]::Open($exePath, 'Open', 'ReadWrite', 'None')
        $fs.Close()
        $unlocked = $true
        break
    }} catch {{
        Start-Sleep -Seconds 1
    }}
}}
if (-not $unlocked) {{
    Write-Log "ERROR: $exePath remained locked after waiting; aborting update and relaunching existing app."
    if (Test-Path -LiteralPath $exePath) {{
        Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
    }}
    exit 1
}}

# 3. Transactional swap (strictly preserving portable data/ directory)
$movedOld = @()
$copiedNew = @()
try {{
    if (Test-Path -LiteralPath $BackupDir) {{
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }}
    [System.IO.Directory]::CreateDirectory($BackupDir) | Out-Null

    # Move existing runtime files (everything except data/ and backup dir) into same-drive backup dir
    # Retry briefly per item in case WebView2 / AV takes an extra moment to release DLL handles inside _internal/
    $existingItems = Get-ChildItem -LiteralPath $InstallDir -Force
    foreach ($item in $existingItems) {{
        if ($item.Name -ieq 'data' -or $item.Name -ieq '.update_backup_tmp') {{
            continue
        }}
        $dest = Join-Path $BackupDir $item.Name
        $moved = $false
        $lastErr = $null
        for ($mvTry = 0; $mvTry -lt 15; $mvTry++) {{
            try {{
                Move-Item -LiteralPath $item.FullName -Destination $dest -Force
                $moved = $true
                break
            }} catch {{
                $lastErr = $_
                Start-Sleep -Seconds 1
            }}
        }}
        if (-not $moved) {{
            throw $lastErr
        }}
        $movedOld += $item.Name
    }}
    Write-Log "Backed up old runtime items: $($movedOld -join ', ')"

    # Copy staged new version files into InstallDir (never touch data/)
    $newItems = Get-ChildItem -LiteralPath $PayloadDir -Force
    foreach ($item in $newItems) {{
        if ($item.Name -ieq 'data') {{
            continue
        }}
        $dest = Join-Path $InstallDir $item.Name
        $copiedNew += $item.Name
        Copy-Item -LiteralPath $item.FullName -Destination $dest -Recurse -Force
    }}

    if (-not (Test-Path -LiteralPath $exePath)) {{
        throw "New $ExeName missing after copy!"
    }}

    Write-Log "Update applied successfully. Cleaning temporary backup & staging..."
    Set-Location $env:TEMP
    Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $StageRoot -Recurse -Force -ErrorAction SilentlyContinue
}} catch {{
    Write-Log "ERROR during swap: $($_.Exception.Message). Rolling back..."
    try {{
        # Only delete items that were copied from the new payload; NEVER delete unbacked-up original files!
        foreach ($name in $copiedNew) {{
            if ($name -ieq 'data' -or $name -ieq '.update_backup_tmp') {{
                continue
            }}
            $newTarget = Join-Path $InstallDir $name
            if (Test-Path -LiteralPath $newTarget) {{
                Remove-Item -LiteralPath $newTarget -Recurse -Force -ErrorAction SilentlyContinue
            }}
        }}
        foreach ($name in $movedOld) {{
            $bakItem = Join-Path $BackupDir $name
            if (Test-Path -LiteralPath $bakItem) {{
                Move-Item -LiteralPath $bakItem -Destination (Join-Path $InstallDir $name) -Force
            }}
        }}
        if (Test-Path -LiteralPath $BackupDir) {{
            Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
        }}
        Write-Log "Rollback succeeded."
    }} catch {{
        Write-Log "CRITICAL: Rollback error: $($_.Exception.Message)"
    }}
    if (Test-Path -LiteralPath $exePath) {{
        Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
    }}
    exit 1
}}

# 4. Relaunch updated AutoYaki.exe cleanly
Write-Log "Relaunching $exePath"
Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
exit 0
"""


def _resolve_powershell_exe() -> str:
    return shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh") or "powershell.exe"


def resolve_auto_update_config(raw: Any) -> dict[str, bool]:
    cfg = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(cfg.get("enabled", DEFAULT_AUTO_UPDATE_CONFIG["enabled"])),
        "auto_apply_when_idle": bool(
            cfg.get("auto_apply_when_idle", DEFAULT_AUTO_UPDATE_CONFIG["auto_apply_when_idle"])
        ),
    }


class AppUpdateManager:
    """Manages background update download, verification, idle-aware countdown, and transactional apply."""

    def __init__(
        self,
        *,
        logs_dir: Path,
        events: Any = None,
        is_busy_fn: Callable[[], bool] | None = None,
        request_shutdown_fn: Callable[[], None] | None = None,
        install_dir_override: Path | None = None,
        countdown_seconds: int = 5,
    ) -> None:
        self._logs_dir = logs_dir
        self._events = events
        self._is_busy_fn = is_busy_fn or (lambda: False)
        self._request_shutdown_fn = request_shutdown_fn
        self._install_dir_override = install_dir_override
        self._countdown_seconds = max(0, int(countdown_seconds))

        self._lock = threading.Lock()
        self._run_gen: int = 0
        self._cancel_event = threading.Event()
        self._stage_root: Path | None = None
        self._payload_dir: Path | None = None
        self._state: dict[str, Any] = {
            "state": "idle",  # idle | downloading | extracting | ready_to_apply | waiting_for_idle | countdown | applying | error
            "version": "",
            "asset_name": "",
            "asset_url": "",
            "progress_pct": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "countdown_sec": 0,
            "message": "",
            "error": "",
            "self_update_supported": self._can_self_replace(),
            "auto_apply": False,
        }

    def set_shutdown_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._request_shutdown_fn = callback

    def _can_self_replace(self) -> bool:
        if self._install_dir_override is not None:
            return True
        return is_self_update_supported()

    def _effective_install_dir(self) -> Path | None:
        if self._install_dir_override is not None:
            return self._install_dir_override
        return resolve_install_dir()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["self_update_supported"] = self._can_self_replace()
            snap["worker_busy"] = bool(self._is_busy_fn())
            return snap

    def _is_current_run(self, expected_gen: int | None) -> bool:
        if expected_gen is None:
            return True
        with self._lock:
            return self._run_gen == expected_gen

    def _publish(self, *, expected_gen: int | None = None, **updates: Any) -> dict[str, Any]:
        with self._lock:
            if expected_gen is not None and self._run_gen != expected_gen:
                return dict(self._state)
            self._state.update(updates)
            self._state["self_update_supported"] = self._can_self_replace()
            snap = dict(self._state)
        if self._events is not None:
            try:
                self._events.publish("app.update_status", snap)
            except Exception:  # noqa: BLE001
                pass
        return snap

    def cancel(self) -> dict[str, Any]:
        """Cancel an in-flight download, idle wait, or pre-restart countdown cleanly."""
        with self._lock:
            self._cancel_event.set()
            self._run_gen += 1
            self._cancel_event = threading.Event()
            cur_state = self._state.get("state")
            if cur_state in {"countdown", "waiting_for_idle"} and self._payload_dir and self._payload_dir.is_dir():
                self._state["state"] = "ready_to_apply"
                self._state["countdown_sec"] = 0
                self._state["auto_apply"] = False
                self._state["message"] = f"已取消自动重启。新版本 {self._state['version']} 已准备就绪，随时可手动点击安装。"
            elif cur_state in {"downloading", "extracting"}:
                self._state["state"] = "idle"
                self._state["progress_pct"] = 0.0
                self._state["countdown_sec"] = 0
                self._state["message"] = "已取消更新下载。"
            snap = dict(self._state)
        if self._events is not None:
            try:
                self._events.publish("app.update_status", snap)
            except Exception:  # noqa: BLE001
                pass
        return snap

    def start_download(
        self,
        *,
        version: str,
        asset_url: str,
        asset_name: str = "",
        asset_size: int = 0,
        asset_sha256: str = "",
        proxy: str = "",
        auto_apply: bool = False,
    ) -> dict[str, Any]:
        """Download, verify, and extract a release zip asynchronously."""
        if not is_allowed_update_url(asset_url):
            raise ValueError("更新包下载地址不受信任（仅允许官方 GitHub HTTPS 链接）。")

        with self._lock:
            cur = self._state.get("state")
            if cur in {"downloading", "extracting", "applying"}:
                return dict(self._state)
            if (
                cur in {"ready_to_apply", "waiting_for_idle", "countdown"}
                and self._state.get("version") == version
                and self._payload_dir is not None
                and self._payload_dir.is_dir()
            ):
                # Already downloaded and verified for this version!
                if auto_apply and cur == "ready_to_apply" and self._can_self_replace():
                    self._cancel_event.set()
                    self._run_gen += 1
                    run_gen = self._run_gen
                    run_cancel = threading.Event()
                    self._cancel_event = run_cancel
                    self._state["state"] = "waiting_for_idle"
                    self._state["auto_apply"] = True
                    threading.Thread(
                        target=self._wait_and_auto_apply,
                        kwargs={"run_gen": run_gen, "cancel_event": run_cancel},
                        name="auto-yaki-update-apply",
                        daemon=True,
                    ).start()
                return dict(self._state)

            self._cancel_event.set()
            self._run_gen += 1
            run_gen = self._run_gen
            run_cancel = threading.Event()
            self._cancel_event = run_cancel
            safe_asset_name = _sanitize_asset_name(
                asset_name or Path(urlparse(asset_url).path).name or "AutoYaki-update.zip"
            )
            self._state.update(
                {
                    "state": "downloading",
                    "version": version,
                    "asset_name": safe_asset_name,
                    "asset_url": asset_url,
                    "progress_pct": 0.0,
                    "downloaded_bytes": 0,
                    "total_bytes": max(0, int(asset_size or 0)),
                    "countdown_sec": 0,
                    "message": f"正在连接 GitHub 下载新版本 {version}...",
                    "error": "",
                    "auto_apply": bool(auto_apply),
                }
            )
            snap = dict(self._state)

        if self._events is not None:
            try:
                self._events.publish("app.update_status", snap)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=self._download_worker,
            kwargs={
                "version": version,
                "asset_url": asset_url,
                "asset_name": snap["asset_name"],
                "asset_size": int(asset_size or 0),
                "asset_sha256": asset_sha256,
                "proxy": proxy,
                "auto_apply": bool(auto_apply),
                "run_gen": run_gen,
                "cancel_event": run_cancel,
            },
            name="auto-yaki-update-dl",
            daemon=True,
        ).start()
        return snap

    def _download_worker(
        self,
        *,
        version: str,
        asset_url: str,
        asset_name: str,
        asset_size: int,
        asset_sha256: str,
        proxy: str,
        auto_apply: bool,
        run_gen: int,
        cancel_event: threading.Event,
    ) -> None:
        stage_root = Path(tempfile.mkdtemp(prefix="AutoYaki-Update-"))
        zip_path = (stage_root / _sanitize_asset_name(asset_name)).resolve()
        if zip_path.parent != stage_root.resolve():
            zip_path = stage_root / "AutoYaki-update.zip"
        extract_dir = stage_root / "extracted"

        try:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=20.0),
                "follow_redirects": True,
                "headers": {"User-Agent": f"Auto-Yaki/{APP_VERSION.lstrip('vV')}"},
            }
            apply_httpx_proxy_kwargs(kwargs, proxy)

            hasher = hashlib.sha256()
            downloaded = 0
            total = max(0, asset_size)
            last_emit = 0.0

            with httpx.Client(**kwargs) as client:
                with client.stream("GET", asset_url) as resp:
                    if not is_allowed_update_url(str(resp.url)):
                        raise RuntimeError(f"更新重定向目标不受信任：{resp.url}")
                    if resp.status_code >= 400:
                        raise RuntimeError(f"下载更新包失败（HTTP {resp.status_code}）")
                    content_len = int(resp.headers.get("content-length") or 0)
                    if content_len > 0:
                        total = content_len

                    with zip_path.open("wb") as fout:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 128):
                            if cancel_event.is_set() or not self._is_current_run(run_gen):
                                break
                            if not chunk:
                                continue
                            fout.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            now = time.monotonic()
                            if now - last_emit >= 0.25:
                                last_emit = now
                                pct = round(min(85.0, (downloaded / total) * 85.0), 1) if total > 0 else 15.0
                                mb_done = downloaded / (1024 * 1024)
                                mb_tot = total / (1024 * 1024) if total > 0 else 0.0
                                size_txt = f"{mb_done:.1f} / {mb_tot:.1f} MB" if mb_tot > 0 else f"{mb_done:.1f} MB"
                                self._publish(
                                    expected_gen=run_gen,
                                    progress_pct=pct,
                                    downloaded_bytes=downloaded,
                                    total_bytes=total,
                                    message=f"正在下载新版本 {version}（{size_txt}）...",
                                )

            if cancel_event.is_set() or not self._is_current_run(run_gen):
                shutil.rmtree(stage_root, ignore_errors=True)
                return

            if asset_sha256:
                got_sha = hasher.hexdigest().lower()
                if got_sha != asset_sha256.lower():
                    raise RuntimeError(f"更新包 SHA-256 校验失败（期望 {asset_sha256[:12]}，实际 {got_sha[:12]}）")

            self._publish(
                expected_gen=run_gen,
                state="extracting",
                progress_pct=88.0,
                downloaded_bytes=downloaded,
                total_bytes=max(total, downloaded),
                message=f"下载完成，正在解压并校验 {version} 更新包...",
            )
            payload_dir = safe_extract_update_zip(zip_path, extract_dir)
            if cancel_event.is_set() or not self._is_current_run(run_gen):
                shutil.rmtree(stage_root, ignore_errors=True)
                return
            try:
                zip_path.unlink(missing_ok=True)
            except OSError:
                pass

            with self._lock:
                if self._run_gen != run_gen or cancel_event.is_set():
                    shutil.rmtree(stage_root, ignore_errors=True)
                    return
                # Clean previous staging dir if any
                if self._stage_root and self._stage_root != stage_root and self._stage_root.exists():
                    shutil.rmtree(self._stage_root, ignore_errors=True)
                self._stage_root = stage_root
                self._payload_dir = payload_dir

            if not self._can_self_replace():
                self._publish(
                    expected_gen=run_gen,
                    state="ready_to_apply",
                    progress_pct=100.0,
                    message=f"新版本 {version} 已下载并校验通过（当前为源码开发环境，已跳过覆盖替换；打包版 .exe 可自动替换重启）。",
                )
                return

            if auto_apply:
                self._wait_and_auto_apply(run_gen=run_gen, cancel_event=cancel_event)
            else:
                self._publish(
                    expected_gen=run_gen,
                    state="ready_to_apply",
                    progress_pct=100.0,
                    message=f"新版本 {version} 已下载并校验就绪，点击「立即重启更新」完成替换（保留全部用户数据）。",
                )
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(stage_root, ignore_errors=True)
            if not cancel_event.is_set() and self._is_current_run(run_gen):
                self._publish(
                    expected_gen=run_gen,
                    state="error",
                    countdown_sec=0,
                    error=str(exc),
                    message=f"自动更新失败：{exc}",
                )

    def _wait_and_auto_apply(
        self,
        *,
        run_gen: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Wait for active pipeline/upload tasks to finish, run a short cancellable countdown, then apply."""
        ev = cancel_event or self._cancel_event
        if ev.is_set() or not self._is_current_run(run_gen):
            return
        version = str(self.get_status().get("version") or "")
        if self._is_busy_fn():
            self._publish(
                expected_gen=run_gen,
                state="waiting_for_idle",
                progress_pct=100.0,
                countdown_sec=0,
                message=f"新版本 {version} 已下载就绪；当前有任务执行中，完成后将自动替换并重启（绝不中断任务）。",
            )
            while self._is_busy_fn():
                if ev.is_set() or not self._is_current_run(run_gen):
                    return
                time.sleep(2.0)

        # Short cancellable countdown before automatic restart
        for sec in range(self._countdown_seconds, 0, -1):
            if ev.is_set() or not self._is_current_run(run_gen):
                return
            if self._is_busy_fn():
                # A new task started during countdown -> go back to waiting_for_idle safely!
                self._wait_and_auto_apply(run_gen=run_gen, cancel_event=ev)
                return
            self._publish(
                expected_gen=run_gen,
                state="countdown",
                progress_pct=100.0,
                countdown_sec=sec,
                message=f"新版本 {version} 已准备就绪，将在 {sec} 秒后自动重启并替换更新（用户数据完整保留）...",
            )
            time.sleep(1.0)

        if ev.is_set() or not self._is_current_run(run_gen):
            return
        try:
            self.apply_update(force=False)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                already_applying = self._state.get("state") == "applying"
            if not already_applying and not ev.is_set() and self._is_current_run(run_gen):
                self._publish(
                    expected_gen=run_gen,
                    state="ready_to_apply",
                    countdown_sec=0,
                    error=str(exc),
                    message=f"暂未能自动重启更新（{exc}），可稍后手动点击重启更新。",
                )

    def apply_update(self, *, force: bool = False, spawn_updater: bool = True) -> dict[str, Any]:
        """Spawn the hidden detached transactional updater script and request graceful app shutdown."""
        if not self._can_self_replace():
            raise RuntimeError("当前为源码开发环境，不支持原地覆盖更新；请使用打包版 AutoYaki.exe。")
        if not force and self._is_busy_fn():
            raise RuntimeError("当前有正在执行的烤肉或投稿任务，请等待完成后自动更新，或先取消任务。")

        with self._lock:
            if not force and self._is_busy_fn():
                raise RuntimeError("当前有正在执行的烤肉或投稿任务，请等待完成后自动更新，或先取消任务。")
            if self._state.get("state") == "applying":
                raise RuntimeError("更新替换正在执行中，请稍候。")
            payload_dir = self._payload_dir
            stage_root = self._stage_root
            version = str(self._state.get("version") or "")
            install_dir = self._effective_install_dir()
            if payload_dir is None or stage_root is None or not payload_dir.is_dir() or install_dir is None:
                raise RuntimeError("尚未找到已就绪的更新包，请先重新检查并下载更新。")
            prev_state = dict(self._state)
            self._state.update(
                {
                    "state": "applying",
                    "progress_pct": 100.0,
                    "countdown_sec": 0,
                    "message": f"正在安全退出并自动替换为 {version}，完成后将自动重启 Auto-Yaki...",
                }
            )
            snap = dict(self._state)

        try:
            script_path = stage_root / "apply_update.ps1"
            log_path = self._logs_dir / "updater.log"
            script_text = build_windows_updater_script(
                parent_pid=os.getpid(),
                install_dir=install_dir,
                payload_dir=payload_dir,
                stage_root=stage_root,
                log_path=log_path,
            )
            # UTF-8 with BOM so Windows PowerShell 5.1 parses Chinese directory paths cleanly!
            script_path.write_text(script_text, encoding="utf-8-sig")

            if self._events is not None:
                try:
                    self._events.publish("app.update_status", snap)
                except Exception:  # noqa: BLE001
                    pass

            if spawn_updater:
                ps_exe = _resolve_powershell_exe()
                flags = hidden_subprocess_kwargs()
                if sys.platform == "win32":
                    flags["creationflags"] = (
                        int(flags.get("creationflags", 0))
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    )
                subprocess.Popen(
                    [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script_path)],
                    cwd=str(tempfile.gettempdir()),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    **flags,
                )

                def _delayed_exit() -> None:
                    time.sleep(0.6)
                    cb = self._request_shutdown_fn
                    if cb is not None:
                        try:
                            cb()
                            return
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        os.kill(os.getpid(), signal.SIGTERM)
                    except Exception:  # noqa: BLE001
                        os._exit(0)

                threading.Thread(target=_delayed_exit, name="auto-yaki-update-exit", daemon=True).start()
        except Exception:
            with self._lock:
                self._state = prev_state
                restored_snap = dict(self._state)
            if self._events is not None:
                try:
                    self._events.publish("app.update_status", restored_snap)
                except Exception:  # noqa: BLE001
                    pass
            raise

        return {**snap, "script_path": str(script_path)}
