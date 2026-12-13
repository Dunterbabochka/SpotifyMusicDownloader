from pathlib import Path

from models import DownloadOutcome, TrackInfo
from playlist_utils import create_m3u8


def test_create_m3u_preserves_playlist_order(tmp_path: Path):
    first = TrackInfo(
        id="one",
        title="First",
        artist="Artist",
        duration_ms=61_000,
    )
    second = first.model_copy(update={"id": "two", "title": "Second"})
    path = create_m3u8(
        tmp_path,
        "My Playlist",
        [
            (first, DownloadOutcome(track_id="one", status="done", filename="1.mp3")),
            (second, DownloadOutcome(track_id="two", status="done", filename="2.mp3")),
        ],
    )
    assert path is not None
    content = path.read_text(encoding="utf-8")
    assert content.index("First") < content.index("Second")
    assert "#EXTINF:61" in content


def test_m3u_escapes_control_lines(tmp_path):
    track = TrackInfo(id="1", title="Song\n#Fake", artist="Singer")
    result = DownloadOutcome(track_id="1", status="done", filename="#song.mp3")
    path = create_m3u8(tmp_path, "Name", [(track, result)])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert not lines[-1].startswith("#")
