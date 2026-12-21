"""Direct integration with Nonoka Sub X home media library (`library.json`) and desktop launcher.

Implements the exact ID format (`loc_` + 12 hex chars) and file fingerprint algorithm
(`sha256(str(size) + first_2MB + last_2MB)`) from `Nonoka Sub X` `desktop/internal/library/service.go`,
so videos processed by Auto-Yaki automatically appear in Nonoka's home library ready for editing.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from ..system.process import hidden_subprocess_kwargs

_FINGERPRINT_CHUNK = 2 << 20  # 2 MiB (matches library/service.go)


def is_valid_nonoka_media_id(media_id: str) -> bool:
    if not media_id.startswith("loc_") or len(media_id) != 16:
        return False
    try:
        int(media_id[4:], 16)
        return True
    except ValueError:
        return False


def generate_nonoka_media_id() -> str:
    return "loc_" + secrets.token_hex(6)


def compute_nonoka_fingerprint(path: Path) -> str:
    """Byte-for-byte compatible with `fileFingerprint` in Nonoka Sub X `library/service.go`."""
    size = path.stat().st_size
    h = hashlib.sha256()
    h.update(str(size).encode("ascii"))
    length = min(size, _FINGERPRINT_CHUNK)
    with open(path, "rb") as fh:
        h.update(fh.read(length))
        fh.seek(max(0, size - _FINGERPRINT_CHUNK))
        h.update(fh.read(length))
    return h.hexdigest()


def probe_media_info(path: Path, ffprobe_bin: str = "ffprobe") -> tuple[float, int, int]:
    """Return `(duration_sec, width, height)` using ffprobe if available."""
    resolved = shutil.which(ffprobe_bin) or (ffprobe_bin if Path(ffprobe_bin).is_file() else "")
    if not resolved:
        return 0.0, 1920, 1080
    try:
        completed = subprocess.run(
            [
                resolved,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return 0.0, 1920, 1080
        data = json.loads(completed.stdout)
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        width, height = 1920, 1080
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "video":
                width = int(stream.get("width") or 1920)
                height = int(stream.get("height") or 1080)
                break
        return dur, width, height
    except Exception:  # noqa: BLE001
        return 0.0, 1920, 1080


def register_in_nonoka_library(
    *,
    nonoka_data_dir: Path,
    media_path: Path,
    media_id: str,
    title: str,
    duration_sec: float = 0.0,
    thumbnail_source: Path | None = None,
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """Insert or update an entry in `<nonoka_data_dir>/library.json` and save its thumbnail."""
    if not media_path.is_file():
        raise FileNotFoundError(f"Media file not found: {media_path}")
    if not is_valid_nonoka_media_id(media_id):
        raise ValueError(f"Invalid Nonoka media id (expected loc_<12hex>): {media_id!r}")

    nonoka_data_dir.mkdir(parents=True, exist_ok=True)
    index_path = nonoka_data_dir / "library.json"
    thumb_dir = nonoka_data_dir / "thumbnails"
    thumb_dir.mkdir(parents=True, exist_ok=True)

    abs_media = str(media_path.resolve())
    size = media_path.stat().st_size
    fp = compute_nonoka_fingerprint(media_path)
    probed_dur, width, height = probe_media_info(media_path, ffprobe_bin=ffprobe_bin)
    final_dur = probed_dur if probed_dur > 0 else float(duration_sec or 0.0)

    # Save thumbnail JPEG matching Nonoka's `<data_dir>/thumbnails/<id>.jpg`
    thumb_ok = False
    thumb_dest = thumb_dir / f"{media_id}.jpg"
    if thumbnail_source is not None and thumbnail_source.is_file():
        try:
            with Image.open(thumbnail_source) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((640, 360), Image.Resampling.LANCZOS)
                rgb.save(thumb_dest, format="JPEG", quality=86)
            thumb_ok = True
        except Exception:  # noqa: BLE001
            thumb_ok = False

    entries: list[dict[str, Any]] = []
    if index_path.is_file():
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                entries = raw
        except (OSError, json.JSONDecodeError):
            entries = []

    now_ms = int(time.time() * 1000)
    new_entry: dict[str, Any] = {
        "id": media_id,
        "sourcePath": abs_media,
        "title": title.strip() or media_path.name,
        "size": size,
        "duration": final_dur,
        "width": width,
        "height": height,
        "fingerprint": fp,
        "addedAt": now_ms,
        "lastAccess": now_ms,
        "thumbnailAvailable": thumb_ok or thumb_dest.is_file(),
        "available": True,
        "documentAvailable": True,
        "cached": False,
    }

    # Replace existing matching id or fingerprint, else prepend at top of Home Library.
    # Always preserve `media_id` so the entry matches the thumbnail & saved EditDocument.
    result_entry: dict[str, Any] = new_entry
    replaced = False
    for idx, existing in enumerate(entries):
        if existing.get("id") == media_id or (fp and existing.get("fingerprint") == fp):
            new_entry["addedAt"] = int(existing.get("addedAt") or now_ms)
            merged = {**existing, **new_entry}
            entries[idx] = merged
            result_entry = merged
            replaced = True
            break
    if not replaced:
        entries.insert(0, new_entry)

    tmp_path = index_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(index_path)
    return result_entry


def write_nonoka_document(
    *,
    nonoka_data_dir: Path,
    media_id: str,
    document: dict[str, Any],
) -> Path:
    """Write a stitched EditDocument into `<nonoka_data_dir>/documents/<media_id>/document.json`.

    Matches Nonoka `DocumentStore`'s atomic layout so `document.read`/`save` and desktop editing
    work seamlessly for chunk-stitched videos as well as single-pass runs.
    """
    if not is_valid_nonoka_media_id(media_id):
        raise ValueError(f"Invalid Nonoka media id: {media_id!r}")
    doc_dir = nonoka_data_dir / "documents" / media_id
    doc_dir.mkdir(parents=True, exist_ok=True)
    doc_path = doc_dir / "document.json"
    orig_path = doc_dir / "original.json"

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = dict(document)
    payload["video_id"] = media_id
    payload.setdefault("schema", 1)
    payload["updated_at"] = now_iso

    if doc_path.is_file():
        try:
            existing = json.loads(doc_path.read_text(encoding="utf-8"))
            payload["rev"] = int(existing.get("rev", 0)) + 1
            payload["created_at"] = str(existing.get("created_at") or now_iso)
        except (OSError, json.JSONDecodeError, ValueError):
            payload["rev"] = int(payload.get("rev", 0))
            payload.setdefault("created_at", now_iso)
    else:
        payload["rev"] = 0
        payload["created_at"] = now_iso
        tmp_orig = orig_path.with_suffix(".json.tmp")
        tmp_orig.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_orig.replace(orig_path)

    tmp_doc = doc_path.with_suffix(".json.tmp")
    tmp_doc.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_doc.replace(doc_path)
    return doc_path


def find_nonoka_desktop_exe(configured_exe: str = "", nonoka_data_dir: str = "") -> Path | None:
    """Locate the user's installed Nonoka Sub X desktop executable on Windows."""
    if configured_exe:
        p = Path(configured_exe).expanduser()
        if p.is_file():
            return p

    candidates: list[Path] = []
    if nonoka_data_dir:
        dd = Path(nonoka_data_dir)
        # Users often put portable Nonoka Sub X right beside `roaming\Nonoka X` or `runtime`
        for parent in (dd, dd.parent, dd.parent.parent):
            for name in ("Nonoka Sub X.exe", "nonoka-x.exe", "Nonoka X.exe", "nonoka-sub-x.exe"):
                candidates.append(parent / name)

    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("ProgramFiles", "")
    for base in (local_app, prog_files):
        if not base:
            continue
        for sub in ("Programs/Nonoka Sub X", "Programs/Nonoka X", "Nonoka Sub X", "Nonoka X"):
            for name in ("Nonoka Sub X.exe", "nonoka-x.exe", "Nonoka X.exe"):
                candidates.append(Path(base) / sub / name)

    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue

    # Check Windows Uninstall registry for install location
    if sys.platform == "win32":
        try:
            import winreg

            for root_key in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for sub_key in (
                    r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                    r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
                ):
                    try:
                        with winreg.OpenKey(root_key, sub_key) as uninstall:
                            idx = 0
                            while True:
                                try:
                                    name = winreg.EnumKey(uninstall, idx)
                                    idx += 1
                                except OSError:
                                    break
                                if "nonoka" not in name.lower():
                                    continue
                                with winreg.OpenKey(uninstall, name) as item:
                                    for field in ("DisplayIcon", "InstallLocation"):
                                        try:
                                            val, _ = winreg.QueryValueEx(item, field)
                                            raw = str(val).split(",")[0].strip().strip('"')
                                            p = Path(raw)
                                            if p.is_file() and p.suffix.lower() == ".exe":
                                                return p
                                            if p.is_dir():
                                                for exe in p.glob("*nonoka*.exe"):
                                                    return exe
                                        except OSError:
                                            continue
                    except OSError:
                        continue
        except ImportError:
            pass
    return None


def terminate_nonoka_desktop(desktop_exe: str = "", timeout_sec: float = 5.0) -> bool:
    """Gracefully terminate running Nonoka Sub X desktop processes so library.json reloads on relaunch."""
    import psutil

    from .nonoka_detector import list_nonoka_desktop_processes

    procs = list_nonoka_desktop_processes(desktop_exe=desktop_exe)
    if not procs:
        return False
    for proc in procs:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=max(0.5, float(timeout_sec)))
    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if alive:
        psutil.wait_procs(alive, timeout=1.5)
    return True


def open_path_in_explorer(target: Path) -> None:
    """Open a folder (or reveal a file inside Windows Explorer)."""
    resolved = target.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"路径不存在：{resolved}")
    if sys.platform == "win32":
        if resolved.is_file():
            subprocess.Popen(["explorer", f"/select,{resolved}"])
        else:
            os.startfile(str(resolved))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(resolved)] if resolved.is_file() else ["open", str(resolved)])
    else:
        subprocess.Popen(["xdg-open", str(resolved.parent if resolved.is_file() else resolved)])


def launch_nonoka_desktop(exe_path: Path) -> None:
    """Launch (or bring to foreground via single-instance handler) Nonoka Sub X desktop."""
    if not exe_path.is_file():
        raise FileNotFoundError(f"Nonoka Sub X 可执行文件不存在：{exe_path}")
    subprocess.Popen([str(exe_path)], cwd=str(exe_path.parent))
