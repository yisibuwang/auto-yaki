"""Redacted diagnostic bundle exporter (ZIP) for troubleshooting without leaking secrets."""

from __future__ import annotations

import io
import json
import platform
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import AppConfig
from ..db.repository import Repository
from .updater import APP_VERSION

_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "cookie",
    "authorization",
    "access_key",
)

_URL_CREDS_RE = re.compile(r"(https?|socks5h?)://([^:@\s/]+):([^@\s/]+)@", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{10,}", re.IGNORECASE)
_COOKIE_PAIR_RE = re.compile(r"\b(SESSDATA|bili_jct|DedeUserID|access_token|refresh_token)=([^;\s\"']+)", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,})\b")
_TELEGRAM_BOT_URL_RE = re.compile(r"(https?://api\.telegram\.org/bot)([^/\s\"']+)", re.IGNORECASE)
_WEBHOOK_TAIL_RE = re.compile(
    r"(https?://[^/\s]+/(?:api/webhooks/|open-apis/bot/v2/hook/|robot/send\?access_token=|cgi-bin/webhook/send\?key=))([^\s\"'&]+)",
    re.IGNORECASE,
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:access_token|sign|secret|key|token)=)([^&\s\"']+)",
    re.IGNORECASE,
)

MAX_LOG_TAIL_BYTES = 512 * 1024


def redact_text(text: str) -> str:
    """Mask tokens, webhook secrets, cookies, API keys, and proxy credentials in freeform text."""
    if not text:
        return ""
    out = _URL_CREDS_RE.sub(r"\1://***:***@", text)
    out = _BEARER_RE.sub(r"\1***REDACTED***", out)
    out = _COOKIE_PAIR_RE.sub(r"\1=***REDACTED***", out)
    out = _SK_KEY_RE.sub("***REDACTED_KEY***", out)
    out = _TELEGRAM_BOT_URL_RE.sub(r"\1***REDACTED***", out)
    out = _WEBHOOK_TAIL_RE.sub(r"\1***REDACTED***", out)
    out = _QUERY_SECRET_RE.sub(r"\1***REDACTED***", out)
    return out


def redact_webhook_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        if parsed.scheme and host:
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port_part = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://{host}{port_part}/***REDACTED***"
    except ValueError:
        pass
    return "***REDACTED***"


def redact_value(obj: Any, *, key_name: str = "") -> Any:
    """Recursively redact sensitive settings/payload fields while preserving diagnostic shape."""
    low_key = key_name.lower()
    if isinstance(obj, dict):
        return {str(k): redact_value(v, key_name=str(k)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_value(item, key_name=key_name) for item in obj]
    if isinstance(obj, str):
        if "webhook" in low_key and obj.strip():
            return redact_webhook_url(obj)
        if any(part in low_key for part in _SENSITIVE_KEY_PARTS) and obj.strip():
            # Preserve file paths like `cookies_file` while masking raw tokens/secrets
            if low_key.endswith("_file") or low_key.endswith("_path"):
                return Path(obj).name
            return "***REDACTED***"
        return redact_text(obj)
    return obj


def _read_tail_text(path: Path, max_bytes: int = MAX_LOG_TAIL_BYTES) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
        prefix = f"... [truncated to last {max_bytes // 1024} KB of {size // 1024} KB] ...\n" if size > max_bytes else ""
        return prefix + redact_text(raw.decode("utf-8", errors="replace"))
    except OSError:
        return ""


def build_diagnostics_zip(
    *,
    config: AppConfig,
    repo: Repository,
    system_snapshot: dict[str, Any],
    recent_events: list[dict[str, Any]],
) -> tuple[bytes, str]:
    """Build a sanitized ZIP archive containing system snapshot, recent jobs/events, and desktop log."""
    from ..pipeline.cleaner import DiskCleaner
    from ..pipeline.upload_orchestrator import resolve_retry_config, resolve_timeout_config

    now = datetime.now(timezone.utc)
    filename = f"auto-yaki-diagnostics-{now.strftime('%Y%m%d-%H%M%S')}.zip"

    videos = repo.list_videos(limit=50)
    video_entries: list[dict[str, Any]] = []
    for v in videos:
        runs = repo.list_task_runs(v.id)
        video_entries.append(
            {
                "video": redact_value(v.model_dump()),
                "runs": [redact_value(r.model_dump()) for r in runs[:20]],
            }
        )

    storage = DiskCleaner(repo, config.videos_dir).summarize()
    summary_payload: dict[str, Any] = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "app_version": APP_VERSION,
        "os": platform.platform(),
        "python": sys.version,
        "system": redact_value(system_snapshot),
        "timeouts": resolve_timeout_config(repo),
        "retry": resolve_retry_config(repo),
        "settings": redact_value(repo.get_all_settings()),
        "storage_totals": {
            "total_bytes": storage.total_bytes,
            "raw_media_bytes": storage.raw_media_bytes,
            "rendered_bytes": storage.rendered_bytes,
            "archive_bytes": storage.archive_bytes,
            "reclaimable_bytes": storage.reclaimable_bytes,
            "policy": storage.policy.model_dump(),
        },
        "vtubers": [redact_value(v.model_dump()) for v in repo.list_vtubers()],
        "recent_videos": video_entries,
        "recent_events": redact_value(recent_events[-200:]),
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "summary.json",
            json.dumps(summary_payload, ensure_ascii=False, indent=2),
        )
        desktop_log = _read_tail_text(config.logs_dir / "desktop.log")
        if desktop_log:
            zf.writestr("desktop.log", desktop_log)
        else:
            zf.writestr("desktop.log", "(no desktop.log found in data/logs/)\n")
        zf.writestr(
            "README.txt",
            (
                "Auto-Yaki 诊断日志包（已自动脱敏）\n"
                "====================================\n"
                "- 本压缩包不包含任何 Cookies 文件、API Key、Webhook 密钥或数据库原文件。\n"
                "- summary.json: 系统环境、外部引擎检测状态、最近 50 条任务与阶段历史、最近 200 条实时事件。\n"
                "- desktop.log: 桌面端运行日志末尾（已脱敏）。\n"
            ),
        )
    return buf.getvalue(), filename
