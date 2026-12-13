import pytest
from fastapi.testclient import TestClient

import api
from cache_store import PersistentTTLCache
from models import CandidateInfo, TrackInfo
from spotify_utils import Collection, SpotifyFetchError

ID = "0sW1lFBnd9AfoHczP7II6j"
URL = f"https://open.spotify.com/playlist/{ID}"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PLAYLIST_CACHE", PersistentTTLCache(tmp_path / "cache.json", 1800))
    monkeypatch.setattr(api, "fetch_page_tracks", unavailable)
    monkeypatch.setattr(api, "fetch_playlist_tracks", unavailable)
    monkeypatch.setattr(api, "_fetch_with_chosic", unavailable)
    return TestClient(api.app)


def unavailable(*args):
    raise SpotifyFetchError("unavailable")


def playlist(count=2, total=2):
    tracks = [
        TrackInfo(
            id=str(i), title="Test", artist="A", cover_url="https://example.com/image"
        ).model_dump()
        for i in range(count)
    ]
    return Collection("Music", "", "Pixel", tracks, "spotify_page", total, count < total)


def fetch(client, **options):
    return client.post("/api/fetch_playlist", json={"url": URL, **options})


def test_history_offline_and_refresh(client, monkeypatch):
    assert fetch(client, offline=True).status_code == 404
    monkeypatch.setattr(api, "fetch_page_tracks", lambda _: playlist())
    result = fetch(client, url=URL + "?si=1f54b716bdbc4b21").json()
    assert not result["cached"] and result["total_tracks"] == 2
    assert result["url"] == URL
    monkeypatch.setattr(api, "fetch_page_tracks", unavailable)
    hit = fetch(client, url=f"spotify:playlist:{ID}").json()
    assert hit["cached"] and not hit.get("stale")
    # Simulate another run with an expired disk cache.
    monkeypatch.setattr(api, "PLAYLIST_CACHE", PersistentTTLCache(api.PLAYLIST_CACHE.path, -1))
    recent = client.get("/api/recent").json()
    assert len(recent) == 1 and recent[0]["playlist_owner"] == "Pixel"
    assert "tracks" not in recent[0]
    assert fetch(client, offline=True).json()["tracks"] == result["tracks"]
    assert fetch(client).json()["stale"]
    assert fetch(client, refresh=True).json()["stale"]
    monkeypatch.setattr(api, "fetch_page_tracks", lambda _: playlist(1, 10))
    assert fetch(client, refresh=True).json()["stale"]
    assert fetch(client, offline=True).json()["total_tracks"] == 2
    monkeypatch.setattr(api, "fetch_page_tracks", lambda _: playlist(3, 3))
    assert fetch(client, refresh=True).json()["total_tracks"] == 3


def test_partial_results_attempt_pagination_and_warn(client, monkeypatch):
    monkeypatch.setattr(api, "fetch_page_tracks", lambda _: playlist(2, 8))
    result = fetch(client, fetch_mode="spotifyscraper").json()
    assert result["partial"] and result["expected_tracks"] == 8
    monkeypatch.setattr(api, "fetch_playlist_tracks", lambda _: playlist(8, 8))
    result = fetch(client, refresh=True, fetch_mode="spotifyscraper").json()
    assert not result["partial"] and len(result["tracks"]) == 8


def test_combo_falls_back_to_chosic_and_rejects_album(client, monkeypatch):
    monkeypatch.setattr(
        api, "_fetch_with_chosic", lambda _: ("Example", "", "Owner", playlist().tracks)
    )
    assert fetch(client).json()["source"] == "chosic"
    assert fetch(client, fetch_mode="spotifyscraper").status_code == 502
    assert (
        fetch(client, url=URL.replace("playlist", "album"), fetch_mode="chosic").status_code == 400
    )
    assert fetch(client, url="https://example.com/missing").status_code == 422


def test_search_does_not_send_invalid_urls_to_catalog(client, monkeypatch):
    seen = []

    def lookup(query):
        seen.append(query)
        return [{"url": URL}]

    monkeypatch.setattr(api, "search_playlists", lookup)
    assert client.get("/api/search_playlists", params={"q": " Best  of  spiderman "}).json() == [
        {"url": URL}
    ]
    assert (
        client.get("/api/search_playlists", params={"q": "https://example.org/"}).status_code == 400
    )
    assert seen == ["Best of spiderman"]
    monkeypatch.setattr(api, "search_playlists", unavailable)
    assert client.get("/api/search_playlists", params={"q": "Playlist"}).status_code == 503


def test_open_portable_snapshot_only_reads_metadata(client):
    track_id = "3KkXRkHbMCARz0aVfEt68P"
    payload = {
        "format": "smd-playlist-v1",
        "url": URL,
        "playlist_name": "Sample",
        "playlist_owner": "Pixel",
        "tracks": [
            {
                "id": track_id,
                "title": "Title",
                "artist": "Artist",
                "cover_url": "https://example.com/image.jpg",
                "spotify_url": "https://example.com/",
            }
        ],
    }
    result = client.post("/api/open_snapshot", json=payload).json()
    assert result["total_tracks"] == 1
    assert result["source"] == "file"
    assert result["tracks"][0]["cover_url"] == ""
    assert result["tracks"][0]["spotify_url"] == "https://open.spotify.com/track/" + track_id
    assert client.get("/api/recent").json() == []
    for invalid in [{"tracks": []}, {"format": "unknown"}, {"url": "https://example.com/"}]:
        assert client.post("/api/open_snapshot", json={**payload, **invalid}).status_code == 422


def test_preview_isolated_failure_and_threshold(client, monkeypatch):
    async def candidates(track, services):
        if track.id == "0":
            raise TimeoutError
        return [CandidateInfo(source="yt", title="Song", score=75)]

    monkeypatch.setattr(api, "preview_candidates", candidates)
    payload = {"tracks": playlist().tracks, "min_confidence": 80}
    response = client.post("/api/preview_matches", json=payload).json()["matches"]
    assert response[0]["error"] and response[0]["candidates"] == []
    assert response[1]["candidates"][0]["eligible"] is False
    payload["min_confidence"] = 70
    response = client.post("/api/preview_matches", json=payload).json()["matches"]
    assert response[1]["candidates"][0]["eligible"] is True
