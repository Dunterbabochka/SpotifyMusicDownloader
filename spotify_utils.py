"""
spotify_utils.py — Получение данных плейлиста/трека через SpotifyClient.
"""

from typing import List, Dict, Any

from fastapi import HTTPException
from spotify_scraper import SpotifyClient


def fetch_playlist_tracks(playlist_url: str) -> tuple[str, str, str, List[Dict[str, Any]]]:
    """
    Получает все треки из плейлиста Spotify через spotifyscraper.
    Возвращает (playlist_name, playlist_image, playlist_owner, tracks).
    """
    client = SpotifyClient()
    try:
        if "/track/" in playlist_url:
            track_data = client.get_track_info(playlist_url)
            # Create a mock playlist wrapper
            playlist_data = {
                "name": track_data.get("name", "Single Track"),
                "images": track_data.get("album", {}).get("images", []),
                "owner": {"display_name": track_data.get("artists", [{}])[0].get("name", "Unknown") if isinstance(track_data.get("artists"), list) else "Unknown"},
                "tracks": [track_data]
            }
        else:
            playlist_data = client.get_playlist_info(playlist_url)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Не удалось получить данные Spotify: {e}",
        )
    finally:
        client.close()

    if not playlist_data:
        raise HTTPException(status_code=404, detail="Плейлист или трек не найден.")

    # Название плейлиста
    playlist_name = playlist_data.get("name", "Неизвестный плейлист")

    # Обложка плейлиста
    playlist_image = ""
    images = playlist_data.get("images", [])
    if images:
        playlist_image = images[0].get("url", "") if isinstance(images[0], dict) else str(images[0])

    # Владелец
    owner_data = playlist_data.get("owner", {})
    if isinstance(owner_data, dict):
        playlist_owner = owner_data.get("display_name") or owner_data.get("id", "Неизвестный")
    else:
        playlist_owner = str(owner_data) if owner_data else "Неизвестный"

    # Парсим треки
    tracks_raw = playlist_data.get("tracks", [])
    tracks = []

    for i, track in enumerate(tracks_raw):
        if not track:
            continue

        title = track.get("name", "Unknown")

        artists_data = track.get("artists", [])
        if artists_data and isinstance(artists_data, list):
            artist_names = []
            for a in artists_data:
                if isinstance(a, dict):
                    artist_names.append(a.get("name", "Unknown"))
                else:
                    artist_names.append(str(a))
            artist = ", ".join(artist_names)
        else:
            artist = "Unknown"

        album_data = track.get("album", {})
        if isinstance(album_data, dict):
            album = album_data.get("name", "")
        else:
            album = str(album_data) if album_data else ""

        cover_url = ""
        if isinstance(album_data, dict):
            album_images = album_data.get("images", [])
            if album_images:
                first_img = album_images[0]
                cover_url = first_img.get("url", "") if isinstance(first_img, dict) else str(first_img)

        track_id = track.get("id") or track.get("uri") or f"track_{i}"

        external_ids = track.get("external_ids", {})
        isrc = external_ids.get("isrc") if isinstance(external_ids, dict) else None

        duration_ms = track.get("duration_ms", 0)

        tracks.append({
            "id": track_id,
            "title": title,
            "artist": artist,
            "album": album,
            "cover_url": cover_url,
            "duration_ms": duration_ms,
            "isrc": isrc,
        })

    return playlist_name, playlist_image, playlist_owner, tracks
