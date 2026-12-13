import asyncio
from types import SimpleNamespace

import pytest
from mutagen.id3 import APIC, COMM, ID3, USLT

import audio_providers
import media_utils
import mp3party
from cache_store import PersistentTTLCache
from models import AudioService, CandidateInfo, TrackInfo


class Response:
    def __init__(self, data, status=200, content_range=""):
        self.status = status
        self.data = data
        self.content_length = len(data)
        self.headers = {"Content-Range": content_range}
        self.content = self

    async def iter_chunked(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start : start + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


@pytest.mark.parametrize(
    "behavior", ["ranges", "ignore", "first_only", "wrong_offset", "truncated"]
)
def test_range_download_never_joins_duplicate_whole_tracks(behavior):
    original = bytes(range(251)) * 301
    size = len(original)
    ranges = []

    def get(url, headers, **options):
        request = headers.get("Range")
        ranges.append(request)
        if not request or behavior == "ignore":
            return Response(original)
        if request == "bytes=0-1":
            return Response(original[:2], 206, f"bytes 0-1/{size}")
        if behavior == "first_only":
            return Response(original)
        start, end = map(int, request.removeprefix("bytes=").split("-"))
        body = original[start : end + 1]
        if behavior == "truncated":
            body = body[:-1]
        if behavior == "wrong_offset":
            start += 1
        return Response(body, 206, f"bytes {start}-{end}/{size}")

    assert asyncio.run(mp3party.fast_download(SimpleNamespace(get=get), "test", {})) == original
    if behavior == "ignore":
        assert len(ranges) == 1
    elif behavior == "ranges":
        assert len(ranges) == 9
        assert None not in ranges
    else:
        assert ranges[-1] is None


def test_reject_oversized_download_without_allocating_buffer():
    def get(*args, **kwargs):
        return Response(b"ab", 206, f"bytes 0-1/{mp3party.MAX_MP3_BYTES + 1}")

    assert asyncio.run(mp3party.fast_download(SimpleNamespace(get=get), "test", {})) is None


def test_metadata_preserves_missing_artwork_lyrics_and_comments(monkeypatch, tmp_path):
    tags = ID3()
    tags.add(APIC(mime="image/jpeg", type=3, data=b"original"))
    tags.add(USLT(lang="eng", desc="", text="existing"))
    tags.add(COMM(lang="eng", desc="Author", text="note"))
    fake = SimpleNamespace(tags=tags, save=lambda **kwargs: None)
    monkeypatch.setattr(media_utils, "MP3", lambda *args, **kwargs: fake)
    track = TrackInfo(id="a", title="Song", artist="Singer")
    media_utils.embed_mp3_metadata(tmp_path / "test.mp3", track)
    assert tags.getall("APIC")[0].data == b"original"
    assert tags.getall("USLT")[0].text == "existing"
    assert tags.getall("COMM")[0].text == ["note"]
    assert str(tags.getall("TIT2")[0]) == "Song"


def test_failed_search_is_not_cached_as_no_match(monkeypatch, tmp_path):
    provider = audio_providers.YtDlpAudioProvider(AudioService.YOUTUBE)
    song = TrackInfo(id="a", title="For search", artist="Band")
    match = CandidateInfo(title="For search", artist="Band", source="yt")
    calls = []

    def search(track):
        calls.append(track.id)
        return [] if len(calls) == 1 else [match]

    monkeypatch.setattr(provider, "_search_sync", search)
    monkeypatch.setattr(
        audio_providers, "SEARCH_CACHE", PersistentTTLCache(tmp_path / "cache.json", 600)
    )
    assert asyncio.run(provider.candidates(song)) == []
    assert asyncio.run(provider.candidates(song)) == [match]
    assert asyncio.run(provider.candidates(song)) == [match]
    assert len(calls) == 2
    asyncio.run(provider.candidates(song.model_copy(update={"explicit": True})))
    assert len(calls) == 3
