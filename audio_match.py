"""Compare a downloaded recording against the public excerpt for one Spotify track."""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import numpy as np

from audio_providers import find_executable
from media_utils import AudioValidationError
from models import TrackInfo
from spotify_page import fetch_preview

logger = logging.getLogger(__name__)
RATE = 8000
HOP = 320
WINDOW = 1024
MAX_SECONDS = 900


def _decode(ffmpeg: str, source: Path | bytes) -> np.ndarray:
    """Decode bounded mono PCM. A downloaded file cannot reference other inputs."""
    clip = isinstance(source, bytes)
    command = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "pipe" if clip else "file",
        "-f",
        "mp3",
        "-i",
        "pipe:0" if clip else str(source),
        "-t",
        "35" if clip else str(MAX_SECONDS),
        "-ac",
        "1",
        "-ar",
        str(RATE),
        "-f",
        "f32le",
        "pipe:1",
    ]
    result = subprocess.run(
        command,
        input=source if clip else None,
        capture_output=True,
        check=True,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return np.frombuffer(result.stdout, dtype="<f4")


def _features(samples: np.ndarray) -> np.ndarray:
    """Log energy in frequency bands every 40 ms, normalized for level and equalization."""
    if len(samples) < RATE * 8 or not np.isfinite(samples).all():
        raise ValueError("Недостаточно аудио для сравнения.")
    frames = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::HOP]
    edges = np.unique(np.geomspace(10, 465, 38).astype(int))
    values = np.empty((len(frames), len(edges) - 1), dtype=np.float32)
    window = np.hanning(WINDOW).astype(np.float32)
    for start in range(0, len(frames), 512):
        block = frames[start : start + 512] * window
        magnitude = np.abs(np.fft.rfft(block, axis=1))
        bands = np.add.reduceat(magnitude, edges, axis=1)[:, :-1]
        values[start : start + len(block)] = np.log(bands + 1e-4)
    values -= values.mean(axis=1, keepdims=True)
    values -= values.mean(axis=0, keepdims=True)
    return values / np.maximum(np.linalg.norm(values, axis=1, keepdims=True), 1e-6)


def compare_audio(reference: np.ndarray, recording: np.ndarray) -> dict[str, Any]:
    """Align the whole clip at one offset and require agreement across its sections."""
    if len(recording) < len(reference):
        return {"status": "mismatch", "reason": "Файл короче фрагмента Spotify."}
    length = 1 << (len(reference) + len(recording) - 1).bit_length()
    product = np.fft.rfft(recording, n=length, axis=0)
    product *= np.conj(np.fft.rfft(reference, n=length, axis=0))
    alignment = np.fft.irfft(product.sum(axis=1), n=length)
    offset = int(alignment[: len(recording) - len(reference) + 1].argmax())
    scores = (reference * recording[offset : offset + len(reference)]).sum(axis=1)
    sections = [float(part.mean()) for part in np.array_split(scores, 6)]
    # A shared intro or a short sample in a remix is not sufficient.
    matched = scores.mean() >= 0.70 and sum(score >= 0.60 for score in sections) >= 5
    return {
        "status": "matched" if matched else "mismatch",
        "offset_seconds": round(offset * HOP / RATE, 2),
        "similarity": round(float(scores.mean()), 3),
        "sections": [round(score, 3) for score in sections],
    }


class RecordingVerifier:
    """One reference per track, shared by retries. Neither MP3 nor clip is uploaded."""

    def __init__(self, track: TrackInfo, *, required: bool = False):
        self.track = track
        self.required = required
        self.ffmpeg = find_executable("ffmpeg")
        self._reference: np.ndarray | None = None
        self._loaded = False

    def _load_reference(self) -> np.ndarray | None:
        if not self.ffmpeg or not re.fullmatch(r"[a-zA-Z0-9]{22}", self.track.id):
            return None
        clip = fetch_preview(self.track.id)
        if not clip:
            return None
        features = _features(_decode(self.ffmpeg, clip))
        if np.mean(np.linalg.norm(features, axis=1)) < 0.8:
            return None
        return features

    def _compare(self, path: Path) -> dict[str, Any]:
        return compare_audio(self._reference, _features(_decode(self.ffmpeg, path)))

    async def prepare(self) -> None:
        """In strict mode, fail once before requesting any audio from providers."""
        if self.track.duration_ms > MAX_SECONDS * 1000:
            if self.required:
                raise AudioValidationError("Сверка звука доступна для треков до 15 минут.")
            self._loaded = True
        if not self._loaded:
            self._loaded = True
            try:
                self._reference = await asyncio.wait_for(
                    asyncio.to_thread(self._load_reference), 15
                )
            except Exception:
                logger.debug("Reference unavailable for %s", self.track.id, exc_info=True)
        if self.required and self._reference is None:
            raise AudioValidationError(
                "Нельзя подтвердить запись. Недоступен фрагмент Spotify или FFmpeg."
            )

    async def verify(self, path: Path, duration: float, report: dict) -> dict:
        await self.prepare()
        if self._reference is None or duration > MAX_SECONDS:
            result = {"status": "unavailable"}
        else:
            try:
                result = await asyncio.to_thread(self._compare, path)
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                report["audio_match"] = {"status": "decode_error"}
                raise AudioValidationError("Не удалось декодировать запись для сравнения.") from exc
        report["audio_match"] = result
        if result["status"] == "mismatch":
            raise AudioValidationError("Аудиозапись не совпадает с фрагментом Spotify.")
        if self.required and result["status"] != "matched":
            raise AudioValidationError("Не удалось подтвердить совпадение звука.")
        return result
