import json
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from archive_store import DownloadArchive
from cache_store import PersistentTTLCache
from jobs import JobManager
from models import DownloadOutcome, DownloadRequest, PlaylistRequest, TrackInfo


def _track() -> TrackInfo:
    return TrackInfo(
        id="id",
        title="Song",
        artist="Artist",
        duration_ms=180_000,
    )


def test_request_validation_rejects_unknown_source():
    with pytest.raises(ValidationError):
        DownloadRequest(tracks=[_track()], services=["unknown"])


def test_lrc_option_enables_lyrics_lookup():
    request = DownloadRequest(
        tracks=[_track()],
        services=["yt"],
        generate_lrc=True,
    )
    assert request.embed_lyrics is True


def test_playlist_request_rejects_non_spotify_url():
    with pytest.raises(ValidationError):
        PlaylistRequest(url="https://example.com/playlist/123")


def test_job_summary_distinguishes_success_and_failure(tmp_path: Path):
    manager = JobManager()
    job = manager.create(tmp_path, 2)
    job.start()
    job.record(DownloadOutcome(track_id="one", status="done", skipped=True))
    job.record(DownloadOutcome(track_id="two", status="error", error="boom"))
    job.finish()
    summary = job.summary()
    assert summary["success"] == 1
    assert summary["failed"] == 1
    assert summary["skipped"] == 1


def test_job_manager_cancels_all_active_jobs(tmp_path: Path):
    manager = JobManager()
    active = manager.create(tmp_path, 1)
    active.start()
    finished = manager.create(tmp_path, 1)
    finished.start()
    finished.finish()

    assert manager.cancel_all() == 1
    assert active.cancel_event.is_set()
    assert not finished.cancel_event.is_set()


def test_persistent_cache_expires(tmp_path: Path):
    cache = PersistentTTLCache(tmp_path / "cache.json", ttl_seconds=0)
    cache.set("key", {"value": 1})
    time.sleep(0.01)
    assert cache.get("key") is None


def test_archive_rejects_paths_outside_output(tmp_path: Path):
    output = tmp_path / "music"
    output.mkdir()
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"x")
    archive = DownloadArchive(output)
    archive.path.write_text(
        json.dumps({"id": {"path": str(outside)}}),
        encoding="utf-8",
    )
    assert archive.find(_track()) is None
