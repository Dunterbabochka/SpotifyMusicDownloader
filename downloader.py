"""Audio matching, downloading, validation and metadata pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from weakref import WeakValueDictionary

import aiohttp
from fastapi import WebSocket, WebSocketDisconnect

import config
from archive_store import DownloadArchive
from audio_match import RecordingVerifier
from audio_providers import (
    DownloadCancelled,
    YtDlpAudioProvider,
    build_providers,
)
from lyrics_provider import find_lyrics
from matching import (
    FORBIDDEN_WORDS,
    candidate_eligibility_reasons,
    explain_candidate,
    is_candidate_eligible,
    is_candidate_plausible,
    mp3party_candidate,
)
from media_utils import (
    AudioValidationError,
    atomic_finalize,
    duration_tolerance,
    embed_mp3_metadata,
    get_embedded_spotify_url,
    validate_audio,
)
from models import (
    AudioService,
    CandidateInfo,
    DownloadOutcome,
    OverwriteMode,
    TrackInfo,
)
from mp3party import fallback_download_mp3party, fast_download
from utils import (
    render_output_name,
    unique_path,
    validate_public_download_url,
)

logger = logging.getLogger(__name__)
_PATH_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_PATH_LOCKS_GUARD = threading.Lock()
MAX_DIRECT_DOWNLOAD_BYTES = 500 * 1024 * 1024
LYRICS_TIMEOUT_SECONDS = 12
COVER_TIMEOUT_SECONDS = 22
TRUSTED_COVER_HOST_SUFFIXES = (
    ".scdn.co",
    ".spotifycdn.com",
    ".dzcdn.net",
)


def _candidate_diagnostic(
    track: TrackInfo,
    candidate: CandidateInfo,
    min_confidence: float,
    *,
    position: int | None = None,
) -> dict[str, Any]:
    payload = candidate.model_dump(mode="json")
    eligibility_reasons = candidate_eligibility_reasons(track, candidate, min_confidence)
    payload["eligible"] = not eligibility_reasons
    payload["plausible_for_parachute"] = is_candidate_plausible(track, candidate)
    payload["eligibility_reasons"] = eligibility_reasons
    payload["reason"] = explain_candidate(track, candidate, min_confidence)
    if position is not None:
        payload["position"] = position
    return payload


def _path_lock(path: Path) -> asyncio.Lock:
    key = str(path.resolve()).casefold()
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, asyncio.Lock())


def _relative_filename(path: Path, output_dir: Path) -> str:
    try:
        return path.resolve().relative_to(output_dir.resolve()).as_posix()
    except ValueError:
        return path.name


def _write_lrc(audio_path: Path, lyrics: str) -> None:
    if not lyrics:
        return
    destination = audio_path.with_suffix(".lrc")
    temporary = destination.with_suffix(f".{uuid.uuid4().hex}.tmp")
    temporary.write_text(lyrics, encoding="utf-8")
    temporary.replace(destination)


def _record_file(
    archive: DownloadArchive,
    song: TrackInfo,
    outcome: DownloadOutcome,
    destination: Path,
    lyrics: str,
) -> None:
    """Keep a validated MP3 successful if a companion file cannot be saved."""
    for label, write, args in (
        ("lrc", _write_lrc, (destination, lyrics)),
        ("archive", archive.add, (song, outcome, destination)),
    ):
        try:
            write(*args)
        except OSError:
            logger.warning("Could not save %s for %s", label, song.id, exc_info=True)
            outcome.diagnostics.setdefault("warnings", []).append(label)


async def _send_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    try:
        await websocket.send_json(payload)
    except (WebSocketDisconnect, RuntimeError, OSError):
        logger.debug("WebSocket disconnected while sending status")


def _validate_cover_url(url: str) -> str:
    """Allow trusted artwork CDNs even when a VPN exposes fake-IP DNS."""
    parsed = urlparse(str(url).strip())
    host = (parsed.hostname or "").casefold().rstrip(".")
    if (
        parsed.scheme == "https"
        and host
        and any(
            host == suffix[1:] or host.endswith(suffix) for suffix in TRUSTED_COVER_HOST_SUFFIXES
        )
    ):
        return parsed.geturl()
    return validate_public_download_url(url)


async def _download_cover(url: str) -> bytes | None:
    if not url:
        return None
    cache_path = (
        config.CACHE_DIR / "covers" / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}.image"
    )
    try:
        if cache_path.is_file():
            data = cache_path.read_bytes()
            if data[:2] == b"\xff\xd8" or data[:4] == b"\x89PNG":
                return data
    except OSError:
        pass
    try:
        safe_url = await asyncio.to_thread(_validate_cover_url, url)
    except ValueError as exc:
        logger.warning("Rejected cover URL: %s", exc)
        return None

    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            current_url = safe_url
            data = b""
            for _ in range(5):
                current_url = await asyncio.to_thread(_validate_cover_url, current_url)
                async with session.get(current_url, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            return None
                        current_url = urljoin(current_url, location)
                        continue
                    if response.status != 200:
                        return None
                    if int(response.headers.get("Content-Length") or 0) > 10_000_000:
                        return None
                    buffer = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(buffer) + len(chunk) > 10_000_000:
                            return None
                        buffer.extend(chunk)
                    data = bytes(buffer)
                    break
            else:
                return None
    except (TimeoutError, aiohttp.ClientError):
        logger.exception("Unable to download cover for %s", safe_url)
        return None
    if data[:2] == b"\xff\xd8" or data[:4] == b"\x89PNG":
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(data)
        except OSError:
            logger.debug("Unable to cache cover %s", url)
        return data
    return None


async def _tag_and_validate(
    path: Path,
    track: TrackInfo,
    *,
    source_url: str = "",
    strict_duration: bool = True,
    embed_lyrics: bool = False,
    generate_lrc: bool = False,
    stage_callback=None,
) -> dict[str, Any]:
    async def set_stage(stage: str) -> None:
        if stage_callback:
            await stage_callback(stage, 100)

    await set_stage("validating")
    target_duration = track.duration_ms / 1000
    validation = await asyncio.to_thread(
        validate_audio,
        path,
        target_duration,
        strict_duration=strict_duration,
    )
    cover = None
    if track.cover_url:
        await set_stage("cover")
        try:
            cover = await asyncio.wait_for(
                _download_cover(track.cover_url),
                timeout=COVER_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning("Cover lookup timed out for %s", track.title)
        except Exception:
            logger.exception("Cover lookup failed for %s", track.title)

    lyrics = ""
    if embed_lyrics:
        await set_stage("lyrics")
        try:
            lyrics = await asyncio.wait_for(
                find_lyrics(track),
                timeout=LYRICS_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning("Lyrics lookup timed out for %s", track.title)
        except Exception:
            logger.exception("Lyrics lookup failed for %s", track.title)

    await set_stage("tagging")
    await asyncio.to_thread(
        embed_mp3_metadata,
        path,
        track,
        cover,
        source_url,
        lyrics,
    )
    result = await asyncio.to_thread(
        validate_audio,
        path,
        target_duration,
        strict_duration=strict_duration,
    ) | {"pre_tag": validation, "lyrics": bool(lyrics)}
    result["cover_embedded"] = bool(cover)
    result["cover_url"] = track.cover_url
    if generate_lrc and lyrics and re.search(r"\[\d{2}:\d{2}[.:]\d{2,3}\]", lyrics):
        result["lrc"] = lyrics
    return result


async def _wait_with_progress(
    task: asyncio.Task[None],
    send_status,
    progress: dict[str, float],
    cancel_event: threading.Event | None,
) -> None:
    while not task.done():
        if cancel_event and cancel_event.is_set():
            # The yt-dlp hook observes this flag and stops at the next progress event.
            await send_status("cancelling", progress.get("value", 0))
        else:
            await send_status("downloading", progress.get("value", 0))
        await asyncio.sleep(0.35)
    await task


async def download_track(
    track: TrackInfo | dict[str, Any],
    websocket: WebSocket,
    index: int,
    services: list[AudioService | str],
    use_parachute: bool = False,
    *,
    output_dir: Path | None = None,
    require_audio_match: bool = False,
    overwrite: OverwriteMode | str = OverwriteMode.SKIP,
    output_template: str = "{artists} - {title}",
    min_confidence: float = 62.0,
    bitrate: str = "192",
    embed_lyrics: bool = False,
    generate_lrc: bool = False,
    cancel_event: threading.Event | None = None,
    job_id: str = "",
) -> DownloadOutcome:
    """Download one track through the configured provider chain."""
    song = track if isinstance(track, TrackInfo) else TrackInfo.model_validate(track)
    normalized_services = [AudioService(item) for item in services]
    overwrite_mode = OverwriteMode(overwrite)
    job_output = (output_dir or config.DOWNLOADS_DIR).resolve()
    job_output.mkdir(parents=True, exist_ok=True)

    safe_name = render_output_name(output_template, song)
    normal_destination = job_output / f"{safe_name}.mp3"
    archive = DownloadArchive(job_output)
    working_path: Path | None = None
    destination = normal_destination
    is_parachute = False
    selected_candidate: CandidateInfo | None = None
    selected_source = ""
    selection_reason = ""
    verifier = RecordingVerifier(song, required=require_audio_match)
    audio_match: dict[str, Any] = {}
    diagnostics: dict[str, Any] = {
        "minimum_confidence": min_confidence,
        "use_parachute": use_parachute,
        "require_audio_match": require_audio_match,
        "provider_order": [
            *(
                [AudioService.MP3PARTY.value]
                if AudioService.MP3PARTY in normalized_services
                else []
            ),
            *([AudioService.YOUTUBE.value] if AudioService.YOUTUBE in normalized_services else []),
            *(
                [AudioService.SOUNDCLOUD.value]
                if AudioService.SOUNDCLOUD in normalized_services
                else []
            ),
        ],
        "providers": [],
        "attempts": [],
    }

    async def send_status(
        status: str,
        progress: float = 0,
        error: str = "",
        *,
        candidate: CandidateInfo | None = None,
        filename: str = "",
        skipped: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "job_id": job_id,
            "track_id": song.id,
            "index": index,
            "status": status,
            "progress": progress,
            "filename": filename,
            "error": error,
            "is_parachute": is_parachute,
            "skipped": skipped,
            "audio_match": audio_match.get("status") if status == "done" else None,
            "source": selected_source,
        }
        if candidate:
            payload["candidate"] = candidate.model_dump(mode="json")
        await _send_json(websocket, payload)

    async def verify_recording(path: Path, duration: float, attempt: dict) -> None:
        nonlocal audio_match
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Задание отменено.")
        await send_status("verifying")
        audio_match = await verifier.verify(path, duration, attempt)
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Задание отменено.")

    # The existence check and publication must share the same lock, including duplicates.
    lock = _path_lock(normal_destination)
    await lock.acquire()
    try:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Задание отменено.")

        if require_audio_match:
            await send_status("verifying")
            await verifier.prepare()
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Задание отменено.")
        archived_path = await asyncio.to_thread(archive.find, song)
        existing = archived_path or (destination if destination.is_file() else None)
        if existing and song.spotify_url:
            embedded_url = await asyncio.to_thread(get_embedded_spotify_url, existing)
            if embedded_url and embedded_url != song.spotify_url:
                existing = None
                archived_path = None
        if existing and overwrite_mode == OverwriteMode.SKIP:
            try:
                validation = await asyncio.to_thread(
                    validate_audio, existing, song.duration_ms / 1000, strict_duration=False
                )
                await verify_recording(existing, validation["duration"], validation)
            except AudioValidationError as exc:
                diagnostics["existing_file_rejected"] = str(exc)
                existing = None
            else:
                selection_reason = (
                    "Файл уже существовал, был найден по архиву или имени и прошёл проверку аудио."
                )
                outcome = DownloadOutcome(
                    track_id=song.id,
                    status="done",
                    index=index,
                    filename=_relative_filename(existing, job_output),
                    skipped=True,
                    validation=validation,
                    target=song,
                    selection_reason=selection_reason,
                    diagnostics=diagnostics,
                )
                await send_status(
                    "done",
                    100,
                    filename=outcome.filename,
                    skipped=True,
                )
                return outcome

        temporary_dir = job_output / ".smd-tmp"
        temporary_dir.mkdir(parents=True, exist_ok=True)
        working_path = temporary_dir / f"{uuid.uuid4().hex}.mp3"

        if existing and overwrite_mode == OverwriteMode.METADATA:
            # Mutagen updates files in place. Validate the edited copy before replacing the original.
            await asyncio.to_thread(shutil.copy2, existing, working_path)
            existing_info = await asyncio.to_thread(
                validate_audio, working_path, song.duration_ms / 1000, strict_duration=False
            )
            await verify_recording(working_path, existing_info["duration"], diagnostics)
            validation = await _tag_and_validate(
                working_path,
                song,
                strict_duration=False,
                embed_lyrics=embed_lyrics,
                generate_lrc=generate_lrc,
                stage_callback=send_status,
            )
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Задание отменено.")
            await asyncio.to_thread(atomic_finalize, working_path, existing)
            working_path = None
            validation["audio_match"] = audio_match
            lrc_text = validation.pop("lrc", "")
            selection_reason = "Использован существующий аудиофайл; обновлены метаданные и теги."
            outcome = DownloadOutcome(
                track_id=song.id,
                status="done",
                index=index,
                filename=_relative_filename(existing, job_output),
                skipped=True,
                validation=validation,
                target=song,
                selection_reason=selection_reason,
                diagnostics=diagnostics,
            )
            await asyncio.to_thread(_record_file, archive, song, outcome, existing, lrc_text)
            await send_status("done", 100, filename=outcome.filename, skipped=True)
            return outcome

        await send_status("searching")
        target_duration = song.duration_ms / 1000

        # Checks run inside the provider loop so a bad first hit cannot hide a valid later one.
        if AudioService.MP3PARTY in normalized_services:

            def accept_metadata(item: dict) -> bool:
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelled("Задание отменено.")
                candidate = mp3party_candidate(song, item)
                reasons = candidate_eligibility_reasons(song, candidate, min_confidence)
                item["score"] = candidate.score
                if reasons:
                    item["reason"] = ", ".join(reasons)
                return not reasons

            async def accept_audio(item: dict) -> bool:
                nonlocal is_parachute
                candidate = mp3party_candidate(song, item)
                attempt = {
                    "source": "mp3party",
                    "candidate": _candidate_diagnostic(song, candidate, min_confidence),
                    "decision": "validating",
                }
                diagnostics["attempts"].append(attempt)
                try:
                    validation = await asyncio.to_thread(
                        validate_audio,
                        working_path,
                        target_duration,
                        strict_duration=not use_parachute,
                    )
                    await verify_recording(working_path, validation["duration"], attempt)
                except AudioValidationError as exc:
                    attempt.update(decision="rejected", reason=str(exc))
                    item["reason"] = str(exc)
                    return False
                is_parachute = validation["relaxed_duration"]
                attempt.update(decision="selected", reason="Файл прошёл проверку.")
                return True

            result = await fallback_download_mp3party(
                artist=song.artist,
                title=song.title,
                output_path=working_path,
                target_duration=target_duration,
                bad_words=list(FORBIDDEN_WORDS),
                duration_tolerance=duration_tolerance(target_duration, strict=not use_parachute),
                accept_metadata=accept_metadata,
                accept_audio=accept_audio,
            )
            diagnostics["providers"].append(result.diagnostic())
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Задание отменено.")
            if result.downloaded and result.selected:
                selected_candidate = mp3party_candidate(song, result.selected)
                selected_source = AudioService.MP3PARTY.value
                selection_reason = (
                    "MP3Party прошёл проверку названия, исполнителя, версии и длительности."
                )
                if is_parachute:
                    destination = job_output / "парашут" / destination.name
                await send_status("matched", candidate=selected_candidate)
            else:
                # A partially written file must never be treated as an accepted candidate.
                working_path.unlink(missing_ok=True)

        providers = build_providers(normalized_services, bitrate)
        low_confidence_candidates: list[tuple[YtDlpAudioProvider, CandidateInfo]] = []

        attempted_urls: set[str] = set()
        if not working_path.exists():
            for provider in providers:
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelled("Задание отменено.")
                await send_status("searching")
                try:
                    candidates = await provider.candidates(song)
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    diagnostics["providers"].append(
                        {
                            "source": provider.service.value,
                            "name": provider.name,
                            "status": "search_failed",
                            "search": getattr(provider, "search_diagnostics", {}),
                            "candidates": [],
                            "error": str(exc),
                        }
                    )
                    logger.warning(
                        "%s search failed for %s: %s",
                        provider.name,
                        song.title,
                        exc,
                    )
                    continue
                provider_diagnostic = {
                    "source": provider.service.value,
                    "name": provider.name,
                    "status": "searched",
                    "search": getattr(provider, "search_diagnostics", {}),
                    "candidates": [
                        _candidate_diagnostic(song, candidate, min_confidence, position=position)
                        for position, candidate in enumerate(candidates[:8], start=1)
                    ],
                }
                diagnostics["providers"].append(provider_diagnostic)
                low_confidence_candidates.extend(
                    (provider, candidate)
                    for candidate in candidates[:3]
                    if is_candidate_plausible(song, candidate)
                )
                accepted = [
                    candidate
                    for candidate in candidates
                    if is_candidate_eligible(song, candidate, min_confidence)
                ]
                for candidate in accepted[:3]:
                    attempted_urls.add(candidate.url)
                    attempt_diagnostic = {
                        "source": provider.service.value,
                        "decision": "attempted",
                        "candidate": _candidate_diagnostic(
                            song,
                            candidate,
                            min_confidence,
                        ),
                        "reason": "Кандидат прошёл минимальный порог уверенности и поставлен на скачивание.",
                    }
                    diagnostics["attempts"].append(attempt_diagnostic)
                    selected_source = provider.service.value
                    selected_candidate = candidate
                    await send_status("matched", candidate=candidate)
                    progress = {"value": 0.0}
                    task = asyncio.create_task(
                        provider.download(
                            candidate,
                            working_path,
                            progress,
                            cancel_event,
                        )
                    )
                    try:
                        await _wait_with_progress(task, send_status, progress, cancel_event)
                        validation = await asyncio.to_thread(
                            validate_audio,
                            working_path,
                            target_duration,
                            strict_duration=True,
                        )
                        await verify_recording(
                            working_path, validation["duration"], attempt_diagnostic
                        )
                        selection_reason = (
                            f"Выбран {provider.name}: кандидат получил {candidate.score:.1f}%, "
                            f"что не ниже порога {min_confidence:.1f}%; скачивание и строгая "
                            "проверка длительности прошли успешно."
                        )
                        attempt_diagnostic["decision"] = "selected"
                        attempt_diagnostic["reason"] = selection_reason
                        break
                    except DownloadCancelled:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "%s candidate failed for %s: %s",
                            provider.name,
                            song.title,
                            exc,
                        )
                        attempt_diagnostic["decision"] = "download_failed"
                        attempt_diagnostic["reason"] = (
                            f"Кандидат не прошёл скачивание или проверку: {exc}"
                        )
                        working_path.unlink(missing_ok=True)
                if working_path.exists():
                    break

        if not working_path.exists() and use_parachute:
            low_confidence_candidates.sort(key=lambda item: item[1].score, reverse=True)
            remaining = [
                (provider, candidate)
                for provider, candidate in low_confidence_candidates
                if candidate.url not in attempted_urls
            ]
            for provider, candidate in remaining[:4]:
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelled("Задание отменено.")
                is_parachute = True
                selected_source = provider.service.value
                selected_candidate = candidate
                attempt_diagnostic = {
                    "source": provider.service.value,
                    "decision": "parachute_attempt",
                    "parachute": True,
                    "candidate": _candidate_diagnostic(
                        song,
                        candidate,
                        min_confidence,
                    ),
                    "reason": (
                        "Обычный путь не дал готового файла; включён режим «парашюта», "
                        "поэтому используется только кандидат с достаточным совпадением "
                        "названия и исполнителя и смягчённой проверкой длительности."
                    ),
                }
                diagnostics["attempts"].append(attempt_diagnostic)
                await send_status("matched", candidate=candidate)
                progress = {"value": 0.0}
                task = asyncio.create_task(
                    provider.download(
                        candidate,
                        working_path,
                        progress,
                        cancel_event,
                    )
                )
                try:
                    await _wait_with_progress(task, send_status, progress, cancel_event)
                    validation = await asyncio.to_thread(
                        validate_audio,
                        working_path,
                        target_duration,
                        strict_duration=False,
                    )
                    await verify_recording(working_path, validation["duration"], attempt_diagnostic)
                    selection_reason = (
                        f"Выбран {provider.name} через «парашют»: обычный путь не дал "
                        "готового файла, но этот вариант прошёл проверку названия и "
                        "исполнителя, а также смягчённую проверку длительности."
                    )
                    attempt_diagnostic["decision"] = "selected"
                    attempt_diagnostic["reason"] = selection_reason
                    destination = job_output / "парашут" / destination.name
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    logger.warning("Parachute candidate failed: %s", exc)
                    attempt_diagnostic["decision"] = "download_failed"
                    attempt_diagnostic["reason"] = f"Попытка «парашюта» не удалась: {exc}"
                    working_path.unlink(missing_ok=True)

        if not working_path.exists():
            best = low_confidence_candidates[0][1] if low_confidence_candidates else None
            suffix = f" Лучший кандидат: {best.title} ({best.score:.0f}%)." if best else ""
            failed_attempts = [
                attempt
                for attempt in diagnostics["attempts"]
                if attempt.get("decision") == "download_failed"
            ]
            if any(
                item.get("audio_match", {}).get("status") == "mismatch"
                for item in diagnostics["attempts"]
            ):
                raise LookupError(
                    "Ни одна запись не прошла проверку. Звук не совпал с фрагментом Spotify."
                )
            if failed_attempts:
                last_reason = str(failed_attempts[-1].get("reason") or "")
                last_reason = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", last_reason)
                selection_reason = "Подходящие кандидаты найдены, но источник не дал скачать файл."
                if last_reason:
                    selection_reason += f" Последняя причина: {last_reason}"
                raise LookupError(selection_reason)
            selection_reason = "Подходящий кандидат не найден." + (
                f" Лучший найденный вариант: {best.title} ({best.score:.0f}%)." if best else ""
            )
            raise LookupError(f"Подходящая аудиозапись не найдена.{suffix}")

        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Задание отменено.")
        validation = await _tag_and_validate(
            working_path,
            song,
            source_url=selected_candidate.url if selected_candidate else "",
            strict_duration=not is_parachute,
            embed_lyrics=embed_lyrics,
            generate_lrc=generate_lrc,
            stage_callback=send_status,
        )
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Задание отменено.")
        validation["audio_match"] = audio_match
        destination.parent.mkdir(parents=True, exist_ok=True)
        if overwrite_mode != OverwriteMode.FORCE:
            destination = unique_path(destination)
        await asyncio.to_thread(atomic_finalize, working_path, destination)
        working_path = None
        lrc_text = validation.pop("lrc", "")

        filename = _relative_filename(destination, job_output)
        outcome = DownloadOutcome(
            track_id=song.id,
            status="done",
            index=index,
            filename=filename,
            is_parachute=is_parachute,
            source=selected_source,
            candidate=selected_candidate,
            validation=validation,
            target=song,
            selection_reason=selection_reason,
            diagnostics=diagnostics,
        )
        await asyncio.to_thread(_record_file, archive, song, outcome, destination, lrc_text)
        await send_status(
            "done",
            100,
            candidate=selected_candidate,
            filename=filename,
        )
        return outcome
    except DownloadCancelled as exc:
        outcome = DownloadOutcome(
            track_id=song.id,
            status="cancelled",
            index=index,
            error=str(exc),
            target=song,
            selection_reason=selection_reason or "Задание отменено до завершения трека.",
            diagnostics=diagnostics,
        )
        await send_status("cancelled", error=str(exc))
        return outcome
    except Exception as exc:
        logger.exception("Track download failed: %s - %s", song.artist, song.title)
        outcome = DownloadOutcome(
            track_id=song.id,
            status="error",
            index=index,
            error=str(exc),
            source=selected_source,
            candidate=selected_candidate,
            target=song,
            selection_reason=selection_reason or "Скачивание завершилось ошибкой.",
            diagnostics=diagnostics,
        )
        await send_status(
            "error",
            error=str(exc),
            candidate=selected_candidate,
        )
        return outcome
    finally:
        lock.release()
        if working_path:
            working_path.unlink(missing_ok=True)
            for sibling in working_path.parent.glob(f"{working_path.stem}.*"):
                sibling.unlink(missing_ok=True)


async def _stream_direct_mp3(url: str, output_path: Path) -> None:
    safe_url = await asyncio.to_thread(validate_public_download_url, url)
    timeout = aiohttp.ClientTimeout(total=300)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
        )
    }
    size = 0
    async with aiohttp.ClientSession(timeout=timeout) as session:
        current_url = safe_url
        for _ in range(5):
            current_url = await asyncio.to_thread(validate_public_download_url, current_url)
            async with session.get(current_url, headers=headers, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise RuntimeError("Сервер вернул пустой redirect.")
                    current_url = urljoin(current_url, location)
                    continue
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status} при скачивании файла.")
                declared = int(response.headers.get("Content-Length") or 0)
                if declared > MAX_DIRECT_DOWNLOAD_BYTES:
                    raise RuntimeError("Файл превышает допустимый размер 500 МБ.")
                with output_path.open("wb") as file:
                    async for chunk in response.content.iter_chunked(256 * 1024):
                        size += len(chunk)
                        if size > MAX_DIRECT_DOWNLOAD_BYTES:
                            raise RuntimeError("Файл превышает допустимый размер 500 МБ.")
                        file.write(chunk)
                return
        raise RuntimeError("Слишком много перенаправлений.")


async def _download_mp3party_url(url: str, output_path: Path) -> None:
    match = re.search(r"/music/(\d+)", url)
    if not match:
        raise ValueError("Не удалось извлечь ID из ссылки MP3Party.")
    track_id = match.group(1)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
        ),
        "Referer": "https://mp3party.net/",
    }
    async with aiohttp.ClientSession() as session:
        for candidate_url in (
            f"https://dl2.mp3party.net/online/{track_id}.mp3",
            f"https://dl2.mp3party.net/download/{track_id}",
        ):
            data = await fast_download(session, candidate_url, headers, num_chunks=8)
            if data and len(data) > 50_000:
                await asyncio.to_thread(output_path.write_bytes, data)
                return
    raise RuntimeError("MP3Party не вернул аудиофайл.")


async def download_by_url(
    track: TrackInfo | dict[str, Any],
    url: str,
    websocket: WebSocket,
    *,
    output_dir: Path | None = None,
    require_audio_match: bool = False,
    overwrite: OverwriteMode | str = OverwriteMode.FORCE,
    output_template: str = "{artists} - {title}",
    job_id: str = "",
    bitrate: str = "192",
    embed_lyrics: bool = False,
    generate_lrc: bool = False,
) -> DownloadOutcome:
    """Download a user-confirmed public URL and apply Spotify metadata."""
    song = track if isinstance(track, TrackInfo) else TrackInfo.model_validate(track)
    job_output = (output_dir or config.DOWNLOADS_DIR).resolve()
    overwrite_mode = OverwriteMode(overwrite)
    safe_name = render_output_name(output_template, song)
    destination = job_output / f"{safe_name}.mp3"
    temporary_dir = job_output / ".smd-tmp"
    temporary_dir.mkdir(parents=True, exist_ok=True)
    working_path = temporary_dir / f"{uuid.uuid4().hex}.mp3"

    audio_match = {}

    async def send(status: str, progress: float = 0, error: str = "") -> None:
        await _send_json(
            websocket,
            {
                "job_id": job_id,
                "track_id": song.id,
                "status": status,
                "progress": progress,
                "error": error,
                "filename": _relative_filename(destination, job_output),
                "is_parachute": False,
                "source": "manual",
                "audio_match": audio_match.get("status") if status == "done" else None,
            },
        )

    try:
        safe_url = await asyncio.to_thread(validate_public_download_url, url)
        verifier = RecordingVerifier(song, required=require_audio_match)
        if require_audio_match:
            await send("verifying")
            await verifier.prepare()
        await send("downloading", 0)
        host = safe_url.casefold()
        if "mp3party.net/music/" in host:
            await _download_mp3party_url(safe_url, working_path)
        elif safe_url.lower().split("?", 1)[0].endswith(".mp3"):
            await _stream_direct_mp3(safe_url, working_path)
        else:
            allowed_media_hosts = {
                "youtube.com",
                "www.youtube.com",
                "music.youtube.com",
                "youtu.be",
                "soundcloud.com",
                "www.soundcloud.com",
            }
            host_name = (urlparse(safe_url).hostname or "").casefold()
            if host_name not in allowed_media_hosts:
                raise ValueError(
                    "Для произвольного сайта укажите прямую ссылку, оканчивающуюся на .mp3."
                )
            service = AudioService.SOUNDCLOUD if "soundcloud.com" in host else AudioService.YOUTUBE
            provider = YtDlpAudioProvider(service, bitrate)
            candidate = CandidateInfo(
                source=service.value,
                url=safe_url,
                title=song.title,
                artist=song.artist,
                duration=song.duration_ms / 1000,
                verified=True,
                score=100,
                confidence="high",
            )
            progress = {"value": 0.0}
            task = asyncio.create_task(provider.download(candidate, working_path, progress))
            await _wait_with_progress(task, send, progress, None)

        await send("verifying")
        info = await asyncio.to_thread(
            validate_audio, working_path, song.duration_ms / 1000, strict_duration=False
        )
        audio_match = await verifier.verify(working_path, info["duration"], {})
        validation = await _tag_and_validate(
            working_path,
            song,
            source_url=safe_url,
            strict_duration=False,
            embed_lyrics=embed_lyrics,
            generate_lrc=generate_lrc,
            stage_callback=send,
        )
        validation["audio_match"] = audio_match
        async with _path_lock(destination):
            if overwrite_mode != OverwriteMode.FORCE:
                destination = unique_path(destination)
            await asyncio.to_thread(atomic_finalize, working_path, destination)
            lrc_text = validation.pop("lrc", "")
            outcome = DownloadOutcome(
                track_id=song.id,
                status="done",
                filename=_relative_filename(destination, job_output),
                source="manual",
                validation=validation,
            )
            await asyncio.to_thread(
                _record_file, DownloadArchive(job_output), song, outcome, destination, lrc_text
            )
        await send("done", 100)
        return outcome
    except Exception as exc:
        logger.exception("Manual URL download failed for %s", song.title)
        await send("error", error=str(exc))
        return DownloadOutcome(
            track_id=song.id,
            status="error",
            error=str(exc),
            source="manual",
        )
    finally:
        working_path.unlink(missing_ok=True)
        for sibling in working_path.parent.glob(f"{working_path.stem}.*"):
            sibling.unlink(missing_ok=True)
