"""Tool resolution and one-click official downloader for yt-dlp, FFmpeg, biliup-rs, and Node.js."""

from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

from ..adapters.nonoka_detector import default_nonoka_data_dir, resolve_runtime_dir
from ..system.proxy import apply_httpx_proxy_kwargs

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

    managed_root = tools_dir / tool_id
    if managed_root.is_dir():
        direct = managed_root / exe_name
        if direct.is_file():
            return str(direct)
        for match in managed_root.rglob(exe_name):
            if match.is_file():
                return str(match)

    from_path = shutil.which(tool_id) or shutil.which(exe_name)
    if from_path:
        return from_path

    if tool_id in {"ffmpeg", "ffprobe", "node"}:
        return _find_in_nonoka_tools_layer(exe_name)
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
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=131072):
                fh.write(chunk)
                done += len(chunk)
                if on_progress is not None and total > 0:
                    on_progress(min(95.0, (done / total) * 95.0), f"下载中 {done / 1048576:.1f}/{total / 1048576:.1f} MB")
    return dest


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
                with zf.open(member, "r") as src, open(out_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)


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
        "headers": {"User-Agent": "Auto-Yaki/1.1.0"},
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
            dest = target_dir / "yt-dlp.exe"
            shutil.move(str(tmp_exe), str(dest))
            if on_progress:
                on_progress(100.0, "yt-dlp 安装完成")
            return str(dest)

        if tool_id == "biliup":
            if on_progress:
                on_progress(5.0, "正在查询最新 biliup-rs 发布版本...")
            picked = None
            for api_url in (
                "https://api.github.com/repos/biliup/biliup-rs/releases/latest",
                "https://api.github.com/repos/biliup/biliup/releases/latest",
            ):
                try:
                    rel = client.get(api_url)
                    if rel.status_code >= 400:
                        continue
                    assets = rel.json().get("assets") or []
                    picked = next(
                        (
                            a["browser_download_url"]
                            for a in assets
                            if "windows" in str(a.get("name", "")).lower()
                            and str(a.get("name", "")).lower().endswith(".zip")
                        ),
                        None,
                    )
                    if picked:
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not picked:
                raise RuntimeError("未在 biliup 最新 Release 中找到 Windows zip 包")
            zip_file = _stream_download(client, picked, tmp_dir / "biliup.zip", on_progress)
            if on_progress:
                on_progress(96.0, "正在解压 biliup.exe...")
            _extract_selected_from_zip(zip_file, target_dir, {"biliup.exe"})
            dest = target_dir / "biliup.exe"
            if not dest.is_file():
                raise RuntimeError("解压后未找到 biliup.exe")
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
            _extract_selected_from_zip(zip_file, target_dir, None)
            exe = resolve_tool_executable("node", tools_dir)
            if not exe:
                raise RuntimeError("解压后未找到 node.exe")
            if on_progress:
                on_progress(100.0, f"Node.js {ver} 安装完成")
            return exe

        raise ValueError(f"Unsupported tool id: {tool_id}")
