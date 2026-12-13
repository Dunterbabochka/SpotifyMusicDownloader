import base64
import json
from types import SimpleNamespace

import pytest

import spotify_utils
from models import PlaylistRequest, TrackInfo
from spotify_page import parse_page
from spotify_search import parse_search_results
from spotify_utils import SpotifyFetchError, _paginate, _parse_rows, fetch_page_tracks
from utils import validate_spotify_url

ID = "0sW1lFBnd9AfoHczP7II6j"
URL = f"https://open.spotify.com/playlist/{ID}"
TRACK = "3KkXRkHbMCARz0aVfEt68P"


@pytest.mark.parametrize(
    "value",
    [
        f"{URL}?si=1f54b716bdbc4b21",
        f"  {URL}/#something  ",
        f"spotify:playlist:{ID}",
        f"https://open.spotify.com/intl-ru/playlist/{ID}",
        f"https://open.spotify.com/embed/playlist/{ID}?utm_source=generator",
        f"https://OPEN.SPOTIFY.COM/PLAYLIST/{ID}?url=/track/wrong",
    ],
)
def test_canonical_url(value):
    assert PlaylistRequest(url=value).url == URL


@pytest.mark.parametrize(
    "value",
    [
        f"{URL}/track/{TRACK}",
        f"https://open.spotify.com.example.org/playlist/{ID}",
        f"https://open.spotify.com/artist/{ID}",
        f"{URL}z",
        "spotify:playlist:123",
        "spotify:playlist:" + "ё" * 22,
        "https://open.spotify.com/playlist/",
    ],
)
def test_invalid_url(value):
    with pytest.raises(ValueError):
        validate_spotify_url(value)


def page_html(entity, kind="playlist", identifier=ID):
    state = {"entities": {"items": {f"spotify:{kind}:{identifier}": entity}}}
    payload = base64.b64encode(json.dumps(state).encode())
    return b'<script id="initialState" type="text/plain">' + payload + b"</script>"


def test_public_page_keeps_rows_including_repeats_and_missing_items(monkeypatch):
    row = {
        "itemV3": {
            "data": {
                "uri": f"spotify:track:{TRACK}",
                "identityTrait": {
                    "name": "Song",
                    "contributors": {"items": [{"name": "First"}, {"name": "Second"}]},
                    "contentHierarchyParent": {"identityTrait": {"name": "Record"}},
                },
                "consumptionExperienceTrait": {"duration": {"seconds": 158}},
                "visualIdentityTrait": {
                    "squareCoverImage": {
                        "image": {
                            "data": {
                                "sources": [
                                    {"maxWidth": "64", "url": "https://example.com/small"},
                                    {"maxWidth": 640, "url": "https://example.com/large"},
                                ]
                            }
                        }
                    }
                },
            }
        }
    }
    html = page_html(
        {
            "name": "Проверка",
            "ownerV2": {"data": {"name": "Pixel"}},
            "content": {
                "totalCount": 6,
                "pagingInfo": {"nextOffset": 4},
                "items": [
                    row,
                    {"itemV3": {"data": None}},
                    {"itemV3": {"data": {"uri": "spotify:episode:123"}}},
                    row,
                ],
            },
        }
    )
    page = parse_page(html, "playlist", ID)
    monkeypatch.setattr(spotify_utils, "fetch_public_page", lambda url: page)
    result = fetch_page_tracks(URL)
    assert result.partial and result.total == 6 and result.owner == "Pixel"
    assert [t["playlist_position"] for t in result.tracks] == [1, 4]
    first = TrackInfo.model_validate(result.tracks[0])
    assert first.artist == "First, Second"
    assert first.album == "Record"
    assert first.cover_url.endswith("/large")
    assert first.duration_ms == 158000
    assert first.spotify_url == f"https://open.spotify.com/track/{TRACK}"


def test_parse_unavailable_and_malformed_entries():
    track = {"name": "Valid", "id": TRACK, "artists": [{"name": "A"}]}
    entries = [
        {"item": None},
        {"track": dict(track, is_local=True)},
        dict(track, type="episode"),
        {"track": dict(track, name="   ")},
        {"item": dict(track, album={"artists": None}, duration_ms="bad", disc_number=0)},
    ]
    parsed = _parse_rows(entries, "Music")
    assert len(parsed) == 1
    assert parsed[0]["playlist_position"] == 5
    assert parsed[0]["duration_ms"] == 0
    assert parsed[0]["disc_number"] is None
    with pytest.raises(SpotifyFetchError):
        _parse_rows(entries[:-1], "Music")


def test_album_and_single_track(monkeypatch):
    track = {
        "__typename": "Track",
        "name": "Solo",
        "id": TRACK,
        "trackNumber": 2,
        "duration": {"totalMilliseconds": 158040},
        "firstArtist": {"items": [{"profile": {"name": "A"}}]},
        "otherArtists": {"items": [{"profile": {"name": "B"}}]},
    }
    album = {
        "name": "Release",
        "artists": {"items": [{"profile": {"name": "A"}}]},
        "tracksV2": {"items": [{"track": track}], "totalCount": 1},
        "date": {"year": 2024},
    }
    for kind, data in [("album", album), ("track", dict(track, albumOfTrack=album))]:
        page = parse_page(page_html(data, kind), kind, ID)
        monkeypatch.setattr(spotify_utils, "fetch_public_page", lambda url, page=page: page)
        result = fetch_page_tracks(URL.replace("/playlist/", f"/{kind}/"))
        song = result.tracks[0]
        assert song["duration_ms"] == 158040
        assert song["release_date"] == "2024"
        assert song["artist"] == "A, B"
        assert song["album"] == "Release"
        assert not result.partial


def test_repeated_page_cannot_spin_or_pass_as_complete():
    first = {"items": [1], "next": "page2", "total": 2}
    assert _paginate(SimpleNamespace(next=lambda _: {"items": [2]}), first) == [1, 2]
    for broken in (None, first, {"items": []}, {"items": "broken"}):
        with pytest.raises(SpotifyFetchError):
            _paginate(SimpleNamespace(next=lambda _, page=broken: page), first)


def test_online_playlist_results_are_deduplicated_and_validated():
    card = f"""<div><a href="/playlist/{ID}"><span>Best of spiderman</span></a>
        <div data-encore-id="cardSubtitle"><span>Pixel</span></div></div>"""
    html = f"""<nav>{card}</nav><main>{card}
        <a href="/playlist/invalid-id">Bad link</a>
        <a href="/track/{TRACK}">Wrong kind</a>
        {card}</main>"""
    assert parse_search_results(html) == [
        {"url": URL, "playlist_name": "Best of spiderman", "playlist_owner": "Pixel"}
    ]
