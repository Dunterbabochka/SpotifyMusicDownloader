"""Validated REST and WebSocket API for metadata and download jobs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import platform
import shutil
import sys
import time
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
from jobs import JOB_MANAGER, DownloadJob
from matching import is_candidate_eligible
from media_utils import get_embedded_spotify_url
from models import (
    DownloadOutcome,
    DownloadRequest,
    FetchMode,
    ParachuteRequest,
    PlaylistRequest,
    PlaylistSnapshot,
    PreviewRequest,
    RetryAction,
    TrackInfo,
)
from playlist_utils import create_m3u8
from spotify_search import search_playlists
from spotify_utils import (
    Collection,
    SpotifyFetchError,
    fetch_page_tracks,
    fetch_playlist_tracks,
)
from utils import render_output_name, safe_child_path, validate_spotify_url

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
        self.row_index: int | None = None
        self._lock = asyncio.Lock()

    async def send_json(self, data: Any) -> None:
        async with self._lock:
            if self.row_index is not None:
                data = {**data, "row_index": self.row_index}
            await self.websocket.send_json(data)


def _job_event(event_status: str, summary: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Keep the WebSocket event name separate from the job lifecycle status."""
    return {
        **summary,
        **extra,
        "job_status": summary.get("status"),
        "status": event_status,
    }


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
                except (
                    TimeoutError,
                    aiohttp.ClientError,
                    ValueError,
                    AttributeError,
                    IndexError,
                    TypeError,
                    KeyError,
                ):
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
            except (
                TimeoutError,
                aiohttp.ClientError,
                ValueError,
                AttributeError,
                IndexError,
                TypeError,
                KeyError,
            ):
                logger.debug("Cover enrichment failed for %s", query)

    missing = [track for track in tracks if not track.get("cover_url")]
    if not missing:
        return
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(*(fetch_cover(session, track) for track in missing[:48]))
        except TimeoutError:
            logger.info("Continuing without some album covers")


def _valid_cached(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("tracks"), list)
        and bool(value["tracks"])
        and all(
            isinstance(item, dict) and item.get("title") and item.get("id")
            for item in value["tracks"]
        )
    )


@app.get("/api/recent")
def api_recent() -> list[dict]:
    """List locally stored collections without returning thousands of track records."""
    recent = {}
    for value in PLAYLIST_CACHE.recent_values():
        if not isinstance(value, dict) or not value.get("url"):
            continue
        try:
            url = validate_spotify_url(value["url"])
            mode = FetchMode(value["fetch_mode"])
        except (ValueError, KeyError):
            continue
        if url not in recent and _valid_cached(value):
            recent[url] = {
                "url": url,
                "fetch_mode": mode,
                "playlist_name": value.get("playlist_name"),
                "playlist_owner": value.get("playlist_owner"),
                "total_tracks": len(value["tracks"]),
                "fetched_at": value.get("fetched_at"),
                "partial": bool(value.get("partial")),
            }
    return list(recent.values())


@app.get("/api/search_playlists")
async def api_search_playlists(q: str = Query(min_length=2, max_length=150)) -> list[dict]:
    query = " ".join(q.split())
    if len(query) < 2 or "://" in query or query.lower().startswith("spotify:"):
        raise HTTPException(400, "Введите название плейлиста.")
    try:
        return await asyncio.wait_for(asyncio.to_thread(search_playlists, query), timeout=30)
    except Exception as exc:
        logger.debug("Spotify catalog search failed", exc_info=True)
        raise HTTPException(
            503, "Поиск Spotify сейчас недоступен. Вставьте ссылку или выберите сохранённый список."
        ) from exc


async def _resolve_collection(request: PlaylistRequest) -> Collection:
    playlist = "/playlist/" in request.url
    if not playlist and request.fetch_mode == FetchMode.CHOSIC:
        raise HTTPException(400, "Chosic поддерживает только ссылки на плейлисты.")

    best = None
    if request.fetch_mode != FetchMode.CHOSIC:
        try:
            best = await asyncio.wait_for(asyncio.to_thread(fetch_page_tracks, request.url), 16)
            if not best.partial:
                return best
        except Exception:
            logger.debug("No complete public Spotify page", exc_info=True)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(fetch_playlist_tracks, request.url), 30
            )
            if not best or len(result.tracks) >= len(best.tracks):
                if best and best.total and best.total > len(result.tracks):
                    result.total = best.total
                    result.partial = True
                best = result
            if not best.partial:
                return best
        except (TimeoutError, SpotifyFetchError):
            logger.debug("Spotify pagination failed", exc_info=True)

    if playlist and request.fetch_mode != FetchMode.SPOTIFY_SCRAPER:
        try:
            name, image, owner, tracks = await asyncio.wait_for(
                asyncio.to_thread(_fetch_with_chosic, request.url), 45
            )
            if tracks and (not best or len(tracks) > len(best.tracks)):
                total = best.total if best else None
                return Collection(
                    best.name if best else name,
                    image or (best.image if best else ""),
                    best.owner if best else owner,
                    tracks,
                    "chosic",
                    total,
                    bool(total and total > len(tracks)),
                )
        except Exception:
            logger.debug("Chosic unavailable", exc_info=True)
    if best:
        return best
    raise SpotifyFetchError(
        "Не удалось прочитать список. Проверьте сеть и убедитесь, что ссылка открывается без входа в Spotify."
        if request.fetch_mode != FetchMode.CHOSIC
        else "Не удалось открыть список через Chosic. Проверьте доступность Chrome или смените режим."
    )


@app.post("/api/open_snapshot")
def api_open_snapshot(snapshot: PlaylistSnapshot) -> dict[str, Any]:
    return {
        **snapshot.model_dump(),
        "source": "file",
        "total_tracks": len(snapshot.tracks),
        "playlist_image": "",
    }


@app.post("/api/fetch_playlist")
async def api_fetch_playlist(request: PlaylistRequest) -> dict[str, Any]:
    key = _cache_key(request)
    cached = await asyncio.to_thread(PLAYLIST_CACHE.get, key, allow_expired=True)
    if not _valid_cached(cached):
        cached = None
    if request.offline and not cached:
        raise HTTPException(404, "Сохранённая копия не найдена. Обновите список по ссылке.")
    if cached and (request.offline or (not request.refresh and PLAYLIST_CACHE.get(key))):
        return {**cached, "url": request.url, "cached": True, "offline": request.offline}

    try:
        result = await _resolve_collection(request)
    except SpotifyFetchError as exc:
        if cached:
            return {**cached, "cached": True, "stale": True, "url": request.url}
        raise HTTPException(502, str(exc)) from exc

    if (
        result.partial
        and cached
        and not cached.get("partial")
        and len(cached["tracks"]) > len(result.tracks)
    ):
        return {**cached, "cached": True, "stale": True, "url": request.url}
    await _enrich_missing_covers(result.tracks)
    response = {
        "url": request.url,
        "fetch_mode": request.fetch_mode.value,
        "source": result.source,
        "fetched_at": int(time.time()),
        "playlist_name": result.name,
        "playlist_image": result.image,
        "playlist_owner": result.owner,
        "total_tracks": len(result.tracks),
        "expected_tracks": result.total,
        "partial": result.partial,
        "tracks": result.tracks,
        "cached": False,
    }
    await asyncio.to_thread(PLAYLIST_CACHE.set, key, response)
    return response


@app.post("/api/preview_matches")
async def api_preview_matches(request: PreviewRequest) -> dict[str, Any]:
    """Preview ranked audio matches before committing to a download."""
    semaphore = asyncio.Semaphore(3)

    async def preview(track: TrackInfo) -> dict[str, Any]:
        async with semaphore:
            try:
                candidates = await preview_candidates(track, request.services)
            except Exception:
                logger.warning("Cannot preview track %s", track.id, exc_info=True)
                return {"track_id": track.id, "candidates": [], "error": "Источник не ответил."}
            return {
                "track_id": track.id,
                "candidates": [
                    {
                        **candidate.model_dump(mode="json"),
                        "eligible": is_candidate_eligible(track, candidate, request.min_confidence),
                    }
                    for candidate in candidates
                ],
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
        "max_tracks": config.MAX_PLAYLIST_TRACKS,
    }


@app.get("/api/jobs/{job_id}")
async def api_job_status(job_id: str) -> dict[str, Any]:
    job = JOB_MANAGER.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задание не найдено.")
    return await asyncio.to_thread(job.report)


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
    try:
        path = await asyncio.to_thread(job.save_report, config.REPORTS_DIR)
    except OSError as exc:
        raise HTTPException(
            503, "Не удалось записать отчёт. Проверьте права и свободное место."
        ) from exc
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


async def _save_progress(job: DownloadJob) -> bool:
    try:
        await asyncio.to_thread(job.save_report, config.REPORTS_DIR)
        return True
    except OSError:
        logger.warning("Cannot persist job report %s", job.id, exc_info=True)
        return False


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
        except (ValidationError, json.JSONDecodeError) as exc:
            details = (
                exc.errors(include_context=False, include_input=False)
                if isinstance(exc, ValidationError)
                else []
            )
            await locked.send_json({"error": "Некорректное задание.", "details": details})
            await websocket.close(code=1008)
            return

        output_snapshot = config.DOWNLOADS_DIR.resolve()
        runtime = runtime_status()
        job = JOB_MANAGER.create(
            output_snapshot,
            len(request.tracks),
            settings=request.model_dump(mode="json", exclude={"tracks"}),
            metadata={
                "application_version": app.version,
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "ffmpeg_available": bool(runtime.get("ffmpeg")),
                "deno_available": bool(runtime.get("deno")),
                "cookies_configured": bool(runtime.get("cookies")),
            },
        )
        job.start()
        await locked.send_json(_job_event("job_started", job.summary()))

        async def monitor_client() -> None:
            try:
                while True:
                    message = await websocket.receive_json()
                    if isinstance(message, dict) and message.get("action") == "cancel":
                        job.cancel()
            except (WebSocketDisconnect, RuntimeError, json.JSONDecodeError):
                job.cancel()

        monitor_task = asyncio.create_task(monitor_client())
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DOWNLOADS)
        last_snapshot = 0.0
        warnings = []
        results_by_index: dict[int, DownloadOutcome] = {}

        async def worker(track: TrackInfo, index: int) -> None:
            nonlocal last_snapshot
            async with semaphore:
                if job.cancel_event.is_set():
                    return
                try:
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
                        require_audio_match=request.require_audio_match,
                        cancel_event=job.cancel_event,
                        job_id=job.id,
                    )
                except Exception:
                    logger.exception("Track worker %d failed", index)
                    outcome = DownloadOutcome(
                        track_id=track.id,
                        target=track,
                        index=index,
                        status="error",
                        error="Сбой обработки трека. Проверьте папку загрузок.",
                    )
                    try:
                        await locked.send_json(outcome.model_dump(mode="json", exclude={"target"}))
                    except (WebSocketDisconnect, RuntimeError, OSError):
                        job.cancel()
                job.record(outcome)
                results_by_index[index] = outcome
                job.add_event(
                    {
                        "track_id": track.id,
                        "status": outcome.status,
                        "error": outcome.error,
                    }
                )
                # Full JSON snapshots grow with every track. Batch disk writes on large lists.
                now = time.monotonic()
                if job.total <= 25 or now - last_snapshot >= 10:
                    last_snapshot = now
                    await _save_progress(job)

        await asyncio.gather(*(worker(track, index) for index, track in enumerate(request.tracks)))
        logger.info(
            "Download job %s: track workers finished (%s/%s)",
            job.id,
            len(results_by_index),
            len(request.tracks),
        )
        if job.cancel_event.is_set():
            for index, track in enumerate(request.tracks):
                if index not in results_by_index:
                    job.record(
                        DownloadOutcome(
                            track_id=track.id,
                            status="cancelled",
                            index=index,
                            target=track,
                            selection_reason="Задание отменено до начала обработки трека.",
                            error="Задание отменено до начала загрузки.",
                        )
                    )
        final_summary = job.summary()
        if any(outcome.diagnostics.get("warnings") for outcome in results_by_index.values()):
            warnings.append("Не все файлы LRC или записи архива сохранены. Подробности в отчёте.")
        job.add_event(
            {
                "status": "finalizing",
                "processed": final_summary["processed"],
                "total": final_summary["total"],
            }
        )
        await locked.send_json(
            {
                "status": "finalizing",
                "job_id": job.id,
                "processed": final_summary["processed"],
                "total": final_summary["total"],
                "progress": 100,
            }
        )
        m3u_filename = ""
        if request.create_m3u:
            logger.info("Download job %s: creating M3U8 playlist", job.id)
            ordered = [
                (track, results_by_index[index])
                for index, track in enumerate(request.tracks)
                if index in results_by_index
            ]
            playlist_name = request.tracks[0].playlist_name or "Spotify Playlist"
            try:
                m3u = await asyncio.to_thread(create_m3u8, job.output_dir, playlist_name, ordered)
            except OSError:
                logger.warning("Cannot create playlist", exc_info=True)
                m3u = None
                warnings.append("Не удалось сохранить файл M3U8.")
            if m3u:
                m3u_filename = m3u.name
                job.add_event({"status": "m3u_created", "filename": m3u.name})
        job.finish()
        logger.info("Download job %s: saving final diagnostic report", job.id)
        if not await _save_progress(job):
            warnings.append("Не удалось сохранить отчёт на диск.")
        final_summary = job.summary()
        logger.info(
            "Download job %s completed: %s successful, %s failed, %s cancelled",
            job.id,
            final_summary["success"],
            final_summary["failed"],
            final_summary["cancelled"],
        )
        await locked.send_json(
            _job_event(
                "all_done",
                final_summary,
                m3u_filename=m3u_filename,
                warnings=warnings,
            )
        )
    except WebSocketDisconnect:
        logger.info("Download client disconnected")
    except Exception:
        logger.exception("Download WebSocket failed")
        try:
            await locked.send_json({"error": "Задание прервано. Проверьте журнал программы."})
        except Exception:
            pass
    finally:
        if monitor_task:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
        if job and job.finished_at is None:
            job.cancel()
            job.finish()
            await _save_progress(job)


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
            except (ValidationError, json.JSONDecodeError) as exc:
                details = (
                    exc.errors(include_context=False, include_input=False)
                    if isinstance(exc, ValidationError)
                    else []
                )
                await locked.send_json({"error": "Некорректные данные.", "details": details})
                continue

            locked.row_index = request.row_index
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
                    require_audio_match=request.require_audio_match,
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
                    require_audio_match=request.require_audio_match,
                )

            if outcome.status == "done" and request.track.spotify_url:
                old_name = render_output_name(request.output_template, request.track)
                old_parachute = output_dir / "парашут" / f"{old_name}.mp3"
                if (
                    old_parachute.is_file()
                    and await asyncio.to_thread(get_embedded_spotify_url, old_parachute)
                    == request.track.spotify_url
                ):
                    old_parachute.unlink(missing_ok=True)
    except WebSocketDisconnect:
        logger.info("Parachute WebSocket disconnected")
    except Exception as exc:
        logger.exception("Parachute WebSocket failed")
        try:
            await locked.send_json({"error": str(exc)})
        except Exception:
            pass
