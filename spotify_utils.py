"""Spotify metadata fetching with pagination and rich track fields.

The implementation uses the same free Spotify client strategy as spotDL 4.5,
but keeps the data model local to this application.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from SpotipyFree import Spotify

from models import TrackInfo
from spotify_page import fetch_public_page
from utils import validate_spotify_url

logger = logging.getLogger(__name__)


class SpotifyFetchError(RuntimeError):
    """Raised when Spotify metadata cannot be fetched or parsed."""


@dataclass
class Collection:
    name: str
    image: str
    owner: str
    tracks: list[dict[str, Any]]
    source: str
    total: int | None = None
    partial: bool = False


def _new_client() -> Spotify:
    # SpotipyFree's optional per-track ISRC endpoint is less stable than its
    # metadata endpoint and can make an otherwise valid track fail entirely.
    return Spotify(getIsrc=False)


def _largest_image(images: Any) -> str:
    if not isinstance(images, list) or not images:
        return ""
    valid = [
        item
        for item in images
        if isinstance(item, dict)
        and isinstance(item.get("url"), str)
        and item["url"].startswith("https://")
    ]
    if not valid:
        return ""
    return max(
        valid,
        key=lambda item: _positive(item.get("width") or item.get("maxWidth")) or 0,
    ).get("url", "")


def _positive(value: Any) -> int | None:
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if number > 0 else None


def _as_track(
    raw: dict[str, Any],
    *,
    playlist_name: str = "",
    position: int | None = None,
) -> TrackInfo | None:
    track = raw.get("track", raw.get("item", raw))
    if not isinstance(track, dict):
        return None
    if track.get("is_local") or track.get("type", "track") != "track":
        return None
    if not track.get("id") or not track.get("name"):
        return None

    artists_raw = track.get("artists") or []
    artists = [
        str(item.get("name", "")).strip()
        for item in artists_raw
        if isinstance(item, dict) and item.get("name")
    ]
    album = track.get("album") if isinstance(track.get("album"), dict) else {}
    album_artists = [
        str(item.get("name", "")).strip()
        for item in album.get("artists") or []
        if isinstance(item, dict) and item.get("name")
    ]
    external_ids = track.get("external_ids") or {}

    return TrackInfo(
        id=str(track["id"]),
        title=str(track["name"]),
        artist=", ".join(artists) or "Unknown",
        artists=artists,
        album=str(album.get("name") or ""),
        album_artist=album_artists[0] if album_artists else (artists[0] if artists else ""),
        cover_url=_largest_image(album.get("images")),
        duration_ms=_positive(track.get("duration_ms")) or 0,
        isrc=external_ids.get("isrc") if isinstance(external_ids, dict) else None,
        spotify_url=f"https://open.spotify.com/track/{track['id']}",
        disc_number=_positive(track.get("disc_number")),
        track_number=_positive(track.get("track_number")),
        tracks_count=_positive(album.get("total_tracks")),
        release_date=str(album.get("release_date") or ""),
        explicit=track.get("explicit"),
        playlist_name=playlist_name,
        playlist_position=position,
    )


def _paginate(client: Spotify, response: dict[str, Any]) -> list[Any]:
    items: list[Any] = []
    seen: set[str] = set()
    page = response
    while True:
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise SpotifyFetchError("Spotify вернул повреждённую страницу.")
        items.extend(page["items"])
        if not page.get("next"):
            break
        token = str(page["next"])
        if not page["items"] or token in seen or len(seen) >= 500:
            raise SpotifyFetchError("Spotify не смог вернуть следующую страницу.")
        seen.add(token)
        page = client.next(page)
    if (_positive(response.get("total")) or 0) > len(items):
        raise SpotifyFetchError("Spotify вернул не все страницы.")
    return items


def _parse_rows(rows: list, name: str, *, album: dict | None = None) -> list[dict]:
    tracks = []
    discs = max(
        (_positive(row.get("disc_number")) or 1 for row in rows if isinstance(row, dict)), default=1
    )
    for position, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            continue
        try:
            if album:
                row = {**row, "album": album}
            parsed = _as_track(row, playlist_name=name, position=position)
            if not parsed:
                continue
            if album:
                parsed.publisher = str(album.get("label") or "")
                copyrights = album.get("copyrights") or []
                if copyrights and isinstance(copyrights[0], dict):
                    parsed.copyright_text = str(copyrights[0].get("text") or "")
            if parsed.disc_number and (album or discs > 1):
                parsed.disc_count = discs
            tracks.append(parsed.model_dump())
        except (ValueError, TypeError, AttributeError, OverflowError):
            logger.warning("Skipped invalid Spotify entry at position %d", position)
    if not tracks:
        raise SpotifyFetchError("Нет доступных треков. Проверьте ссылку и открытый доступ.")
    return tracks


def fetch_page_tracks(spotify_url: str) -> Collection:
    page = fetch_public_page(spotify_url)
    single = "/track/" in spotify_url
    tracks = _parse_rows(page.entries, "" if single else page.name)
    return Collection(
        page.name,
        _largest_image(page.images),
        tracks[0]["artist"] if single else page.owner,
        tracks,
        "spotify_page",
        page.total,
        page.more,
    )


def fetch_playlist_tracks(spotify_url: str) -> Collection:
    """Read the paginated Spotify client, including releases larger than a public page."""
    url = validate_spotify_url(spotify_url)
    kind = url.split("/")[-2]
    try:
        client = _new_client()
        if kind == "track":
            tracks = _parse_rows([client.track(url)], "")
            one = tracks[0]
            return Collection(one["title"], one["cover_url"], one["artist"], tracks, "spotify", 1)

        if kind == "album":
            album = client.album(url)
            name = str(album.get("name") or "Spotify Album")
            artists = [
                item.get("name") for item in album.get("artists") or [] if isinstance(item, dict)
            ]
            owner = ", ".join(filter(None, artists)) or "Unknown"
            rows = _paginate(client, client.album_tracks(url))
            tracks = _parse_rows(rows, name, album=album)
            total = _positive(album.get("total_tracks")) or len(rows)
            return Collection(
                name,
                _largest_image(album.get("images")),
                owner,
                tracks,
                "spotify",
                total,
                total > len(rows),
            )

        playlist = client.playlist(url)
        name = str(playlist.get("name") or "Spotify Playlist")
        owner_data = playlist.get("owner") or {}
        owner = (
            owner_data.get("display_name") or owner_data.get("id") or "Unknown"
            if isinstance(owner_data, dict)
            else str(owner_data)
        )
        rows = _paginate(client, client.playlist_items(url))
        total = (
            _positive((playlist.get("content") or {}).get("totalCount"))
            or _positive((playlist.get("tracks") or {}).get("total"))
            or len(rows)
        )
        return Collection(
            name,
            _largest_image(playlist.get("images")),
            str(owner),
            _parse_rows(rows, name),
            "spotify",
            total,
            total > len(rows),
        )
    except SpotifyFetchError:
        raise
    except Exception as exc:
        logger.debug("Spotify client failed", exc_info=True)
        raise SpotifyFetchError("Spotify не ответил. Проверьте сеть и доступность ссылки.") from exc
