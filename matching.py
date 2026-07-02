"""Candidate ranking inspired by spotDL's multi-signal matcher."""

from __future__ import annotations

import math
import re
import unicodedata

from rapidfuzz import fuzz

from models import CandidateInfo, TrackInfo

FORBIDDEN_WORDS = {
    "8d",
    "acapella",
    "acoustic",
    "bass boosted",
    "cover",
    "clean",
    "censored",
    "instrumental",
    "karaoke",
    "live",
    "mashup",
    "nightcore",
    "remake",
    "remaster",
    "remastered",
    "remix",
    "reverb",
    "radio edit",
    "slowed",
    "sped up",
    "speed up",
    "tutorial",
    "type beat",
}


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value)).casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = re.sub(r"[^a-zа-яё0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _ratio(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    return float(fuzz.WRatio(normalize(left), normalize(right)))


def _artist_score(track: TrackInfo, candidate: CandidateInfo) -> float:
    candidate_text = candidate.artist or candidate.title
    scores = [_ratio(artist, candidate_text) for artist in track.artists]
    if not scores:
        scores = [_ratio(track.artist, candidate_text)]
    primary = scores[0]
    others = sum(scores[1:]) / max(1, len(scores) - 1) if len(scores) > 1 else primary
    return min(100.0, primary * 0.8 + others * 0.2)


def score_candidate(track: TrackInfo, candidate: CandidateInfo) -> CandidateInfo:
    """Score title, artists, album, duration and suspicious modifiers."""
    title_score = max(
        _ratio(track.title, candidate.title),
        _ratio(f"{track.artist} {track.title}", candidate.title),
    )
    artist_score = _artist_score(track, candidate)
    album_score = _ratio(track.album, candidate.album) if candidate.album else 0.0

    target_duration = track.duration_ms / 1000
    if target_duration > 0 and candidate.duration > 0:
        difference = abs(target_duration - candidate.duration)
        duration_score = math.exp(-0.10 * difference) * 100
    else:
        duration_score = 50.0

    normalized_track_title = normalize(track.title)
    normalized_candidate = normalize(candidate.title)
    forbidden = [
        word
        for word in FORBIDDEN_WORDS
        if normalize(word) in normalized_candidate and normalize(word) not in normalized_track_title
    ]
    penalty = min(40.0, len(forbidden) * 14.0)

    weighted = title_score * 0.46 + artist_score * 0.32 + duration_score * 0.18 + album_score * 0.04
    if candidate.verified:
        weighted += 4.0

    explicit_adjustment = 0.0
    if track.explicit is not None and candidate.explicit is not None:
        if track.explicit == candidate.explicit:
            explicit_adjustment = 6.0
        else:
            # Clean and explicit releases often have identical title/duration,
            # so this signal must be strong enough to break that tie.
            explicit_adjustment = -24.0

    score = max(
        0.0,
        min(100.0, weighted - penalty + explicit_adjustment),
    )

    candidate.score = round(score, 1)
    candidate.confidence = "high" if score >= 82 else "medium" if score >= 68 else "low"
    candidate.details = {
        "title": round(title_score, 1),
        "artist": round(artist_score, 1),
        "duration": round(duration_score, 1),
        "album": round(album_score, 1),
        "penalty": round(penalty, 1),
        "explicit": explicit_adjustment,
    }
    return candidate


def rank_candidates(track: TrackInfo, candidates: list[CandidateInfo]) -> list[CandidateInfo]:
    scored = [score_candidate(track, candidate) for candidate in candidates]
    return sorted(
        scored,
        key=lambda candidate: (
            candidate.score,
            candidate.verified,
            min(candidate.views, 10_000_000),
        ),
        reverse=True,
    )
