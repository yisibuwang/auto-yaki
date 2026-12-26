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
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from ..system.process import hidden_subprocess_kwargs

_FINGERPRINT_CHUNK = 2 << 20  # 2 MiB (matches library/service.go)
_LIBRARY_LOCK = threading.RLock()


def _atomic_write_json_file(target: Path, text: str) -> None:
    """Write JSON atomically via a unique sibling temp file with brief Windows lock retry."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        last_exc: OSError | None = None
        for attempt in range(4):
            try:
                tmp_path.replace(target)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt < 3:
                    time.sleep(0.08 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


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
            errors="replace",
            timeout=20,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return 0.0, 1920, 1080
        data = json.loads(completed.stdout)
        dur = 0.0
        raw_fmt_dur = (data.get("format") or {}).get("duration")
        if raw_fmt_dur not in (None, "", "N/A"):
            try:
                dur = max(0.0, float(raw_fmt_dur))
            except (TypeError, ValueError):
                dur = 0.0
        width, height = 1920, 1080
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "video":
                try:
                    w_val = int(stream.get("width") or 0)
                    h_val = int(stream.get("height") or 0)
                    if w_val > 0 and h_val > 0:
                        width, height = w_val, h_val
                except (TypeError, ValueError):
                    pass
                if dur <= 0.0 and stream.get("duration") not in (None, "", "N/A"):
                    try:
                        dur = max(0.0, float(stream["duration"]))
                    except (TypeError, ValueError):
                        pass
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

    with _LIBRARY_LOCK:
        entries: list[dict[str, Any]] = []
        if index_path.is_file():
            try:
                existing_size = index_path.stat().st_size
            except OSError:
                existing_size = 0
            if existing_size > 0:
                loaded_ok = False
                last_read_err: Exception | None = None
                for attempt in range(3):
                    try:
                        raw = json.loads(index_path.read_text(encoding="utf-8-sig"))
                        if isinstance(raw, list):
                            entries = raw
                            loaded_ok = True
                            break
                        last_read_err = ValueError("library.json top-level value is not a JSON list")
                    except (OSError, json.JSONDecodeError) as exc:
                        last_read_err = exc
                    if attempt < 2:
                        time.sleep(0.08 * (attempt + 1))
                if not loaded_ok:
                    raise RuntimeError(
                        f"读取现有 Nonoka library.json 失败，已中止写入以防覆盖原有工程：{last_read_err}"
                    )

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

        def _merge_entry(existing: dict[str, Any]) -> dict[str, Any]:
            merged_new = dict(new_entry)
            merged_new["addedAt"] = int(existing.get("addedAt") or now_ms)
            if "cached" in existing:
                merged_new["cached"] = bool(existing.get("cached"))
            if probed_dur <= 0:
                if existing.get("duration") and final_dur <= 0:
                    merged_new["duration"] = existing["duration"]
                if existing.get("width") and existing.get("height"):
                    merged_new["width"] = existing["width"]
                    merged_new["height"] = existing["height"]
            return {**existing, **merged_new}

        # Prefer exact `id` match; only merge by `fingerprint` when the old entry does NOT own a separate document.json
        # so we never hijack an unrelated user-edited Nonoka project under a different media_id.
        result_entry: dict[str, Any] = new_entry
        replaced = False
        for idx, existing in enumerate(entries):
            if existing.get("id") == media_id:
                merged = _merge_entry(existing)
                entries[idx] = merged
                result_entry = merged
                replaced = True
                break
        if not replaced and fp:
            for idx, existing in enumerate(entries):
                if existing.get("fingerprint") == fp:
                    old_id = str(existing.get("id") or "")
                    old_has_doc = bool(old_id and (nonoka_data_dir / "documents" / old_id / "document.json").is_file())
                    if old_has_doc:
                        continue
                    merged = _merge_entry(existing)
                    entries[idx] = merged
                    result_entry = merged
                    replaced = True
                    break
        if not replaced:
            entries.insert(0, new_entry)

        _atomic_write_json_file(index_path, json.dumps(entries, ensure_ascii=False, indent=2) + "\n")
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

    with _LIBRARY_LOCK:
        if doc_path.is_file():
            try:
                existing = json.loads(doc_path.read_text(encoding="utf-8-sig"))
                payload["rev"] = int(existing.get("rev", 0)) + 1
                payload["created_at"] = str(existing.get("created_at") or now_iso)
            except (OSError, json.JSONDecodeError, ValueError):
                payload["rev"] = int(payload.get("rev", 0))
                payload.setdefault("created_at", now_iso)
        else:
            payload["rev"] = 0
            payload["created_at"] = now_iso
            _atomic_write_json_file(orig_path, json.dumps(payload, ensure_ascii=False, indent=2))

        _atomic_write_json_file(doc_path, json.dumps(payload, ensure_ascii=False, indent=2))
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
                                                from .nonoka_detector import is_nonoka_desktop_process_name

                                                for exe in p.glob("*nonoka*.exe"):
                                                    if is_nonoka_desktop_process_name(exe.name):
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
    all_targets: list[Any] = []
    seen_pids: set[int] = set()
    for proc in procs:
        try:
            children = proc.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            children = []
        for target in [*reversed(children), proc]:
            pid = getattr(target, "pid", None)
            if pid is not None and pid not in seen_pids:
                seen_pids.add(int(pid))
                all_targets.append(target)
    for target in all_targets:
        try:
            target.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _gone, alive = psutil.wait_procs(all_targets, timeout=max(0.5, float(timeout_sec)))
    for target in alive:
        try:
            target.kill()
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
