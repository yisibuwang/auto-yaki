"""Tool resolution and one-click official downloader for yt-dlp, FFmpeg, biliup-rs, and Node.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

from ..adapters.nonoka_detector import default_nonoka_data_dir, resolve_runtime_dir
from ..system.process import hidden_subprocess_kwargs
from ..system.proxy import apply_httpx_proxy_kwargs
from ..system.updater import parse_version_tuple

_VERSION_CACHE: dict[tuple[str, int], str] = {}
_VERSION_CACHE_LOCK = threading.Lock()
_SEMVER_RE = re.compile(r"v?\d+(?:\.\d+){1,3}")


def is_tool_version_newer(latest: str, current: str) -> bool:
    """Compare upstream release version against locally detected version using numeric tuples."""
    norm_lat = (latest or "").lstrip("vV").strip()
    norm_cur = (current or "").lstrip("vV").strip()
    if not norm_lat or not norm_cur or norm_lat == norm_cur:
        return False
    return parse_version_tuple(norm_lat) > parse_version_tuple(norm_cur)

TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "yt-dlp",
        "name": "yt-dlp",
        "description": "YouTube 视频、缩略图与元数据下载引擎",
        "exe": "yt-dlp.exe",
        "download_url": "https://github.com/yt-dlp/yt-dlp/releases/latest",
        "auto_install": True,
    },
    {
        "id": "ffmpeg",
        "name": "FFmpeg",
        "description": "硬字幕烧录、音视频封装与声纹音频裁剪",
        "exe": "ffmpeg.exe",
        "download_url": "https://github.com/BtbN/FFmpeg-Builds/releases",
        "auto_install": True,
    },
    {
        "id": "biliup",
        "name": "biliup-rs",
        "description": "B 站自动投稿 CLI 工具（强制转载标注与定时发布）",
        "exe": "biliup.exe",
        "download_url": "https://github.com/biliup/biliup-rs/releases/latest",
        "auto_install": True,
    },
    {
        "id": "node",
        "name": "Node.js (LTS)",
        "description": "YouTube JS Challenge / PO Token 运行时（可选增强）",
        "exe": "node.exe",
        "download_url": "https://nodejs.org/zh-cn/download",
        "auto_install": True,
    },
]


def _find_in_nonoka_tools_layer(exe_name: str) -> str:
    """Fallback probe into Nonoka Sub X's managed tools layer (ffmpeg/ffprobe/node) if installed."""
    try:
        data_dir = default_nonoka_data_dir()
        if data_dir is None or not data_dir.is_dir():
            return ""
        tools_layer = resolve_runtime_dir(data_dir) / "layers" / "tools"
        if not tools_layer.is_dir():
            return ""
        search_root = tools_layer
        pointer = tools_layer / "current.json"
        if pointer.is_file():
            ver = str(json.loads(pointer.read_text(encoding="utf-8")).get("version") or "").strip()
            if ver and (tools_layer / ver).is_dir():
                search_root = tools_layer / ver
        for match in search_root.rglob(exe_name):
            if match.is_file() and not any(part.endswith((".retired", ".unpack")) for part in match.parts):
                return str(match)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def resolve_tool_executable(tool_id: str, tools_dir: Path, configured_bin: str = "") -> str:
    """Resolve an external tool: explicit path -> managed `data/tools/<id>` -> system PATH -> Nonoka tools layer."""
    if configured_bin:
        cfg_path = Path(configured_bin).expanduser()
        if cfg_path.is_file():
            return str(cfg_path)
        found = shutil.which(configured_bin)
        if found:
            return found

    entry = next((item for item in TOOL_CATALOG if item["id"] == tool_id), None)
    exe_name = entry["exe"] if entry else f"{tool_id}.exe"

    managed_roots = [tools_dir / tool_id]
    if tool_id == "ffprobe":
        managed_roots.append(tools_dir / "ffmpeg")
    for managed_root in managed_roots:
        if managed_root.is_dir():
            direct = managed_root / exe_name
            if direct.is_file():
                return str(direct)
            matches = [
                m
                for m in managed_root.rglob(exe_name)
                if m.is_file() and not any(part.startswith(".staging_") for part in m.parts)
            ]
            if matches:
                def _sort_key(p: Path) -> tuple[tuple[int, ...], int]:
                    try:
                        mtime = p.stat().st_mtime_ns
                    except OSError:
                        mtime = 0
                    m_ver = _SEMVER_RE.search(p.parent.name)
                    ver_tuple = parse_version_tuple(m_ver.group(0)) if m_ver else parse_version_tuple(p.parent.name)
                    return (ver_tuple, mtime)

                matches.sort(key=_sort_key, reverse=True)
                return str(matches[0])

    from_path = shutil.which(tool_id) or shutil.which(exe_name)
    if from_path:
        return from_path

    if tool_id in {"ffmpeg", "ffprobe", "node"}:
        return _find_in_nonoka_tools_layer(exe_name)
    return ""


def invalidate_tool_version_cache(exe_path: str = "") -> None:
    with _VERSION_CACHE_LOCK:
        if not exe_path:
            _VERSION_CACHE.clear()
            return
        norm = str(Path(exe_path))
        for k in [key for key in _VERSION_CACHE if key[0] == norm]:
            _VERSION_CACHE.pop(k, None)


def detect_tool_version(tool_id: str, exe_path: str, *, timeout: float = 5.0) -> str:
    """Detect installed version string for yt-dlp / ffmpeg / biliup / node, cached by (path, mtime)."""
    if not exe_path:
        return ""
    p = Path(exe_path)
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return ""
    cache_key = (str(p), mtime)
    with _VERSION_CACHE_LOCK:
        if cache_key in _VERSION_CACHE:
            return _VERSION_CACHE[cache_key]

    flag = "-version" if tool_id == "ffmpeg" else "--version"
    version = ""
    try:
        completed = subprocess.run(
            [str(p), flag],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if completed.returncode == 0:
            out = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
            first_line = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
            if tool_id == "yt-dlp":
                version = first_line.split()[0] if first_line else ""
            elif tool_id == "ffmpeg":
                m = re.search(r"ffmpeg version\s+([^\s]+)", first_line, flags=re.IGNORECASE)
                version = m.group(1)[:36] if m else first_line[:36]
            else:
                m = _SEMVER_RE.search(first_line)
                version = m.group(0) if m else first_line[:36]
    except Exception:  # noqa: BLE001
        version = ""

    if version:
        with _VERSION_CACHE_LOCK:
            _VERSION_CACHE[cache_key] = version
    return version


def check_tool_latest_version(tool_id: str, *, proxy: str = "", timeout: float = 12.0) -> str:
    """Query the latest official release version for yt-dlp / biliup / node."""
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": {"Accept": "application/vnd.github+json", "User-Agent": "Auto-Yaki"},
    }
    apply_httpx_proxy_kwargs(client_kwargs, proxy)
    try:
        with httpx.Client(**client_kwargs) as client:
            if tool_id == "yt-dlp":
                r = client.get("https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest")
                if r.status_code < 400:
                    return str(r.json().get("tag_name") or "").strip()
            elif tool_id == "biliup":
                r = client.get("https://api.github.com/repos/biliup/biliup-rs/releases/latest")
                if r.status_code < 400:
                    tag = str(r.json().get("tag_name") or "").strip()
                    if tag:
                        return tag
            elif tool_id == "node":
                r = client.get("https://nodejs.org/dist/index.json")
                if r.status_code < 400:
                    lts = next((row for row in r.json() if row.get("lts")), None)
                    if lts:
                        return str(lts.get("version") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _stream_download(
    client: httpx.Client,
    url: str,
    dest: Path,
    on_progress: Callable[[float, str], None] | None = None,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        done = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=131072):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if on_progress is not None:
                    if total > 0:
                        on_progress(
                            min(95.0, (done / total) * 95.0),
                            f"下载中 {done / 1048576:.1f}/{total / 1048576:.1f} MB",
                        )
                    else:
                        on_progress(50.0, f"下载中 {done / 1048576:.1f} MB...")
    if done <= 0 or (total > 0 and done != total):
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"下载不完整（已接收 {done} / 期望 {total} 字节），请检查网络或代理后重试")
    return dest


def _atomic_replace_file(src: Path, dest: Path) -> None:
    """Copy into a same-directory temp file and atomically swap into `dest`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_suffix(dest.suffix + ".updating.tmp")
    tmp_dest.unlink(missing_ok=True)
    try:
        shutil.copy2(str(src), str(tmp_dest))
        tmp_dest.replace(dest)
    except PermissionError as exc:
        tmp_dest.unlink(missing_ok=True)
        raise RuntimeError(f"{dest.name} 正被后台任务占用，请先暂停队列或等待任务完成后再更新。") from exc
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise


def _extract_selected_from_zip(zip_path: Path, target_dir: Path, wanted_names: set[str] | None = None) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = target_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        if wanted_names is None:
            for member in zf.infolist():
                dest = (resolved_root / member.filename).resolve()
                if resolved_root != dest and resolved_root not in dest.parents:
                    raise RuntimeError(f"Unsafe zip entry blocked: {member.filename}")
            zf.extractall(resolved_root)
            return
        for member in zf.infolist():
            if member.is_dir():
                continue
            base = Path(member.filename).name.lower()
            if base in wanted_names:
                out_path = resolved_root / Path(member.filename).name
                tmp_path = out_path.with_suffix(out_path.suffix + ".updating.tmp")
                tmp_path.unlink(missing_ok=True)
                try:
                    with zf.open(member, "r") as src, open(tmp_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    tmp_path.replace(out_path)
                except PermissionError as exc:
                    tmp_path.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"{out_path.name} 正被后台任务占用，请先暂停队列或等待任务完成后再更新。"
                    ) from exc
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise


def install_tool(
    tool_id: str,
    tools_dir: Path,
    *,
    proxy: str = "",
    on_progress: Callable[[float, str], None] | None = None,
) -> str:
    """Download and install an official Windows x64 tool into `data/tools/<tool_id>/`."""
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(60.0, read=600.0),
        "follow_redirects": True,
        "headers": {"User-Agent": "Auto-Yaki/1.3.0"},
    }
    apply_httpx_proxy_kwargs(client_kwargs, proxy)

    target_dir = tools_dir / tool_id
    target_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(**client_kwargs) as client, tempfile.TemporaryDirectory(prefix=f"ay_dl_{tool_id}_") as tmp:
        tmp_dir = Path(tmp)
        if tool_id == "yt-dlp":
            if on_progress:
                on_progress(5.0, "正在获取最新版 yt-dlp.exe...")
            tmp_exe = _stream_download(
                client,
                "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
                tmp_dir / "yt-dlp.exe",
                on_progress,
            )
            head = tmp_exe.read_bytes()[:64].lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                raise RuntimeError("下载到的 yt-dlp.exe 内容异常（返回了 HTML 页面），请检查代理或网络后重试")
            dest = target_dir / "yt-dlp.exe"
            _atomic_replace_file(tmp_exe, dest)
            invalidate_tool_version_cache(str(dest))
            if on_progress:
                on_progress(100.0, "yt-dlp 安装完成")
            return str(dest)

        if tool_id == "biliup":
            if on_progress:
                on_progress(5.0, "正在查询最新 biliup-rs 发布版本...")
            picked = None
            fetch_err = ""
            try:
                rel = client.get("https://api.github.com/repos/biliup/biliup-rs/releases/latest")
                if rel.status_code == 403:
                    fetch_err = "GitHub API 访问受限（HTTP 403，可能触发匿名限流），请稍后重试或切换代理节点"
                elif rel.status_code < 400:
                    assets = rel.json().get("assets") or []
                    win_zips = [
                        a
                        for a in assets
                        if "windows" in str(a.get("name", "")).lower()
                        and str(a.get("name", "")).lower().endswith(".zip")
                    ]
                    x64_zip = next(
                        (
                            a["browser_download_url"]
                            for a in win_zips
                            if any(arch in str(a.get("name", "")).lower() for arch in ("x86_64", "amd64", "x64"))
                        ),
                        None,
                    )
                    picked = x64_zip or (win_zips[0]["browser_download_url"] if win_zips else None)
                else:
                    fetch_err = f"查询 biliup-rs 最新版本失败（HTTP {rel.status_code}）"
            except Exception as exc:  # noqa: BLE001
                fetch_err = str(exc)
                picked = None
            if not picked:
                raise RuntimeError(fetch_err or "未在 biliup-rs 最新 Release 中找到 Windows zip 包")
            zip_file = _stream_download(client, picked, tmp_dir / "biliup.zip", on_progress)
            if on_progress:
                on_progress(96.0, "正在解压 biliup.exe...")
            _extract_selected_from_zip(zip_file, target_dir, {"biliup.exe"})
            dest = target_dir / "biliup.exe"
            if not dest.is_file():
                raise RuntimeError("解压后未找到 biliup.exe")
            invalidate_tool_version_cache(str(dest))
            if on_progress:
                on_progress(100.0, "biliup-rs 安装完成")
            return str(dest)

        if tool_id == "ffmpeg":
            if on_progress:
                on_progress(5.0, "正在下载 FFmpeg Windows x64 构建包...")
            zip_file = _stream_download(
                client,
                "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
                tmp_dir / "ffmpeg.zip",
                on_progress,
            )
            if on_progress:
                on_progress(96.0, "正在解压 ffmpeg.exe 与 ffprobe.exe...")
            _extract_selected_from_zip(zip_file, target_dir, {"ffmpeg.exe", "ffprobe.exe"})
            dest = target_dir / "ffmpeg.exe"
            if not dest.is_file():
                raise RuntimeError("解压后未找到 ffmpeg.exe")
            invalidate_tool_version_cache(str(dest))
            if on_progress:
                on_progress(100.0, "FFmpeg 安装完成")
            return str(dest)

        if tool_id == "node":
            if on_progress:
                on_progress(5.0, "正在查询 Node.js 最新 LTS 版本...")
            idx = client.get("https://nodejs.org/dist/index.json")
            idx.raise_for_status()
            lts = next((row for row in idx.json() if row.get("lts")), None)
            if not lts:
                raise RuntimeError("未能获取 Node.js LTS 版本列表")
            ver = str(lts["version"])
            url = f"https://nodejs.org/dist/{ver}/node-{ver}-win-x64.zip"
            zip_file = _stream_download(client, url, tmp_dir / "node.zip", on_progress)
            if on_progress:
                on_progress(96.0, "正在解压 Node.js...")
            stage_node = target_dir / f".staging_{uuid.uuid4().hex[:8]}"
            installed_names: set[str] = set()
            try:
                _extract_selected_from_zip(zip_file, stage_node, None)
                if not any(stage_node.rglob("node.exe")):
                    raise RuntimeError("解压后未找到 node.exe")
                # Move freshly staged Node directory into target_dir FIRST (same filesystem = fast/atomic)
                for extracted_child in list(stage_node.iterdir()):
                    dest_child = target_dir / extracted_child.name
                    if dest_child.exists():
                        # Same-version reinstall: move old dir aside first so a locked node.exe never destroys it
                        old_aside = target_dir / f".retired_{uuid.uuid4().hex[:6]}_{extracted_child.name}"
                        try:
                            dest_child.rename(old_aside)
                        except PermissionError as exc:
                            raise RuntimeError(
                                "node.exe 正被后台任务占用，请先暂停队列或等待任务完成后再更新。"
                            ) from exc
                        try:
                            extracted_child.rename(dest_child)
                        except Exception:
                            try:
                                old_aside.rename(dest_child)
                            except OSError:
                                pass
                            raise
                        shutil.rmtree(old_aside, ignore_errors=True)
                    else:
                        extracted_child.rename(dest_child)
                    installed_names.add(dest_child.name)
            finally:
                shutil.rmtree(stage_node, ignore_errors=True)

            # Only remove older Node.js directories AFTER the new version is verified in place
            invalidate_tool_version_cache()
            exe = resolve_tool_executable("node", tools_dir)
            if not exe:
                raise RuntimeError("解压后未找到 node.exe")
            for existing_child in list(target_dir.iterdir()):
                if existing_child.name in installed_names or existing_child.name.startswith(".staging_"):
                    continue
                if existing_child.is_dir():
                    shutil.rmtree(existing_child, ignore_errors=True)
                elif existing_child.is_file():
                    try:
                        existing_child.unlink(missing_ok=True)
                    except OSError:
                        pass
            if on_progress:
                on_progress(100.0, f"Node.js {ver} 安装完成")
            return exe

        raise ValueError(f"Unsupported tool id: {tool_id}")
