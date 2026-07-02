"""Small persistent, thread-safe TTL cache for external metadata."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class PersistentTTLCache:
    def __init__(self, path: Path, ttl_seconds: int, max_items: int = 200) -> None:
        self.path = path
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] | None = None

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._data is not None:
            return self._data
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self._data, dict):
                self._data = {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            self._data = {}
        return self._data

    def get(self, key: str) -> Any | None:
        with self._lock:
            data = self._load()
            entry = data.get(key)
            if not entry:
                return None
            if time.time() - float(entry.get("stored_at", 0)) > self.ttl_seconds:
                data.pop(key, None)
                self._save()
                return None
            return entry.get("value")

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            data = self._load()
            data[key] = {"stored_at": time.time(), "value": value}
            if len(data) > self.max_items:
                oldest = sorted(
                    data,
                    key=lambda item: float(data[item].get("stored_at", 0)),
                )
                for item in oldest[: len(data) - self.max_items]:
                    data.pop(item, None)
            self._save()

    def clear(self) -> None:
        with self._lock:
            self._data = {}
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        try:
            temporary.write_text(
                json.dumps(self._data or {}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError:
            logger.exception("Unable to persist cache %s", self.path)
