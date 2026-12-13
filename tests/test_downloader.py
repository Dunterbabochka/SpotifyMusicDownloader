import asyncio
import threading
from pathlib import Path

import downloader
from models import CandidateInfo, DownloadOutcome, TrackInfo


class FakeWebSocket:
    def __init__(self):
        self.messages = []

    async def send_json(self, data):
        self.messages.append(data)


class FakeProvider:
    service = type("Service", (), {"value": "yt"})()
    name = "Fake"

    async def candidates(self, track):
        return [
            CandidateInfo(
                source="yt",
                url="https://example.com/audio",
                title=track.title,
                artist=track.artist,
                duration=track.duration_ms / 1000,
                score=99,
                confidence="high",
            )
        ]

    async def download(self, candidate, output_path, progress, cancel_event=None):
        output_path.write_bytes(b"x" * 60_000)
        progress["value"] = 100


def _track():
    return TrackInfo(
        id="track-id",
        title="Song",
        artist="Artist",
        duration_ms=180_000,
    )


def test_download_pipeline_uses_temp_file_and_reports_candidate(tmp_path: Path, monkeypatch):
    async def fake_tag(path, track, **kwargs):
        return {"format": "Fake", "duration": 180}

    monkeypatch.setattr(
        downloader,
        "build_providers",
        lambda services, bitrate="192": [FakeProvider()],
    )
    monkeypatch.setattr(downloader, "_tag_and_validate", fake_tag)
    monkeypatch.setattr(
        downloader,
        "validate_audio",
        lambda *args, **kwargs: {"format": "Fake", "duration": 180},
    )
    websocket = FakeWebSocket()

    outcome = asyncio.run(
        downloader.download_track(
            _track(),
            websocket,
            0,
            ["yt"],
            output_dir=tmp_path,
            overwrite="force",
        )
    )

    assert isinstance(outcome, DownloadOutcome)
    assert outcome.status == "done"
    assert (tmp_path / outcome.filename).is_file()
    assert not list((tmp_path / ".smd-tmp").glob("*.mp3"))
    assert [message["status"] for message in websocket.messages][-1] == "done"
    assert any(message["status"] == "matched" for message in websocket.messages)
    assert outcome.target == _track()
    assert outcome.selection_reason
    assert outcome.diagnostics["provider_order"] == ["yt"]
    assert outcome.diagnostics["providers"][0]["source"] == "yt"
    assert outcome.diagnostics["providers"][0]["candidates"][0]["score"] == 99
    assert outcome.diagnostics["attempts"][0]["decision"] == "selected"


def test_cancelled_job_does_not_start_network(tmp_path: Path):
    cancel = threading.Event()
    cancel.set()
    websocket = FakeWebSocket()
    outcome = asyncio.run(
        downloader.download_track(
            _track(),
            websocket,
            0,
            ["yt"],
            output_dir=tmp_path,
            cancel_event=cancel,
        )
    )
    assert outcome.status == "cancelled"
    assert not list(tmp_path.glob("*.mp3"))


def test_trusted_cover_cdn_does_not_depend_on_fake_ip_dns(monkeypatch):
    monkeypatch.setattr(
        downloader,
        "validate_public_download_url",
        lambda _: (_ for _ in ()).throw(ValueError("fake IP")),
    )
    url = "https://image-cdn-ak.spotifycdn.com/image/example"
    assert downloader._validate_cover_url(url) == url


def test_lyrics_timeout_does_not_block_tagging(tmp_path: Path, monkeypatch):
    audio_path = tmp_path / "song.mp3"
    audio_path.write_bytes(b"x" * 60_000)
    stages = []

    async def hanging_lyrics(track):
        await asyncio.sleep(1)
        return "never reached"

    async def no_cover(url):
        return None

    async def collect_stage(stage, progress):
        stages.append((stage, progress))

    monkeypatch.setattr(downloader, "find_lyrics", hanging_lyrics)
    monkeypatch.setattr(downloader, "_download_cover", no_cover)
    monkeypatch.setattr(downloader, "LYRICS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        downloader,
        "validate_audio",
        lambda *args, **kwargs: {"format": "MP3", "duration": 180},
    )
    monkeypatch.setattr(downloader, "embed_mp3_metadata", lambda *args: None)

    result = asyncio.run(
        downloader._tag_and_validate(
            audio_path,
            _track(),
            strict_duration=False,
            embed_lyrics=True,
            stage_callback=collect_stage,
        )
    )

    assert result["lyrics"] is False
    assert result["cover_embedded"] is False
    assert [stage for stage, _ in stages] == [
        "validating",
        "lyrics",
        "tagging",
    ]


def test_parallel_duplicate_skips_instead_of_overwriting(tmp_path, monkeypatch):
    calls = []

    class SlowProvider(FakeProvider):
        async def download(self, candidate, output_path, progress, cancel_event=None):
            calls.append(output_path)
            await asyncio.sleep(0.02)
            await super().download(candidate, output_path, progress, cancel_event)

    async def tag(*args, **kwargs):
        return {"format": "Fake"}

    monkeypatch.setattr(downloader, "build_providers", lambda *args: [SlowProvider()])
    monkeypatch.setattr(downloader, "_tag_and_validate", tag)
    monkeypatch.setattr(downloader, "validate_audio", lambda *args, **kwargs: {"duration": 180})

    async def run():
        return await asyncio.gather(
            *(
                downloader.download_track(_track(), FakeWebSocket(), i, ["yt"], output_dir=tmp_path)
                for i in range(3)
            )
        )

    results = asyncio.run(run())
    assert len(calls) == 1
    assert all(item.status == "done" for item in results)
    assert sum(item.skipped for item in results) == 2
    assert len(list(tmp_path.glob("*.mp3"))) == 1


def test_metadata_failure_does_not_corrupt_original(tmp_path, monkeypatch):
    song = _track()
    original = tmp_path / "Artist - Song.mp3"
    original.write_bytes(b"existing file")

    async def fail_after_edit(path, *args, **kwargs):
        path.write_bytes(b"incomplete")
        raise OSError("failure")

    monkeypatch.setattr(downloader, "_tag_and_validate", fail_after_edit)
    result = asyncio.run(
        downloader.download_track(
            song, FakeWebSocket(), 0, ["yt"], output_dir=tmp_path, overwrite="metadata"
        )
    )
    assert result.status == "error"
    assert original.read_bytes() == b"existing file"
    assert not list((tmp_path / ".smd-tmp").iterdir())


def test_archive_error_is_a_warning_after_successful_tagging(tmp_path, monkeypatch):
    song = _track()
    original = tmp_path / "Artist - Song.mp3"
    original.write_bytes(b"existing file")

    async def tag(path, *args, **kwargs):
        path.write_bytes(b"new metadata")
        return {"lrc": "[00:02.30]demo"}

    def fail_archive(*args):
        raise PermissionError("test")

    monkeypatch.setattr(downloader, "_tag_and_validate", tag)
    monkeypatch.setattr(downloader.DownloadArchive, "add", fail_archive)
    result = asyncio.run(
        downloader.download_track(
            song, FakeWebSocket(), 0, ["yt"], output_dir=tmp_path, overwrite="metadata"
        )
    )
    assert result.status == "done"
    assert result.diagnostics["warnings"] == ["archive"]
    assert original.read_bytes() == b"new metadata"
    assert "lrc" not in result.validation
    assert original.with_suffix(".lrc").read_text() == "[00:02.30]demo"
