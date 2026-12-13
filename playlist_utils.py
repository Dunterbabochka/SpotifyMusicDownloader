"""Playlist artifact helpers."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from models import DownloadOutcome, TrackInfo
from utils import sanitize_filename


def create_m3u8(
    output_dir: Path,
    playlist_name: str,
    items: list[tuple[TrackInfo, DownloadOutcome]],
) -> Path | None:
    successful = [
        (track, outcome)
        for track, outcome in items
        if outcome.status == "done" and outcome.filename
    ]
    if not successful:
        return None

    destination = output_dir / f"{sanitize_filename(playlist_name)}.m3u8"
    lines = ["#EXTM3U"]
    for track, outcome in successful:
        duration = round(track.duration_ms / 1000) if track.duration_ms else -1
        label = " ".join(f"{track.artist} - {track.title}".splitlines())
        lines.append(f"#EXTINF:{duration},{label}")
        filename = outcome.filename.replace("/", os.sep)
        lines.append(f".{os.sep}{filename}" if filename.startswith("#") else filename)

    temporary = destination.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
