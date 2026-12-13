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


def test_shareable_job_report_is_ordered_and_redacts_local_paths(tmp_path: Path):
    output_dir = tmp_path / "private-user" / "downloads"
    output_dir.mkdir(parents=True)
    manager = JobManager()
    job = manager.create(
        output_dir,
        2,
        settings={"services": ["yt"], "min_confidence": 68},
        metadata={"application_version": "test"},
    )
    job.start()
    second = TrackInfo(id="second", title="Second", artist="Artist")
    first = TrackInfo(id="first", title="First", artist="Artist")
    job.record(
        DownloadOutcome(
            track_id=second.id,
            status="error",
            index=1,
            error=f"failed in {output_dir / 'temp.mp3'}",
            target=second,
        )
    )
    job.record(
        DownloadOutcome(
            track_id=first.id,
            status="done",
            index=0,
            filename="First.mp3",
            target=first,
            selection_reason="selected",
        )
    )
    job.finish()

    report = job.report()
    serialized = json.dumps(report, ensure_ascii=False)
    assert report["schema_version"] == 2
    assert report["settings"]["min_confidence"] == 68
    assert [item["track_id"] for item in report["tracks"]] == ["first", "second"]
    assert "output_dir" not in report
    assert str(output_dir) not in serialized
    assert "<downloads>" in serialized or "<local-path>" in serialized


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


@pytest.mark.parametrize(
    "bad_cache", [b"\xff", b"[]", b'{"a":42}', b'{"a":{"stored_at":"bad","value":2}}']
)
def test_bad_cache_does_not_prevent_later_writes(bad_cache, tmp_path):
    path = tmp_path / "cache.json"
    path.write_bytes(bad_cache)
    cache = PersistentTTLCache(path, 60, max_items=1)
    assert cache.get("a") is None
    cache.set("b", 1)
    cache.set("c", 2)
    assert cache.recent_values() == [2]
    assert PersistentTTLCache(path, 60).get("c") == 2


def test_invalid_archive_entries_are_ignored(tmp_path):
    archive = DownloadArchive(tmp_path)
    for value in (
        None,
        42,
        "not a record",
        {"path": None},
        {"path": "bad\x00bad.mp3"},
        {"path": str(archive.path)},
    ):
        archive.path.write_text(json.dumps({"id": value}), encoding="utf-8")
        assert archive.find(_track()) is None
