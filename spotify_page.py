"""Read the metadata embedded in a public Spotify page, without running its scripts."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import requests
from bs4 import BeautifulSoup, SoupStrainer

from utils import validate_spotify_url


@dataclass
class PublicPage:
    name: str
    owner: str
    images: list
    entries: list
    total: int | None
    more: bool


def _artists(group: dict) -> list:
    return [
        {"name": (item.get("profile") or item).get("name")}
        for item in group.get("items") or []
        if isinstance(item, dict)
    ]


def _album(album: dict) -> dict:
    date = album.get("date") or {}
    return {
        "name": album.get("name"),
        "images": (album.get("coverArt") or {}).get("sources"),
        "artists": _artists(album.get("artists") or {}),
        "release_date": str(date.get("isoString") or date.get("year") or "")[:10],
        "total_tracks": (album.get("tracksV2") or {}).get("totalCount"),
    }


def _track(data: dict, album: dict | None = None) -> dict | None:
    if data.get("__typename") != "Track":
        return None
    artists = _artists(data.get("artists") or {})
    if not artists:
        artists = _artists(data.get("firstArtist") or {}) + _artists(data.get("otherArtists") or {})
    duration = data.get("duration") or data.get("trackDuration") or {}
    rating = data.get("contentRatingV2") or data.get("contentRating") or {}
    return {
        "id": data.get("id") or str(data.get("uri") or "").removeprefix("spotify:track:"),
        "name": data.get("name"),
        "artists": artists,
        "duration_ms": duration.get("totalMilliseconds"),
        "disc_number": data.get("discNumber"),
        "track_number": data.get("trackNumber"),
        "explicit": rating.get("label") == "EXPLICIT" if rating.get("label") else None,
        "album": album or _album(data.get("albumOfTrack") or {}),
    }


def _playlist_track(row: dict) -> dict | None:
    entity = (row.get("itemV3") or {}).get("data") or {}
    if not entity:
        return _track((row.get("itemV2") or row.get("item") or {}).get("data") or {})
    uri = entity.get("uri") or ""
    if not uri.startswith("spotify:track:"):
        return None
    identity = entity["identityTrait"]
    parent = identity.get("contentHierarchyParent") or {}
    visual = entity.get("visualIdentityTrait") or {}
    image = (visual.get("squareCoverImage") or {}).get("image") or {}
    experience = entity.get("consumptionExperienceTrait") or {}
    duration = experience.get("duration") or {}
    return {
        "id": uri.removeprefix("spotify:track:"),
        "name": identity["name"],
        "artists": (identity.get("contributors") or {}).get("items"),
        "duration_ms": round(float(duration.get("seconds") or 0) * 1000),
        "album": {
            "name": (parent.get("identityTrait") or {}).get("name"),
            "images": (image.get("data") or {}).get("sources"),
        },
    }


def _entity(html: bytes, kind: str, identifier: str) -> dict:
    # Select only the requested entity. Recommendations on the same page are unrelated.
    scripts = SoupStrainer("script", id="initialState")
    script = BeautifulSoup(html, "html.parser", parse_only=scripts).find("script")
    if not script or not script.string:
        raise ValueError("Нет открытых данных Spotify.")
    state = json.loads(base64.b64decode(script.string))
    return state["entities"]["items"][f"spotify:{kind}:{identifier}"]


def parse_page(html: bytes, kind: str, identifier: str) -> PublicPage:
    entity = _entity(html, kind, identifier)
    name = entity["name"]
    if kind == "track":
        track = _track(entity)
        if not track:
            raise ValueError("Нет данных трека.")
        return PublicPage(name, "", track["album"]["images"], [track], 1, False)

    if kind == "album":
        album = _album(entity)
        owner = ", ".join(item["name"] for item in album["artists"] if item.get("name"))
        images = album["images"]
        content = entity["tracksV2"]
    else:
        owner_data = (entity.get("ownerV2") or {}).get("data") or {}
        owner = owner_data.get("name") or owner_data.get("username")
        images = [
            source
            for group in (entity.get("images") or {}).get("items") or []
            for source in group.get("sources") or []
        ]
        content = entity["content"]

    rows: list[Any] = []
    for row in content["items"]:
        try:
            rows.append(_track(row["track"], album) if kind == "album" else _playlist_track(row))
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            rows.append(None)  # Keep original positions when an entry is unavailable.
    total = content.get("totalCount")
    more = (content.get("pagingInfo") or {}).get("nextOffset") is not None
    if not isinstance(total, int) or total < 0:
        total = None
    return PublicPage(
        name, owner or "Unknown", images, rows, total, more or total is None or total > len(rows)
    )


def _page_bytes(url: str) -> bytes:
    with requests.get(url, timeout=(4, 9), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"Spotify HTTP {response.status_code}")
        data = bytearray()
        for chunk in response.iter_content(64 * 1024):
            data.extend(chunk)
            if len(data) > 16 * 1024 * 1024:
                raise ValueError("Слишком большая страница Spotify.")
    return bytes(data)


def fetch_public_page(url: str) -> PublicPage:
    url = validate_spotify_url(url)
    kind, identifier = url.split("/")[-2:]
    return parse_page(_page_bytes(url), kind, identifier)


def fetch_preview(track_id: str) -> bytes | None:
    """Return only the public reference clip associated with this exact Spotify ID."""
    url = validate_spotify_url(f"spotify:track:{track_id}")
    entity = _entity(_page_bytes(url), "track", track_id)
    previews = (entity.get("previews") or {}).get("audioPreviews") or {}
    for item in previews.get("items") or []:
        clip = item.get("url") or ""
        if not clip.startswith("https://p.scdn.co/mp3-preview/"):
            continue
        with requests.get(clip, timeout=(3, 5), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                continue
            data = bytearray()
            for chunk in response.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > 2_000_000:
                    return None
            return bytes(data)
    return None
