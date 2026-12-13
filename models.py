"""Typed request, track, candidate and result models."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import config
from utils import validate_spotify_url


class FetchMode(StrEnum):
    COMBO = "combo"
    SPOTIFY_SCRAPER = "spotifyscraper"
    CHOSIC = "chosic"


class AudioService(StrEnum):
    YOUTUBE = "yt"
    SOUNDCLOUD = "sc"
    MP3PARTY = "mp3party"


class OverwriteMode(StrEnum):
    SKIP = "skip"
    METADATA = "metadata"
    FORCE = "force"
    COPY = "copy"


class AudioBitrate(StrEnum):
    KBPS_128 = "128"
    KBPS_192 = "192"
    KBPS_320 = "320"


class PlaylistRequest(BaseModel):
    url: str = Field(max_length=4096)
    fetch_mode: FetchMode = FetchMode.COMBO
    refresh: bool = False
    offline: bool = False

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return validate_spotify_url(value)


class TrackInfo(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=1000)
    artist: str = Field(min_length=1, max_length=1000)
    album: str = Field(default="", max_length=1000)
    cover_url: str = ""
    duration_ms: int = Field(default=0, ge=0, le=86_400_000)
    isrc: str | None = None
    spotify_url: str | None = None
    artists: list[str] = Field(default_factory=list)
    album_artist: str = ""
    genres: list[str] = Field(default_factory=list)
    disc_number: int | None = Field(default=None, ge=1)
    disc_count: int | None = Field(default=None, ge=1)
    track_number: int | None = Field(default=None, ge=1)
    tracks_count: int | None = Field(default=None, ge=1)
    release_date: str = ""
    explicit: bool | None = None
    publisher: str = ""
    copyright_text: str = ""
    playlist_name: str = ""
    playlist_position: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def populate_derived_fields(self) -> TrackInfo:
        if not self.artists:
            self.artists = [part.strip() for part in self.artist.split(",") if part.strip()]
        if not self.album_artist and self.artists:
            self.album_artist = self.artists[0]
        return self


class PlaylistSnapshot(BaseModel):
    """Portable metadata only. Opening a file does not create a download job."""

    format: Literal["smd-playlist-v1"]
    url: str = Field(max_length=4096)
    playlist_name: str = Field(min_length=1, max_length=1000)
    playlist_owner: str = Field(max_length=1000)
    fetched_at: int | None = Field(default=None, ge=0, le=253402300799)
    partial: bool = False
    expected_tracks: int | None = Field(default=None, ge=0)
    tracks: list[TrackInfo] = Field(min_length=1, max_length=10000)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return validate_spotify_url(value)

    @field_validator("tracks")
    @classmethod
    def validate_tracks(cls, tracks: list[TrackInfo]) -> list[TrackInfo]:
        for track in tracks:
            if track.id.startswith("chosic_") and track.id.replace("_", "").isalnum():
                track.spotify_url = None
            else:
                track.spotify_url = validate_spotify_url(f"spotify:track:{track.id}")
            # Opening an offline document should never contact hosts supplied by a file.
            track.cover_url = ""
        return tracks


class DownloadRequest(BaseModel):
    tracks: list[TrackInfo] = Field(min_length=1)
    services: list[AudioService] = Field(default_factory=lambda: list(AudioService))
    use_parachute: bool = True
    require_audio_match: bool = False
    overwrite: OverwriteMode = OverwriteMode.SKIP
    output_template: str = "{artists} - {title}"
    min_confidence: float = Field(default=62.0, ge=0, le=100)
    bitrate: AudioBitrate = AudioBitrate.KBPS_192
    embed_lyrics: bool = False
    generate_lrc: bool = False
    create_m3u: bool = False

    @field_validator("tracks")
    @classmethod
    def limit_tracks(cls, value: list[TrackInfo]) -> list[TrackInfo]:
        if len(value) > config.MAX_PLAYLIST_TRACKS:
            raise ValueError(
                f"За одно задание можно скачать не более {config.MAX_PLAYLIST_TRACKS} треков."
            )
        return value

    @field_validator("services")
    @classmethod
    def require_services(cls, value: list[AudioService]) -> list[AudioService]:
        unique = list(dict.fromkeys(value))
        if not unique:
            raise ValueError("Выберите хотя бы один источник аудио.")
        return unique

    @field_validator("output_template")
    @classmethod
    def validate_template(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 300:
            raise ValueError("Некорректный шаблон имени файла.")
        return value

    @model_validator(mode="after")
    def enable_lyrics_for_lrc(self) -> DownloadRequest:
        if self.generate_lrc:
            self.embed_lyrics = True
        return self


class RetryAction(StrEnum):
    RETRY = "retry"
    DOWNLOAD_URL = "download_url"


class ParachuteRequest(BaseModel):
    action: RetryAction
    require_audio_match: bool = False
    row_index: int | None = Field(default=None, ge=0)
    track: TrackInfo
    services: list[AudioService] = Field(default_factory=lambda: list(AudioService))
    custom_artist: str = Field(default="", max_length=1000)
    custom_title: str = Field(default="", max_length=1000)
    url: str = Field(default="", max_length=4000)
    overwrite: OverwriteMode = OverwriteMode.FORCE
    job_id: str = Field(default="", max_length=64)
    bitrate: AudioBitrate = AudioBitrate.KBPS_192
    embed_lyrics: bool = False
    generate_lrc: bool = False
    output_template: str = Field(default="{artists} - {title}", min_length=1, max_length=300)

    @model_validator(mode="after")
    def enable_lyrics_for_lrc(self) -> ParachuteRequest:
        if self.generate_lrc:
            self.embed_lyrics = True
        return self


class CandidateInfo(BaseModel):
    source: str
    url: str = ""
    title: str
    artist: str = ""
    album: str = ""
    duration: float = 0
    verified: bool = False
    explicit: bool | None = None
    views: int = 0
    score: float = Field(default=0, ge=0, le=100)
    confidence: str = "low"
    details: dict[str, Any] = Field(default_factory=dict)


class PreviewRequest(BaseModel):
    tracks: list[TrackInfo] = Field(min_length=1, max_length=50)
    min_confidence: float = Field(default=62.0, ge=0, le=100)
    services: list[AudioService] = Field(
        default_factory=lambda: [AudioService.YOUTUBE, AudioService.SOUNDCLOUD]
    )


class DownloadOutcome(BaseModel):
    track_id: str
    status: str
    index: int | None = Field(default=None, ge=0)
    filename: str = ""
    error: str = ""
    is_parachute: bool = False
    skipped: bool = False
    source: str = ""
    candidate: CandidateInfo | None = None
    validation: dict[str, Any] = Field(default_factory=dict)
    target: TrackInfo | None = None
    selection_reason: str = ""
    diagnostics: dict[str, Any] = Field(default_factory=dict)
