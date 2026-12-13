"""Per-output-directory archive for duplicate detection and resumability."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from models import DownloadOutcome, TrackInfo

_ARCHIVE_LOCKS: dict[str, threading.RLock] = {}
_ARCHIVE_LOCKS_GUARD = threading.Lock()


class DownloadArchive:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir.resolve()
        self.path = self.output_dir / ".spotify-downloads.json"
        key = str(self.path.resolve()).casefold()
        with _ARCHIVE_LOCKS_GUARD:
            self._lock = _ARCHIVE_LOCKS.setdefault(key, threading.RLock())

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def find(self, track: TrackInfo) -> Path | None:
        with self._lock:
            entry = self._load().get(track.id)
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                return None
            try:
                path = Path(entry["path"]).resolve()
            except (OSError, ValueError):
                return None
            if path.suffix.casefold() != ".mp3" or not path.is_relative_to(self.output_dir):
                return None
            return path if path.is_file() else None

    def add(self, track: TrackInfo, outcome: DownloadOutcome, path: Path) -> None:
        with self._lock:
            path = path.resolve()
            if not path.is_relative_to(self.output_dir):
                raise ValueError("Archive path is outside the output directory.")
            data = self._load()
            data[track.id] = {
                "path": str(path.resolve()),
                "spotify_url": track.spotify_url,
                "title": track.title,
                "artist": track.artist,
                "source": outcome.source,
                "is_parachute": outcome.is_parachute,
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
