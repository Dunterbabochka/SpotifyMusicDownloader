"""Regression cases for wrong recordings, cut previews and missing reference audio."""

import asyncio
import base64
import json
from types import SimpleNamespace

import numpy as np
import pytest

import audio_match
import media_utils
import spotify_page
from audio_match import RATE, RecordingVerifier, _features, compare_audio
from media_utils import AudioValidationError
from models import TrackInfo


def _signal(seed: int, seconds: int) -> np.ndarray:
    # Vary dominant pitches independently every 200 ms, with a quiet second voice.
    rng = np.random.default_rng(seed)
    freqs = np.repeat(rng.uniform(140, 1800, seconds * 5), RATE // 5)
    phase = np.cumsum(freqs * 2 * np.pi / RATE)
    return (np.sin(phase) + 0.3 * np.sin(1.7 * phase)).astype(np.float32)


def test_clip_matches_at_unknown_offset_despite_volume_change_and_noise():
    audio = _signal(1, 38)
    clip = audio[7 * RATE : 27 * RATE] * 0.4
    noise = np.random.default_rng(42).normal(0, 0.00005, size=len(clip))
    result = compare_audio(_features(clip + noise), _features(audio))
    assert result["status"] == "matched"
    assert result["offset_seconds"] == pytest.approx(7, abs=0.04)
    assert len(result["sections"]) == 6


@pytest.mark.parametrize("shared_seconds", [0, 6, 14])
def test_unrelated_track_or_remix_with_shared_intro_fails(shared_seconds):
    clip = _signal(3, 21)
    other = _signal(6, 38)
    other[: shared_seconds * RATE] = clip[: shared_seconds * RATE]
    assert compare_audio(_features(clip), _features(other))["status"] == "mismatch"


def test_short_or_invalid_audio_cannot_pass():
    clip = _features(_signal(1, 16))
    assert compare_audio(clip, clip[:50])["status"] == "mismatch"
    with pytest.raises(ValueError):
        _features(np.full(RATE * 10, np.nan))
    with pytest.raises(ValueError):
        _features(np.zeros(RATE))


@pytest.mark.parametrize("required", [True, False])
def test_missing_reference_is_cached_and_strict_mode_fails_closed(monkeypatch, tmp_path, required):
    track = TrackInfo(id="A" * 22, title="Example", artist="Artist")
    verifier = RecordingVerifier(track, required=required)
    calls = []

    def unavailable():
        calls.append(True)
        raise TimeoutError()

    monkeypatch.setattr(verifier, "_load_reference", unavailable)
    for _ in range(2):
        check = verifier.verify(tmp_path / "test.mp3", 180, {})
        if required:
            with pytest.raises(AudioValidationError, match="Spotify"):
                asyncio.run(check)
        else:
            assert asyncio.run(check)["status"] == "unavailable"
    assert calls == [True]


def test_decoder_failure_never_falls_back_to_metadata(monkeypatch, tmp_path):
    verifier = RecordingVerifier(TrackInfo(id="example", title="Example", artist="Artist"))
    monkeypatch.setattr(verifier, "_load_reference", lambda: _features(_signal(1, 10)))
    monkeypatch.setattr(audio_match, "_decode", lambda *_: np.zeros(2))
    report = {}
    with pytest.raises(AudioValidationError):
        asyncio.run(verifier.verify(tmp_path / "test.mp3", 180, report))
    assert report["audio_match"]["status"] == "decode_error"


@pytest.mark.parametrize("length", [29.75, 120, 310, float("nan")])
def test_relaxed_mode_still_rejects_preview_and_invalid_duration(monkeypatch, tmp_path, length):
    path = tmp_path / "preview.mp3"
    path.write_bytes(b"x" * 60_000)
    info = SimpleNamespace(length=length)
    monkeypatch.setattr(media_utils, "File", lambda path: SimpleNamespace(info=info))
    with pytest.raises(AudioValidationError):
        media_utils.validate_audio(path, 201, strict_duration=False)


def test_only_the_requested_track_can_supply_a_preview(monkeypatch):
    identifier = "A" * 22
    target = "https://p.scdn.co/mp3-preview/first"
    other = "https://p.scdn.co/mp3-preview/unrelated"

    def entry(*urls):
        return {"previews": {"audioPreviews": {"items": [{"url": url} for url in urls]}}}

    state = {
        "entities": {
            "items": {
                "spotify:track:" + "B" * 22: entry(other),
                "spotify:track:" + identifier: entry("https://example.com/preview", target),
            }
        }
    }
    html = (
        b'<script id="initialState">' + base64.b64encode(json.dumps(state).encode()) + b"</script>"
    )
    monkeypatch.setattr(spotify_page, "_page_bytes", lambda url: html)

    class Response:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def iter_content(self, *_):
            yield b"reference"

    def get(url, **kwargs):
        assert url == target
        assert kwargs["allow_redirects"] is False
        return Response()

    monkeypatch.setattr(spotify_page.requests, "get", get)
    assert spotify_page.fetch_preview(identifier) == b"reference"
