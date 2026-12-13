"""In-memory download job management with cancellation and reports."""

from __future__ import annotations

import json
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from models import DownloadOutcome


def _sanitize_report_value(value: Any, private_roots: tuple[Path, ...]) -> Any:
    """Remove local absolute paths while preserving useful diagnostic text."""
    if isinstance(value, dict):
        return {
            str(key): _sanitize_report_value(item, private_roots) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_report_value(item, private_roots) for item in value]
    if isinstance(value, str):
        sanitized = value
        replacements = (
            (str(private_roots[0]), "<downloads>"),
            (str(private_roots[1]), "<home>"),
        )
        for private_path, marker in replacements:
            if private_path:
                sanitized = sanitized.replace(private_path, marker)
                sanitized = sanitized.replace(private_path.replace(chr(92), "/"), marker)
        sanitized = re.sub(
            r"(?i)\b[A-Z]:[\\/][^\s\"']+",
            "<local-path>",
            sanitized,
        )
        return sanitized
    return value


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass
class DownloadJob:
    output_dir: Path
    total: int
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: JobStatus = JobStatus.QUEUED
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    outcomes: list[DownloadOutcome] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _report_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def start(self) -> None:
        with self._lock:
            self.status = JobStatus.RUNNING

    def record(self, outcome: DownloadOutcome) -> None:
        with self._lock:
            self.outcomes.append(outcome)

    def add_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.events.append({"at": datetime.now(UTC).isoformat(), **event})
            self.events = self.events[-2000:]

    def cancel(self) -> None:
        with self._lock:
            if self.finished_at is not None:
                return
            self.cancel_event.set()
            self.status = JobStatus.CANCELLED

    def finish(self) -> None:
        with self._lock:
            if self.finished_at is not None:
                return
            self.finished_at = datetime.now(UTC)
            self.status = JobStatus.CANCELLED if self.cancel_event.is_set() else JobStatus.COMPLETED

    def summary(self) -> dict[str, Any]:
        with self._lock:
            outcomes = list(self.outcomes)
            return {
                "job_id": self.id,
                "status": self.status,
                "output_dir": str(self.output_dir),
                "total": self.total,
                "processed": len(outcomes),
                "success": sum(item.status == "done" for item in outcomes),
                "failed": sum(item.status == "error" for item in outcomes),
                "cancelled": sum(item.status == "cancelled" for item in outcomes),
                "skipped": sum(item.skipped for item in outcomes),
                "parachute": sum(item.is_parachute for item in outcomes),
                "created_at": self.created_at.isoformat(),
                "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            }

    def report(self) -> dict[str, Any]:
        with self._lock:
            summary = self.summary()
            summary.pop("output_dir", None)
            outcomes = sorted(
                self.outcomes,
                key=lambda outcome: (
                    outcome.index is None,
                    outcome.index if outcome.index is not None else 0,
                ),
            )
            report = {
                "schema_version": 2,
                "report_type": "spotify_music_downloader_diagnostics",
                "privacy": (
                    "Локальные каталоги, cookies и токены в этот отчёт не включаются. "
                    "Перед публикацией всё равно просмотрите файл."
                ),
                **summary,
                "environment": dict(self.metadata),
                "settings": dict(self.settings),
                "tracks": [outcome.model_dump(mode="json") for outcome in outcomes],
                "events": list(self.events),
            }
        return _sanitize_report_value(
            report,
            (self.output_dir.resolve(), Path.home().resolve()),
        )

    def save_report(self, directory: Path) -> Path:
        with self._report_lock:
            directory.mkdir(parents=True, exist_ok=True)
            destination = directory / f"{self.id}.json"
            temporary = destination.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(self.report(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(destination)
            return destination


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, DownloadJob] = {}
        self._lock = threading.RLock()

    def create(
        self,
        output_dir: Path,
        total: int,
        *,
        settings: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> DownloadJob:
        job = DownloadJob(
            output_dir=output_dir.resolve(),
            total=total,
            settings=dict(settings or {}),
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._jobs[job.id] = job
            if len(self._jobs) > 100:
                finished = [item for item in self._jobs.values() if item.finished_at is not None]
                for item in sorted(finished, key=lambda entry: entry.created_at)[:-50]:
                    self._jobs.pop(item.id, None)
        return job

    def get(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> DownloadJob | None:
        job = self.get(job_id)
        if job:
            job.cancel()
        return job

    def cancel_all(self) -> int:
        """Request cancellation for every unfinished job."""
        with self._lock:
            active = [job for job in self._jobs.values() if job.finished_at is None]
        for job in active:
            job.cancel()
        return len(active)


JOB_MANAGER = JobManager()
