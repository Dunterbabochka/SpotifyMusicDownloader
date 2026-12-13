"""Audio validation, metadata and safe finalization helpers."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any

from mutagen import File
from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TPUB,
    TRCK,
    TSRC,
    USLT,
    WOAS,
    ID3NoHeaderError,
)
from mutagen.mp3 import MP3, HeaderNotFoundError

from models import TrackInfo

logger = logging.getLogger(__name__)


class AudioValidationError(RuntimeError):
    """Raised when an external service returned a non-audio/corrupt file."""


def duration_tolerance(target_duration: float, *, strict: bool = True) -> float:
    """Keep the relaxed window narrow enough to exclude truncated recordings."""
    if strict:
        return max(4.0, min(10.0, target_duration * 0.05))
    return max(5.0, min(25.0, target_duration * 0.12))


def validate_audio(
    path: Path,
    target_duration: float = 0,
    *,
    strict_duration: bool = True,
) -> dict[str, Any]:
    """Validate container, minimum size and optionally approximate duration."""
    if not path.exists():
        raise AudioValidationError(f"Файл не создан: {path.name}")
    size = path.stat().st_size
    if size < 50_000:
        raise AudioValidationError(f"Файл слишком маленький: {size} байт.")

    try:
        audio = File(path)
    except Exception as exc:
        raise AudioValidationError("Не удалось прочитать аудиоконтейнер.") from exc
    if audio is None or not getattr(audio, "info", None):
        raise AudioValidationError("Скачанный файл не является распознаваемым аудио.")

    duration = float(getattr(audio.info, "length", 0) or 0)
    if not math.isfinite(duration) or duration <= 1:
        raise AudioValidationError("В аудиофайле отсутствует корректный аудиопоток.")

    difference = abs(duration - target_duration) if target_duration else 0
    # Even the relaxed path must reject previews and incomplete transfers.
    tolerance = duration_tolerance(target_duration, strict=strict_duration)
    if target_duration and difference > tolerance:
        raise AudioValidationError(
            f"Длительность отличается на {difference:.0f} с "
            f"({duration:.0f} вместо {target_duration:.0f})."
        )

    bitrate = int(getattr(audio.info, "bitrate", 0) or 0)
    return {
        "size": size,
        "duration": round(duration, 2),
        "duration_difference": round(difference, 2),
        "relaxed_duration": difference > duration_tolerance(target_duration),
        "bitrate": bitrate,
        "format": audio.__class__.__name__,
    }


def embed_mp3_metadata(
    path: Path,
    track: TrackInfo,
    cover_data: bytes | None = None,
    source_url: str = "",
    lyrics: str = "",
) -> None:
    """Write rich ID3v2.3 metadata based on the spotDL tag set."""
    try:
        audio = MP3(str(path), ID3=ID3)
    except (HeaderNotFoundError, ID3NoHeaderError) as exc:
        raise AudioValidationError("Файл не является корректным MP3.") from exc

    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    assert tags is not None

    for prefix in (
        "TIT2",
        "TPE1",
        "TPE2",
        "TALB",
        "TCON",
        "TRCK",
        "TPOS",
        "TDRC",
        "TSRC",
        "TPUB",
        "WOAS",
    ):
        tags.delall(prefix)

    tags.add(TIT2(encoding=3, text=track.title))
    tags.add(TPE1(encoding=3, text=track.artists or [track.artist]))
    tags.add(TPE2(encoding=3, text=track.album_artist or track.artist))
    if track.album:
        tags.add(TALB(encoding=3, text=track.album))
    if track.genres:
        tags.add(TCON(encoding=3, text=track.genres))
    if track.track_number:
        track_text = str(track.track_number)
        if track.tracks_count:
            track_text += f"/{track.tracks_count}"
        tags.add(TRCK(encoding=3, text=track_text))
    if track.disc_number:
        disc_text = str(track.disc_number)
        if track.disc_count:
            disc_text += f"/{track.disc_count}"
        tags.add(TPOS(encoding=3, text=disc_text))
    if track.release_date:
        tags.add(TDRC(encoding=3, text=track.release_date))
    if track.isrc:
        tags.add(TSRC(encoding=3, text=track.isrc))
    if track.publisher:
        tags.add(TPUB(encoding=3, text=track.publisher))
    if track.spotify_url:
        tags.add(WOAS(url=track.spotify_url))
    if source_url:
        tags.add(COMM(encoding=3, lang="eng", desc="Audio source", text=source_url))
    # Keep embedded lyrics, artwork and comments when no replacement was obtained.
    if lyrics:
        tags.delall("USLT")
        tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics))
    if cover_data:
        tags.delall("APIC")
        mime = "image/png" if cover_data[:4] == b"\x89PNG" else "image/jpeg"
        tags.add(
            APIC(
                encoding=3,
                mime=mime,
                type=3,
                desc="Cover",
                data=cover_data,
            )
        )
    audio.save(v2_version=3)


def atomic_finalize(temporary: Path, destination: Path) -> Path:
    """Atomically move a completed file into its final location."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temporary, destination)
    return destination


def get_embedded_spotify_url(path: Path) -> str:
    """Read the Spotify URL used for duplicate identity, if present."""
    try:
        tags = ID3(str(path))
    except Exception:
        return ""
    frames = tags.getall("WOAS")
    return str(frames[0].url) if frames else ""
