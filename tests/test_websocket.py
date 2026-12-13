import asyncio

import pytest
from fastapi.testclient import TestClient

import api
import config
from jobs import JobManager
from models import DownloadOutcome

TRACK = {"id": "abc", "title": "Test", "artist": "Artist"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOWNLOADS_DIR", tmp_path)
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(api, "JOB_MANAGER", JobManager())
    return TestClient(api.app)


def test_websocket_validation_is_json_serializable(client):
    with client.websocket_connect("/ws/download") as socket:
        socket.send_json({"tracks": [TRACK], "services": []})
        reply = socket.receive_json()
        assert "источник" in reply["details"][0]["msg"]
        assert "ctx" not in reply["details"][0]
    with client.websocket_connect("/ws/download") as socket:
        socket.send_text("{")
        assert "error" in socket.receive_json()


def test_job_survives_one_crash_and_report_write_failure(client, monkeypatch, tmp_path):
    async def download(track, socket, index, *args, **kwargs):
        if index == 0:
            raise OSError("Test error")
        return DownloadOutcome(track_id=track.id, index=index, status="done", filename="test.mp3")

    def fail_m3u(*args):
        raise PermissionError("Test error")

    monkeypatch.setattr(api, "download_track", download)
    monkeypatch.setattr(api, "create_m3u8", fail_m3u)
    (tmp_path / "reports").write_text("not a folder")
    with client.websocket_connect("/ws/download") as socket:
        socket.send_json({"tracks": [TRACK, TRACK], "create_m3u": True})
        start = socket.receive_json()
        assert start["status"] == "job_started"
        assert socket.receive_json()["status"] == "error"
        assert socket.receive_json()["status"] == "finalizing"
        done = socket.receive_json()
        assert done["status"] == "all_done"
        assert done["failed"] == done["success"] == 1
        assert len(done["warnings"]) == 2
    url = "/api/jobs/" + start["job_id"]
    assert client.post(url + "/cancel").json()["status"] == "completed"
    assert client.get(url + "/report").status_code == 503
    assert client.get(url).json()["processed"] == 2


def test_cancel_includes_queued_rows_in_report(client, monkeypatch):
    async def cancel(track, socket, index, *args, cancel_event, **kwargs):
        await socket.send_json({"status": "searching", "index": index})
        assert await asyncio.to_thread(cancel_event.wait, 3)
        return DownloadOutcome(track_id=track.id, index=index, status="cancelled")

    monkeypatch.setattr(config, "MAX_CONCURRENT_DOWNLOADS", 1)
    monkeypatch.setattr(api, "download_track", cancel)
    with client.websocket_connect("/ws/download") as socket:
        socket.send_json({"tracks": [TRACK] * 4})
        job = socket.receive_json()
        assert socket.receive_json()["status"] == "searching"
        socket.send_json({"action": "cancel"})
        assert socket.receive_json()["status"] == "finalizing"
        done = socket.receive_json()
        assert done["status"] == "all_done" and done["job_status"] == "cancelled"
        assert done["cancelled"] == done["total"] == 4
    report = client.get("/api/jobs/" + job["job_id"] + "/report").json()
    assert [track["index"] for track in report["tracks"]] == list(range(4))
    assert report["finished_at"]


def test_retry_receives_original_row_index(client, monkeypatch):
    async def failed(track, socket, *args, **kwargs):
        await socket.send_json({"status": "error", "track_id": track.id})
        return DownloadOutcome(track_id=track.id, status="error")

    monkeypatch.setattr(api, "download_track", failed)
    with client.websocket_connect("/ws/parachute") as socket:
        for index in (0, 3):
            socket.send_json({"action": "retry", "track": TRACK, "row_index": index})
            assert socket.receive_json()["row_index"] == index


def test_strict_check_requested_for_download_and_both_retry_paths(client, monkeypatch):
    requested = []

    async def download(track, socket, *args, require_audio_match, **kwargs):
        requested.append(("search", require_audio_match))
        await socket.send_json({"status": "error", "track_id": track.id})
        return DownloadOutcome(track_id=track.id, status="error")

    async def direct(track, url, socket, *args, require_audio_match, **kwargs):
        requested.append(("url", require_audio_match))
        await socket.send_json({"status": "error", "track_id": track.id})
        return DownloadOutcome(track_id=track.id, status="error")

    monkeypatch.setattr(api, "download_track", download)
    monkeypatch.setattr(api, "download_by_url", direct)
    with client.websocket_connect("/ws/download") as socket:
        socket.send_json({"tracks": [TRACK], "require_audio_match": True})
        for _ in range(4):
            if socket.receive_json()["status"] == "all_done":
                break
    with client.websocket_connect("/ws/parachute") as socket:
        for action in ("retry", "download_url"):
            socket.send_json(
                {
                    "action": action,
                    "url": "https://example.com/song.mp3",
                    "track": TRACK,
                    "require_audio_match": True,
                }
            )
            assert socket.receive_json()["status"] == "error"
    assert requested == [("search", True), ("search", True), ("url", True)]
