"""Fast, bounded lyrics lookup through the LRCLIB public API."""

from __future__ import annotations

import logging
import math
from typing import Any

import aiohttp
from rapidfuzz import fuzz

from models import TrackInfo

logger = logging.getLogger(__name__)
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"


def _lyrics_score(track: TrackInfo, candidate: dict[str, Any]) -> float:
    title = float(fuzz.WRatio(track.title, str(candidate.get("trackName") or "")))
    artist = float(fuzz.WRatio(track.artist, str(candidate.get("artistName") or "")))
    target_duration = track.duration_ms / 1000
    duration = float(candidate.get("duration") or 0)
    duration_score = (
        math.exp(-0.1 * abs(target_duration - duration)) * 100
        if target_duration and duration
        else 50
    )
    return title * 0.5 + artist * 0.35 + duration_score * 0.15


async def find_lyrics(track: TrackInfo) -> str:
    """Return synced lyrics when available, otherwise plain text."""
    timeout = aiohttp.ClientTimeout(total=10, connect=3)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                LRCLIB_SEARCH_URL,
                params={"q": f"{track.artist} {track.title}"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logger.info("LRCLIB returned HTTP %s", response.status)
                    return ""
                results = await response.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        logger.warning(
            "Lyrics lookup failed for %s - %s",
            track.artist,
            track.title,
        )
        return ""

    if not isinstance(results, list) or not results:
        return ""
    candidates = [item for item in results if isinstance(item, dict)]
    if not candidates:
        return ""
    best = max(candidates, key=lambda item: _lyrics_score(track, item))
    if _lyrics_score(track, best) < 65:
        return ""
    return str(best.get("syncedLyrics") or best.get("plainLyrics") or "")
