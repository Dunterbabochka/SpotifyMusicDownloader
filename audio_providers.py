"""Extensible audio providers and spotDL-inspired candidate selection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import yt_dlp

import config
from cache_store import PersistentTTLCache
from matching import rank_candidates
from models import AudioService, CandidateInfo, TrackInfo
from utils import parse_duration_str, sanitize_search_query

logger = logging.getLogger(__name__)
SEARCH_CACHE = PersistentTTLCache(
    config.CACHE_DIR / "audio-searches.json",
    ttl_seconds=6 * 60 * 60,
    max_items=1000,
)


def _candidate_key(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if host in {"youtube.com", "www.youtube.com", "music.youtube.com"}:
        video_id = parse_qs(parsed.query).get("v", [""])[0]
        if video_id:
            return f"youtube:{video_id}"
    if host == "youtu.be" and parsed.path.strip("/"):
        return f"youtube:{parsed.path.strip('/')}"
    return url


class DownloadCancelled(RuntimeError):
    """Raised from a progress hook when a job is cancelled."""


def find_executable(name: str) -> str | None:
    candidates = [
        config.APPLICATION_DIR / f"{name}.exe",
        config.BASE_DIR / f"{name}.exe",
        config.APP_DATA_DIR / f"{name}.exe",
        Path.home() / ".spotdl" / f"{name}.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def runtime_status() -> dict[str, Any]:
    return {
        "ffmpeg": find_executable("ffmpeg"),
        "deno": find_executable("deno"),
        "cookies": str(config.COOKIES_FILE) if config.COOKIES_FILE.exists() else None,
        "downloads_dir": str(config.DOWNLOADS_DIR),
    }


class AudioProvider(ABC):
    name: str
    service: AudioService

    @abstractmethod
    async def candidates(self, track: TrackInfo) -> list[CandidateInfo]:
        """Return ranked candidates without downloading."""

    @abstractmethod
    async def download(
        self,
        candidate: CandidateInfo,
        output_path: Path,
        progress: dict[str, float],
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download a selected candidate to an MP3 path."""


class YtDlpAudioProvider(AudioProvider):
    def __init__(self, service: AudioService, bitrate: str = "192") -> None:
        if service not in {AudioService.YOUTUBE, AudioService.SOUNDCLOUD}:
            raise ValueError(f"Unsupported yt-dlp service: {service}")
        self.service = service
        self.name = "YouTube" if service == AudioService.YOUTUBE else "SoundCloud"
        self.bitrate = bitrate if bitrate in {"128", "192", "320"} else "192"
        self.search_diagnostics: dict[str, Any] = {}

    def _search_queries(self, track: TrackInfo) -> list[str]:
        artist = sanitize_search_query(track.artist)
        title = sanitize_search_query(track.title)
        if self.service == AudioService.YOUTUBE:
            queries = []
            if track.isrc:
                queries.append(f"ytsearch5:{track.isrc}")
            if track.explicit is True:
                queries.append(f"ytsearch8:{artist} - {title} explicit")
            queries.extend(
                [
                    f"ytsearch8:{artist} - {title} official audio",
                    f"ytsearch8:{artist} - {title} topic",
                ]
            )
            return queries
        return [f"scsearch8:{artist} - {title}"]

    @staticmethod
    def _explicit_hint(title: str, raw_value: Any = None) -> bool | None:
        if isinstance(raw_value, bool):
            return raw_value
        normalized = str(title).casefold()
        if any(word in normalized for word in (" clean", "censored", "radio edit")):
            return False
        if "explicit" in normalized:
            return True
        return None

    def _ytmusic_candidates(self, track: TrackInfo) -> list[CandidateInfo]:
        if self.service != AudioService.YOUTUBE:
            return []
        try:
            from ytmusicapi import YTMusic

            client = YTMusic(language="en")
            terms = [f"{track.artist} {track.title}"]
            if track.isrc:
                terms.insert(0, track.isrc)
            collected: dict[str, CandidateInfo] = {}
            for term in terms:
                results = client.search(
                    term,
                    filter="songs",
                    limit=20,
                    ignore_spelling=True,
                )
                for item in results:
                    video_id = item.get("videoId")
                    artists = item.get("artists") or []
                    if not video_id or not artists:
                        continue
                    url = f"https://music.youtube.com/watch?v={video_id}"
                    candidate = CandidateInfo(
                        source=self.service.value,
                        url=url,
                        title=str(item.get("title") or "Unknown"),
                        artist=", ".join(
                            str(artist.get("name") or "")
                            for artist in artists
                            if isinstance(artist, dict) and artist.get("name")
                        ),
                        album=str((item.get("album") or {}).get("name") or ""),
                        duration=float(parse_duration_str(item.get("duration") or "")),
                        verified=item.get("resultType") == "song",
                        explicit=self._explicit_hint(
                            str(item.get("title") or ""),
                            item.get("isExplicit"),
                        ),
                    )
                    collected[url] = candidate
            return list(collected.values())
        except Exception as exc:
            logger.info("YouTube Music API search failed: %s", exc)
            self.search_diagnostics.setdefault("errors", []).append(f"YouTube Music API: {exc}")
            return []

    def _common_options(self) -> dict[str, Any]:
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 15,
            "retries": 4,
            "fragment_retries": 4,
        }
        if config.COOKIES_FILE.exists():
            options["cookiefile"] = str(config.COOKIES_FILE)
        deno = find_executable("deno")
        if deno:
            options["js_runtimes"] = {"deno": {"path": deno}}
        return options

    def _search_sync(self, track: TrackInfo) -> list[CandidateInfo]:
        self.search_diagnostics = {
            "cache_hit": False,
            "queries": [],
            "errors": [],
            "ytmusic_candidates": 0,
        }
        options = {
            **self._common_options(),
            "skip_download": True,
            "extract_flat": "in_playlist",
        }
        ytmusic_candidates = self._ytmusic_candidates(track)
        self.search_diagnostics["ytmusic_candidates"] = len(ytmusic_candidates)
        collected: dict[str, CandidateInfo] = {
            _candidate_key(candidate.url): candidate for candidate in ytmusic_candidates
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            for query in self._search_queries(track):
                query_diagnostic: dict[str, Any] = {
                    "query": query,
                    "status": "requested",
                    "results": 0,
                }
                self.search_diagnostics["queries"].append(query_diagnostic)
                try:
                    info = ydl.extract_info(query, download=False)
                except Exception as exc:
                    logger.info("%s search failed for %s: %s", self.name, query, exc)
                    query_diagnostic["status"] = "error"
                    query_diagnostic["error"] = str(exc)
                    self.search_diagnostics["errors"].append(str(exc))
                    continue
                entries = info.get("entries") if isinstance(info, dict) else None
                query_diagnostic["status"] = "results"
                query_diagnostic["results"] = len(entries or [])
                for item in entries or []:
                    if not isinstance(item, dict):
                        continue
                    url = (
                        item.get("webpage_url") or item.get("original_url") or item.get("url") or ""
                    )
                    if (
                        self.service == AudioService.YOUTUBE
                        and url
                        and not str(url).startswith("http")
                    ):
                        url = f"https://www.youtube.com/watch?v={url}"
                    if not url:
                        continue
                    candidate = CandidateInfo(
                        source=self.service.value,
                        url=str(url),
                        title=str(item.get("track") or item.get("title") or "Unknown"),
                        artist=str(
                            item.get("artist") or item.get("uploader") or item.get("channel") or ""
                        ),
                        album=str(item.get("album") or ""),
                        duration=float(item.get("duration") or 0),
                        verified=bool(item.get("channel_is_verified")),
                        explicit=self._explicit_hint(
                            str(item.get("track") or item.get("title") or ""),
                            item.get("is_explicit", item.get("explicit")),
                        ),
                        views=int(item.get("view_count") or 0),
                    )
                    key = _candidate_key(candidate.url)
                    existing = collected.get(key)
                    if existing:
                        # Keep richer YT Music fields such as isExplicit/album,
                        # but supplement them with yt-dlp popularity metadata.
                        existing.views = max(existing.views, candidate.views)
                        existing.verified = existing.verified or candidate.verified
                        if not existing.duration:
                            existing.duration = candidate.duration
                        if not existing.artist:
                            existing.artist = candidate.artist
                        if not existing.album:
                            existing.album = candidate.album
                    else:
                        collected[key] = candidate
        return rank_candidates(track, list(collected.values()))

    async def candidates(self, track: TrackInfo) -> list[CandidateInfo]:
        cache_payload = {
            "version": 7,
            "service": self.service.value,
            "id": track.id,
            "title": track.title,
            "artist": track.artist,
            "duration_ms": track.duration_ms,
            "isrc": track.isrc,
            "album": track.album,
            "explicit": track.explicit,
            "artists": track.artists,
        }
        cache_key = hashlib.sha256(
            json.dumps(cache_payload, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        cached = await asyncio.to_thread(SEARCH_CACHE.get, cache_key)
        if isinstance(cached, list) and cached:
            try:
                candidates = [CandidateInfo.model_validate(item) for item in cached]
                self.search_diagnostics = {
                    "cache_hit": True,
                    "queries": [],
                    "errors": [],
                    "cached_candidates": len(candidates),
                }
                return candidates
            except (TypeError, ValueError):
                pass
        candidates = await asyncio.wait_for(asyncio.to_thread(self._search_sync, track), timeout=45)
        if candidates:
            await asyncio.to_thread(
                SEARCH_CACHE.set,
                cache_key,
                [candidate.model_dump(mode="json") for candidate in candidates],
            )
        return candidates

    def _download_sync(
        self,
        candidate: CandidateInfo,
        output_path: Path,
        progress: dict[str, float],
        cancel_event: threading.Event | None,
    ) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)

        def progress_hook(data: dict[str, Any]) -> None:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена.")
            if data.get("status") == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                downloaded = data.get("downloaded_bytes") or 0
                if total:
                    progress["value"] = round(downloaded / total * 100, 1)

        options = {
            **self._common_options(),
            "format": "bestaudio/best",
            "outtmpl": str(output_path.with_suffix(".%(ext)s")),
            "progress_hooks": [progress_hook],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": self.bitrate,
                }
            ],
        }
        ffmpeg = find_executable("ffmpeg")
        if ffmpeg:
            options["ffmpeg_location"] = str(Path(ffmpeg).parent)

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(candidate.url, download=True)
            if not info:
                raise RuntimeError(f"{self.name} не вернул данные загрузки.")

    async def download(
        self,
        candidate: CandidateInfo,
        output_path: Path,
        progress: dict[str, float],
        cancel_event: threading.Event | None = None,
    ) -> None:
        await asyncio.to_thread(
            self._download_sync,
            candidate,
            output_path,
            progress,
            cancel_event,
        )


def build_providers(
    services: list[AudioService | str],
    bitrate: str = "192",
) -> list[AudioProvider]:
    normalized = {AudioService(item) for item in services}
    providers: list[AudioProvider] = []
    if AudioService.YOUTUBE in normalized:
        providers.append(YtDlpAudioProvider(AudioService.YOUTUBE, bitrate))
    if AudioService.SOUNDCLOUD in normalized:
        providers.append(YtDlpAudioProvider(AudioService.SOUNDCLOUD, bitrate))
    return providers


async def preview_candidates(
    track: TrackInfo,
    services: list[AudioService | str],
    *,
    limit: int = 8,
) -> list[CandidateInfo]:
    """Search enabled providers concurrently and return the best unique results."""
    providers = build_providers(services)
    results = await asyncio.gather(
        *(provider.candidates(track) for provider in providers),
        return_exceptions=True,
    )
    candidates: dict[str, CandidateInfo] = {}
    for result in results:
        if isinstance(result, Exception):
            logger.info("Candidate preview provider failed: %s", result)
            continue
        for candidate in result:
            candidates[_candidate_key(candidate.url)] = candidate
    return sorted(
        candidates.values(),
        key=lambda item: (item.score, item.verified, item.views),
        reverse=True,
    )[:limit]
