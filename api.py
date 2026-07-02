"""Validated REST and WebSocket API for metadata and download jobs."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import platform
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from fastapi import HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import ValidationError

import config
from audio_providers import preview_candidates, runtime_status
from cache_store import PersistentTTLCache
from config import app
from downloader import download_by_url, download_track
from jobs import JOB_MANAGER
from models import (
    DownloadOutcome,
    DownloadRequest,
    FetchMode,
    ParachuteRequest,
    PlaylistRequest,
    PreviewRequest,
    RetryAction,
    TrackInfo,
)
from playlist_utils import create_m3u8
from spotify_utils import SpotifyFetchError, fetch_playlist_tracks
from utils import render_output_name, safe_child_path

logger = logging.getLogger(__name__)
PLAYLIST_CACHE = PersistentTTLCache(
    config.CACHE_DIR / "playlists.json",
    ttl_seconds=30 * 60,
    max_items=100,
)


def _fetch_with_chosic(url: str):
    """Import Selenium only when the optional emergency fallback is used."""
    try:
        from chosic_scraper import fetch_playlist_tracks_chosic
    except ImportError as exc:
        raise RuntimeError(
            "Для резервного режима Chosic установите selenium и webdriver-manager."
        ) from exc
    return fetch_playlist_tracks_chosic(url)


class LockedWebSocket:
    """Serialize concurrent worker messages over one WebSocket."""

    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self._lock = asyncio.Lock()

    async def send_json(self, data: Any) -> None:
        async with self._lock:
            await self.websocket.send_json(data)


def _cache_key(request: PlaylistRequest) -> str:
    raw = f"v3|{request.fetch_mode.value}|{request.url}".encode()
    return hashlib.sha256(raw).hexdigest()


async def _enrich_missing_covers(tracks: list[dict[str, Any]]) -> None:
    semaphore = asyncio.Semaphore(8)
    timeout = aiohttp.ClientTimeout(total=12)

    async def fetch_cover(session: aiohttp.ClientSession, track: dict[str, Any]) -> None:
        if track.get("cover_url"):
            return
        async with semaphore:
            track_id = str(track.get("id") or "")
            if len(track_id) == 22 and track_id.isalnum():
                try:
                    async with session.get(
                        "https://open.spotify.com/oembed",
                        params={"url": f"spotify:track:{track_id}"},
                    ) as response:
                        if response.status == 200:
                            data = await response.json()
                            if data.get("thumbnail_url"):
                                track["cover_url"] = data["thumbnail_url"]
                                return
                except (TimeoutError, aiohttp.ClientError):
                    pass

            query = f"{track.get('artist', '')} {track.get('title', '')}".strip()
            try:
                async with session.get(
                    "https://api.deezer.com/search",
                    params={"q": query, "limit": 1},
                ) as response:
                    if response.status != 200:
                        return
                    data = await response.json()
                    items = data.get("data") or []
                    if items:
                        album = items[0].get("album") or {}
                        track["cover_url"] = (
                            album.get("cover_xl")
                            or album.get("cover_big")
                            or album.get("cover")
                            or ""
                        )
            except (TimeoutError, aiohttp.ClientError):
                logger.debug("Cover enrichment failed for %s", query)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        await asyncio.gather(*(fetch_cover(session, track) for track in tracks))


@app.post("/api/fetch_playlist")
async def api_fetch_playlist(request: PlaylistRequest) -> dict[str, Any]:
    """Fetch a full Spotify track/album/playlist with a persistent TTL cache."""
    key = _cache_key(request)
    if not request.refresh:
        cached = PLAYLIST_CACHE.get(key)
        if isinstance(cached, dict):
            return {**cached, "cached": True}

    try:
        if request.fetch_mode == FetchMode.CHOSIC:
            if "/playlist/" not in request.url:
                raise HTTPException(
                    status_code=400,
                    detail="Chosic поддерживает только ссылки на плейлисты.",
                )
            result = await asyncio.to_thread(_fetch_with_chosic, request.url)
        else:
            # The paginated Spotify client is now the normal and combo path.
            # Chosic remains an emergency fallback instead of a mandatory browser.
            try:
                result = await asyncio.to_thread(fetch_playlist_tracks, request.url)
            except SpotifyFetchError:
                if request.fetch_mode != FetchMode.COMBO or "/playlist/" not in request.url:
                    raise
                logger.warning("Spotify failed; using Chosic fallback")
                result = await asyncio.to_thread(_fetch_with_chosic, request.url)
    except HTTPException:
        raise
    except SpotifyFetchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Playlist fetch failed")
        raise HTTPException(
            status_code=502,
            detail=f"Не удалось получить данные плейлиста: {exc}",
        ) from exc

    playlist_name, playlist_image, playlist_owner, tracks = result
    await _enrich_missing_covers(tracks)
    response = {
        "playlist_name": playlist_name,
        "playlist_image": playlist_image,
        "playlist_owner": playlist_owner,
        "total_tracks": len(tracks),
        "tracks": tracks,
        "cached": False,
    }
    PLAYLIST_CACHE.set(key, response)
    return response


@app.post("/api/preview_matches")
async def api_preview_matches(request: PreviewRequest) -> dict[str, Any]:
    """Preview ranked audio matches before committing to a download."""
    semaphore = asyncio.Semaphore(3)

    async def preview(track: TrackInfo) -> dict[str, Any]:
        async with semaphore:
            candidates = await preview_candidates(track, request.services)
            return {
                "track_id": track.id,
                "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
            }

    matches = await asyncio.gather(*(preview(track) for track in request.tracks))
    return {"matches": matches}


@app.get("/api/download_file/{filename:path}")
async def api_download_file(
    filename: str,
    job_id: str = Query(default="", max_length=64),
) -> FileResponse:
    """Return only a validated MP3 contained in the selected job directory."""
    base = config.DOWNLOADS_DIR
    if job_id:
        job = JOB_MANAGER.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Задание не найдено.")
        base = job.output_dir
    try:
        path = safe_child_path(base, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not path.is_file() or path.suffix.casefold() != ".mp3":
        raise HTTPException(status_code=404, detail="MP3-файл не найден.")
    return FileResponse(
        path=str(path),
        filename=path.name,
        media_type="audio/mpeg",
    )


@app.post("/api/select_folder")
async def api_select_folder() -> dict[str, str]:
    """Open the local native directory picker for future jobs."""

    def select_dir() -> str:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            return filedialog.askdirectory(title="Выберите папку для сохранения музыки")
        finally:
            root.destroy()

    try:
        selected = await asyncio.to_thread(select_dir)
    except Exception as exc:
        logger.exception("Native folder picker failed")
        raise HTTPException(
            status_code=500,
            detail=f"Не удалось открыть выбор папки: {exc}",
        ) from exc
    if selected:
        directory = config.set_downloads_dir(Path(selected))
        return {"status": "success", "folder": str(directory)}
    return {"status": "cancelled", "folder": str(config.DOWNLOADS_DIR)}


@app.get("/api/system")
async def api_system_status() -> dict[str, Any]:
    """Return runtime diagnostics without exposing secrets."""
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        **runtime_status(),
        "chrome": shutil.which("chrome") or shutil.which("msedge"),
        "version": app.version,
    }


@app.get("/api/jobs/{job_id}")
async def api_job_status(job_id: str) -> dict[str, Any]:
    job = JOB_MANAGER.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задание не найдено.")
    return job.report()


@app.post("/api/jobs/{job_id}/cancel")
async def api_cancel_job(job_id: str) -> dict[str, Any]:
    job = JOB_MANAGER.cancel(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задание не найдено.")
    return job.summary()


@app.get("/api/jobs/{job_id}/report")
async def api_download_report(job_id: str) -> FileResponse:
    job = JOB_MANAGER.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задание не найдено.")
    path = job.save_report(config.REPORTS_DIR)
    return FileResponse(
        str(path),
        filename=f"spotify-download-report-{job_id}.json",
        media_type="application/json",
    )


def _origin_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {
        "127.0.0.1",
        "localhost",
        "::1",
    }


@app.websocket("/ws/download")
async def ws_download(websocket: WebSocket) -> None:
    """Run an isolated, cancellable download job."""
    if not _origin_allowed(websocket):
        await websocket.close(code=1008, reason="Origin is not allowed")
        return
    await websocket.accept()
    locked = LockedWebSocket(websocket)
    job = None
    monitor_task: asyncio.Task[None] | None = None

    try:
        try:
            request = DownloadRequest.model_validate(await websocket.receive_json())
        except ValidationError as exc:
            await locked.send_json({"error": "Некорректное задание.", "details": exc.errors()})
            await websocket.close(code=1008)
            return

        output_snapshot = config.DOWNLOADS_DIR.resolve()
        job = JOB_MANAGER.create(output_snapshot, len(request.tracks))
        job.start()
        await locked.send_json({"status": "job_started", **job.summary()})

        async def monitor_client() -> None:
            try:
                while True:
                    message = await websocket.receive_json()
                    if message.get("action") == "cancel":
                        job.cancel()
            except WebSocketDisconnect:
                job.cancel()
            except RuntimeError:
                job.cancel()

        monitor_task = asyncio.create_task(monitor_client())
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DOWNLOADS)
        processed_indices: set[int] = set()
        results_by_index: dict[int, DownloadOutcome] = {}

        async def worker(track: TrackInfo, index: int) -> None:
            async with semaphore:
                if job.cancel_event.is_set():
                    return
                outcome = await download_track(
                    track,
                    locked,  # type: ignore[arg-type]
                    index,
                    request.services,
                    request.use_parachute,
                    output_dir=job.output_dir,
                    overwrite=request.overwrite,
                    output_template=request.output_template,
                    min_confidence=request.min_confidence,
                    bitrate=request.bitrate.value,
                    embed_lyrics=request.embed_lyrics,
                    generate_lrc=request.generate_lrc,
                    cancel_event=job.cancel_event,
                    job_id=job.id,
                )
                job.record(outcome)
                results_by_index[index] = outcome
                processed_indices.add(index)
                job.add_event(
                    {
                        "track_id": track.id,
                        "status": outcome.status,
                        "error": outcome.error,
                    }
                )

        await asyncio.gather(*(worker(track, index) for index, track in enumerate(request.tracks)))
        if job.cancel_event.is_set():
            for index, track in enumerate(request.tracks):
                if index not in processed_indices:
                    job.record(
                        DownloadOutcome(
                            track_id=track.id,
                            status="cancelled",
                            error="Задание отменено до начала загрузки.",
                        )
                    )
        m3u_filename = ""
        if request.create_m3u:
            ordered = [
                (track, results_by_index[index])
                for index, track in enumerate(request.tracks)
                if index in results_by_index
            ]
            playlist_name = request.tracks[0].playlist_name or "Spotify Playlist"
            m3u = await asyncio.to_thread(
                create_m3u8,
                job.output_dir,
                playlist_name,
                ordered,
            )
            if m3u:
                m3u_filename = m3u.name
                job.add_event({"status": "m3u_created", "filename": m3u.name})
        job.finish()
        job.save_report(config.REPORTS_DIR)
        await locked.send_json(
            {
                "status": "all_done",
                **job.summary(),
                "m3u_filename": m3u_filename,
            }
        )
    except WebSocketDisconnect:
        if job:
            job.cancel()
    except Exception as exc:
        logger.exception("Download WebSocket failed")
        if job:
            job.cancel()
        try:
            await locked.send_json({"error": str(exc)})
        except Exception:
            pass
    finally:
        if monitor_task:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)


@app.websocket("/ws/parachute")
async def ws_parachute(websocket: WebSocket) -> None:
    """Retry a low-confidence match or use an explicit public URL."""
    if not _origin_allowed(websocket):
        await websocket.close(code=1008, reason="Origin is not allowed")
        return
    await websocket.accept()
    locked = LockedWebSocket(websocket)

    try:
        while True:
            try:
                request = ParachuteRequest.model_validate(await websocket.receive_json())
            except ValidationError as exc:
                await locked.send_json({"error": "Некорректные данные.", "details": exc.errors()})
                continue

            output_dir = config.DOWNLOADS_DIR
            if request.job_id:
                job = JOB_MANAGER.get(request.job_id)
                if job:
                    output_dir = job.output_dir

            track = request.track.model_copy(deep=True)
            if request.custom_artist.strip():
                track.artist = request.custom_artist.strip()
                track.artists = [part.strip() for part in track.artist.split(",") if part.strip()]
            if request.custom_title.strip():
                track.title = request.custom_title.strip()

            if request.action == RetryAction.RETRY:
                outcome = await download_track(
                    track,
                    locked,  # type: ignore[arg-type]
                    0,
                    request.services,
                    False,
                    output_dir=output_dir,
                    overwrite=request.overwrite,
                    output_template=request.output_template,
                    job_id=request.job_id,
                    bitrate=request.bitrate.value,
                    embed_lyrics=request.embed_lyrics,
                    generate_lrc=request.generate_lrc,
                )
            else:
                if not request.url.strip():
                    await locked.send_json(
                        {
                            "track_id": track.id,
                            "status": "error",
                            "error": "URL не указан.",
                        }
                    )
                    continue
                outcome = await download_by_url(
                    track,
                    request.url,
                    locked,  # type: ignore[arg-type]
                    output_dir=output_dir,
                    overwrite=request.overwrite,
                    output_template=request.output_template,
                    job_id=request.job_id,
                    bitrate=request.bitrate.value,
                    embed_lyrics=request.embed_lyrics,
                    generate_lrc=request.generate_lrc,
                )

            if outcome.status == "done":
                old_name = render_output_name(request.output_template, request.track)
                old_parachute = output_dir / "парашут" / f"{old_name}.mp3"
                old_parachute.unlink(missing_ok=True)
    except WebSocketDisconnect:
        logger.info("Parachute WebSocket disconnected")
    except Exception as exc:
        logger.exception("Parachute WebSocket failed")
        try:
            await locked.send_json({"error": str(exc)})
        except Exception:
            pass
