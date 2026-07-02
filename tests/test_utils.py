from pathlib import Path

import pytest

from models import TrackInfo
from utils import (
    render_output_name,
    safe_child_path,
    sanitize_filename,
    validate_spotify_url,
)


def test_sanitize_filename_handles_windows_edge_cases():
    assert sanitize_filename("  CON.  ") == "_CON"
    assert sanitize_filename('a<b>c:"d"') == "a_b_c__d_"
    assert sanitize_filename("...") == "track"


def test_safe_child_path_blocks_traversal(tmp_path: Path):
    assert safe_child_path(tmp_path, "album/song.mp3").is_relative_to(tmp_path)
    with pytest.raises(ValueError):
        safe_child_path(tmp_path, "../secret.txt")


def test_validate_spotify_url():
    assert "/track/" in validate_spotify_url(
        "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
    )
    with pytest.raises(ValueError):
        validate_spotify_url("https://example.com/track/abc")


def test_output_template_is_safe():
    track = TrackInfo(
        id="abc",
        title='A/B: "Song"',
        artist="Artist",
        album="Album",
        duration_ms=1000,
    )
    assert render_output_name("{album}/{artists} - {title}", track) == (
        "Album_Artist - A_B_ _Song_"
    )
