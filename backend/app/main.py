"""FastAPI Core Daemon application factory, SPA static serving, and CLI entrypoint."""

from __future__ import annotations

import re
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.IGNORECASE)

from .adapters.nonoka_sidecar import NonokaSessionManager
from .api.routes import create_router
from .config import AppConfig
from .db.database import Database
from .db.repository import Repository
from .pipeline.avatar import backfill_missing_avatars
from .pipeline.tool_installer import resolve_tool_executable
from .system.autostart import AutostartManager
from .system.proxy import resolve_effective_proxy
from .system.updater import AppUpdateManager
from .worker.recovery import recover_interrupted_tasks
from .worker.runner import EventHub, SerialWorker
from .worker.scheduler import PollScheduler


def resolve_frontend_dist() -> Path | None:
    """Locate compiled MD3 frontend bundle (both dev checkout and PyInstaller frozen build)."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "frontend_dist")
    candidates.append(Path(__file__).resolve().parents[2] / "frontend" / "dist")
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    return None


def create_app(
    config: AppConfig | None = None,
    *,
    start_background: bool = True,
    frontend_dist: Path | None = None,
) -> FastAPI:
    cfg = config or AppConfig()
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    repo = Repository(db)
    events = EventHub()
    nonoka_sessions = NonokaSessionManager()
    worker = SerialWorker(cfg, repo, events, nonoka_sessions=nonoka_sessions)
    scheduler = PollScheduler(cfg, repo, events)
    autostart = AutostartManager()
    updater = AppUpdateManager(
        logs_dir=cfg.logs_dir,
        events=events,
        is_busy_fn=lambda: bool(
            (snap := worker.snapshot()).get("active_video_id") is not None or snap.get("active_upload") is not None
        ),
    )

    avatar_stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        recovered = recover_interrupted_tasks(repo)
        if recovered:
            events.publish("worker.recovered", recovered)
        if start_background:
            worker.start()
            scheduler.start()
            scheduler.trigger_startup_poll_async(delay_sec=2.5, stop_event=avatar_stop)

            def _backfill_avatars() -> None:
                try:
                    backfill_missing_avatars(
                        repo=repo,
                        avatars_dir=cfg.avatars_dir,
                        proxy_resolver=lambda: resolve_effective_proxy(repo),
                        yt_dlp_resolver=lambda: resolve_tool_executable(
                            "yt-dlp", cfg.tools_dir, str((repo.get_setting("download", {}) or {}).get("yt_dlp_bin") or "")
                        ) or "",
                        on_updated=lambda vid: events.publish("vtuber.avatar_updated", {"vtuber_id": vid}),
                        stop_event=avatar_stop,
                    )
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=_backfill_avatars, name="avatar-backfill", daemon=True).start()
        try:
            yield
        finally:
            avatar_stop.set()
            events.close()
            scheduler.stop()
            worker.stop()
            nonoka_sessions.shutdown()

    app = FastAPI(title="Auto-Yaki Core Daemon", version="1.3.0", lifespan=lifespan)

    @app.middleware("http")
    async def _loopback_origin_guard(request: Request, call_next):
        origin = (request.headers.get("origin") or "").strip()
        if origin and not _LOOPBACK_ORIGIN_RE.match(origin):
            return JSONResponse(
                status_code=403,
                content={"detail": "拒绝来自非本机回环源的跨站请求"},
            )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(
        create_router(
            cfg,
            repo,
            worker,
            scheduler,
            events,
            autostart=autostart,
            nonoka_sessions=nonoka_sessions,
            updater=updater,
            enable_background_avatar_sync=start_background,
        )
    )
    app.state.config = cfg
    app.state.repo = repo
    app.state.worker = worker
    app.state.scheduler = scheduler
    app.state.events = events
    app.state.autostart = autostart
    app.state.nonoka_sessions = nonoka_sessions
    app.state.updater = updater

    dist_dir = frontend_dist if frontend_dist is not None else resolve_frontend_dist()
    if dist_dir is not None and (dist_dir / "index.html").is_file():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

        index_html = dist_dir / "index.html"

        @app.get("/", include_in_schema=False)
        def serve_root() -> FileResponse:
            return FileResponse(index_html)

        resolved_dist = dist_dir.resolve()

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            if full_path.startswith(("api/", "ws/")):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (resolved_dist / full_path).resolve()
            if candidate.is_file() and resolved_dist in candidate.parents:
                return FileResponse(candidate)
            return FileResponse(index_html)

    return app


def main() -> None:
    cfg = AppConfig()
    uvicorn.run(
        create_app(cfg, start_background=True),
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
