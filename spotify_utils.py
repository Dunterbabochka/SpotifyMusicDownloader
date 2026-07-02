"""Spotify metadata fetching with pagination and rich track fields.

The implementation uses the same free Spotify client strategy as spotDL 4.5,
but keeps the data model local to this application.
"""

from __future__ import annotations

import logging
from typing import Any

from SpotipyFree import Spotify

from models import TrackInfo
from utils import validate_spotify_url

logger = logging.getLogger(__name__)


class SpotifyFetchError(RuntimeError):
    """Raised when Spotify metadata cannot be fetched or parsed."""


def _new_client() -> Spotify:
    # SpotipyFree's optional per-track ISRC endpoint is less stable than its
    # metadata endpoint and can make an otherwise valid track fail entirely.
    return Spotify(getIsrc=False)


def _largest_image(images: Any) -> str:
    if not isinstance(images, list) or not images:
        return ""
    valid = [item for item in images if isinstance(item, dict) and item.get("url")]
    if not valid:
        return ""
    return max(
        valid,
        key=lambda item: (item.get("width") or 0) * (item.get("height") or 0),
    ).get("url", "")


def _as_track(
    raw: dict[str, Any],
    *,
    playlist_name: str = "",
    position: int | None = None,
) -> TrackInfo | None:
    track = raw.get("track") or raw.get("item") or raw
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
        for item in album.get("artists", [])
        if isinstance(item, dict) and item.get("name")
    ]
    external_ids = track.get("external_ids") or {}
    external_urls = track.get("external_urls") or {}

    return TrackInfo(
        id=str(track["id"]),
        title=str(track["name"]),
        artist=", ".join(artists) or "Unknown",
        artists=artists,
        album=str(album.get("name") or ""),
        album_artist=album_artists[0] if album_artists else (artists[0] if artists else ""),
        cover_url=_largest_image(album.get("images")),
        duration_ms=int(track.get("duration_ms") or 0),
        isrc=external_ids.get("isrc") if isinstance(external_ids, dict) else None,
        spotify_url=(
            external_urls.get("spotify")
            if isinstance(external_urls, dict)
            else f"https://open.spotify.com/track/{track['id']}"
        ),
        disc_number=track.get("disc_number"),
        track_number=track.get("track_number"),
        tracks_count=album.get("total_tracks"),
        release_date=str(album.get("release_date") or ""),
        explicit=track.get("explicit"),
        playlist_name=playlist_name,
        playlist_position=position,
    )


def _paginate(client: Spotify, response: dict[str, Any]) -> list[Any]:
    items = list(response.get("items") or [])
    page = response
    while page.get("next"):
        page = client.next(page)
        if not isinstance(page, dict):
            break
        items.extend(page.get("items") or [])
    return items


def fetch_playlist_tracks(
    spotify_url: str,
) -> tuple[str, str, str, list[dict[str, Any]]]:
    """Fetch a Spotify track, album or full paginated playlist."""
    url = validate_spotify_url(spotify_url)
    kind = "track" if "/track/" in url else "album" if "/album/" in url else "playlist"
    client = _new_client()

    try:
        if kind == "track":
            raw = client.track(url)
            if not isinstance(raw, dict):
                raise SpotifyFetchError("Трек не найден.")
            parsed = _as_track(raw, position=1)
            if not parsed:
                raise SpotifyFetchError("Spotify вернул неполные данные трека.")
            return (
                parsed.title,
                parsed.cover_url,
                parsed.artist,
                [parsed.model_dump()],
            )

        if kind == "album":
            album = client.album(url)
            if not isinstance(album, dict):
                raise SpotifyFetchError("Альбом не найден.")
            response = client.album_tracks(url)
            if not isinstance(response, dict):
                raise SpotifyFetchError("Не удалось получить треки альбома.")
            album_name = str(album.get("name") or "Spotify Album")
            album_cover = _largest_image(album.get("images"))
            album_artists = [
                item.get("name", "") for item in album.get("artists", []) if isinstance(item, dict)
            ]
            owner = ", ".join(filter(None, album_artists)) or "Unknown"
            raw_tracks = _paginate(client, response)
            tracks: list[TrackInfo] = []
            for index, raw in enumerate(raw_tracks, 1):
                if not isinstance(raw, dict):
                    continue
                raw = dict(raw)
                raw["album"] = {
                    **album,
                    "name": album_name,
                    "images": album.get("images", []),
                }
                parsed = _as_track(raw, playlist_name=album_name, position=index)
                if parsed:
                    parsed.disc_count = max(
                        [
                            int(item.get("disc_number") or 1)
                            for item in raw_tracks
                            if isinstance(item, dict)
                        ],
                        default=1,
                    )
                    parsed.publisher = str(album.get("label") or "")
                    copyrights = album.get("copyrights") or []
                    if copyrights and isinstance(copyrights[0], dict):
                        parsed.copyright_text = str(copyrights[0].get("text") or "")
                    tracks.append(parsed)
            return album_name, album_cover, owner, [item.model_dump() for item in tracks]

        playlist = client.playlist(url)
        if not isinstance(playlist, dict):
            raise SpotifyFetchError("Плейлист не найден.")
        response = client.playlist_items(url)
        if not isinstance(response, dict):
            raise SpotifyFetchError("Не удалось получить треки плейлиста.")

        playlist_name = str(playlist.get("name") or "Spotify Playlist")
        owner_data = playlist.get("owner") or {}
        owner = (
            owner_data.get("display_name") or owner_data.get("id") or "Unknown"
            if isinstance(owner_data, dict)
            else str(owner_data)
        )
        tracks = []
        for index, raw in enumerate(_paginate(client, response), 1):
            if not isinstance(raw, dict):
                continue
            parsed = _as_track(raw, playlist_name=playlist_name, position=index)
            if parsed:
                tracks.append(parsed.model_dump())

        if not tracks:
            raise SpotifyFetchError("В плейлисте не найдено доступных треков.")
        return playlist_name, _largest_image(playlist.get("images")), str(owner), tracks
    except SpotifyFetchError:
        raise
    except Exception as exc:
        logger.exception("Spotify metadata fetch failed for %s", url)
        raise SpotifyFetchError(f"Не удалось получить данные Spotify: {exc}") from exc
