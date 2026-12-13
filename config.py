"""Application configuration and FastAPI initialization."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from platformdirs import user_data_path

BASE_DIR = Path(__file__).resolve().parent
APPLICATION_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else BASE_DIR
STATIC_DIR = BASE_DIR / "static"
COOKIES_FILE = (
    Path(os.getenv("SMD_COOKIES_FILE", str(APPLICATION_DIR / "cookies.txt"))).expanduser().resolve()
)


def _default_downloads_dir() -> Path:
    """Return a writable, predictable default music directory."""
    configured = os.getenv("SMD_DOWNLOADS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()

    home = Path.home()
    desktop = home / "Desktop"
    base = desktop if desktop.exists() else home / "Music"
    return (base / "SpotifyDownloads").resolve()


DOWNLOADS_DIR = _default_downloads_dir()

APP_DATA_DIR = (
    Path(
        os.getenv(
            "SMD_DATA_DIR",
            str(user_data_path("SpotifyMusicDownloader", appauthor=False)),
        )
    )
    .expanduser()
    .resolve()
)
CACHE_DIR = APP_DATA_DIR / "cache"
REPORTS_DIR = APP_DATA_DIR / "reports"

HOST = os.getenv("SMD_HOST", "127.0.0.1")
PORT = int(os.getenv("SMD_PORT", "8000"))
MAX_CONCURRENT_DOWNLOADS = max(1, int(os.getenv("SMD_CONCURRENCY", "3")))
MAX_PLAYLIST_TRACKS = max(1, int(os.getenv("SMD_MAX_TRACKS", "5000")))

LOCAL_ORIGINS = {
    f"http://127.0.0.1:{PORT}",
    f"http://localhost:{PORT}",
    f"http://[::1]:{PORT}",
}


def set_downloads_dir(path: Path) -> Path:
    """Validate and update the default directory for future jobs."""
    global DOWNLOADS_DIR
    resolved = path.expanduser().resolve()
    resolved.mkdir(exist_ok=True, parents=True)
    if not resolved.is_dir():
        raise NotADirectoryError(str(resolved))
    DOWNLOADS_DIR = resolved
    return DOWNLOADS_DIR


logging.basicConfig(
    level=os.getenv("SMD_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    for directory in (DOWNLOADS_DIR, CACHE_DIR, REPORTS_DIR):
        directory.mkdir(exist_ok=True, parents=True)
    try:
        yield
    finally:
        # Signal active workers before Uvicorn starts cancelling connections.
        # Imports here avoid a configuration/job-manager import cycle.
        from jobs import JOB_MANAGER

        cancelled = JOB_MANAGER.cancel_all()
        if cancelled:
            logging.getLogger(__name__).info("Stopping %s active download job(s)", cancelled)


app = FastAPI(
    title="Spotify Music Downloader",
    version="3.0.0-beta.2",
    description="Local Spotify metadata and audio matching application.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(LOCAL_ORIGINS),
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"],
)


@app.middleware("http")
async def enforce_local_browser_origin(request: Request, call_next):
    """Block browser CSRF/DNS-rebinding requests from non-local origins."""
    origin = request.headers.get("origin")
    if origin:
        parsed = urlparse(origin)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            return JSONResponse(
                status_code=403,
                content={"detail": "Origin is not allowed."},
            )
    return await call_next(request)
