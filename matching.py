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
    "edit",
    "instrumental",
    "karaoke",
    "live",
    "mix",
    "bootleg",
    "mash up",
    "extended",
    "slowed down",
    "rework",
    "flip",
    "кавер",
    "ускоренная",
    "замедленная",
    "минус",
    "караоке",
    "ремейк",
    "нарезка",
    "концертная",
    "инструментал",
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

# A high total score alone is not enough: a matching artist and duration can
# otherwise hide an unrelated title. These gates are deliberately independent
# from the user-configurable total-confidence threshold.
MIN_TITLE_MATCH = 70.0
MIN_ARTIST_MATCH = 55.0


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value)).casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = re.sub(r"[\W_]+", " ", value)
    value = re.sub(r"\b(?:rmx|remixed|ремикс)\b", "remix", value)
    value = re.sub(r"\b(?:spedup|speedup|speed up)\b", "sped up", value)
    return re.sub(r"\s+", " ", value).strip()


def contains_match_term(value: str, term: str) -> bool:
    """Match a modifier as a whole word or phrase, never as a substring.

    For example, ``live`` must not be found inside ``Toliver``.
    """
    normalized_value = normalize(value)
    normalized_term = normalize(term)
    if not normalized_value or not normalized_term:
        return False
    return f" {normalized_term} " in f" {normalized_value} "


def _title_core(value: str) -> str:
    """Remove uploader noise and featuring credits, keep real modifiers."""
    value = re.sub(
        r"\s*[\(\[]\s*(?:feat(?:uring)?|ft\.?|with)\b.*?[\)\]]",
        "",
        str(value),
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"\s+(?:feat(?:uring)?|ft\.?)\s+.+$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"\s*(?:[-–—:]\s*)?(?:official\s+(?:music\s+)?(?:video|audio)|"
        r"official\s+visualizer|lyrics?(?:\s+video)?|visualizer)\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    # A film title in a source credit is not the name of the composition.
    return re.sub(
        r"\s*[\[(](?:from|ost|ост|из к/ф|album version)\b[^\])]*[\])]",
        "",
        value,
        flags=re.IGNORECASE,
    ).strip()


def mp3party_candidate(track: TrackInfo, data: dict) -> CandidateInfo:
    """Split the provider's combined credit before stripping featured artists."""
    credit = str(data.get("title") or "").strip()
    parts = re.split(r"\s+[–—-]\s+", credit, maxsplit=1)
    return score_candidate(
        track,
        CandidateInfo(
            source="mp3party",
            url=str(data.get("url") or ""),
            artist=parts[0] if len(parts) == 2 else "",
            title=parts[-1],
            duration=float(data.get("duration") or 0),
        ),
    )


def _ratio(left: str, right: str) -> float:
    left, right = normalize(left), normalize(right)
    if not left or not right:
        return 0.0
    # WRatio can return 85.5 for unrelated songs sharing only "the" or "in".
    common = set(left.split()) & set(right.split())
    if not common.difference({"a", "an", "the", "of", "in", "and", "to", "feat", "ft"}):
        return float(fuzz.ratio(left, right))
    return float(fuzz.WRatio(left, right))


def _artist_score(track: TrackInfo, candidate: CandidateInfo) -> float:
    candidate_text = candidate.artist or candidate.title
    scores = [_ratio(artist, candidate_text) for artist in track.artists]
    if not scores:
        scores = [_ratio(track.artist, candidate_text)]
    primary = scores[0]
    others = sum(scores[1:]) / max(1, len(scores) - 1) if len(scores) > 1 else primary
    return min(100.0, primary * 0.8 + others * 0.2)


def candidate_eligibility_reasons(
    track: TrackInfo,
    candidate: CandidateInfo,
    min_confidence: float,
    *,
    require_confidence: bool = True,
) -> list[str]:
    """Explain why a scored candidate may not be safely downloaded."""
    details = candidate.details
    reasons: list[str] = []
    # Provider implementations normally score candidates first. Keep this
    # predicate compatible with custom providers that return only a score.
    if not details:
        if require_confidence and candidate.score < min_confidence:
            reasons.append("total confidence is below the configured threshold")
        return reasons
    if require_confidence and candidate.score < min_confidence:
        reasons.append("total confidence is below the configured threshold")
    if float(details.get("title") or 0) < MIN_TITLE_MATCH:
        reasons.append(f"title match is below {MIN_TITLE_MATCH:.0f}%")
    if float(details.get("artist") or 0) < MIN_ARTIST_MATCH:
        reasons.append(f"artist match is below {MIN_ARTIST_MATCH:.0f}%")
    forbidden = details.get("forbidden_terms") or []
    if forbidden:
        reasons.append(f"unexpected modifier: {', '.join(map(str, forbidden))}")
    missing = details.get("missing_required_terms") or []
    if missing:
        reasons.append(f"missing title modifier: {', '.join(map(str, missing))}")
    if details.get("explicit", 0) < 0:
        reasons.append("clean/explicit version differs")
    if details.get("soundtrack_conflict"):
        reasons.append("soundtrack credit differs from Spotify album")
    if details.get("part_conflict"):
        reasons.append("numbered part differs from Spotify title")
    return reasons


def is_candidate_eligible(
    track: TrackInfo, candidate: CandidateInfo, min_confidence: float
) -> bool:
    """Return whether a candidate is safe for the normal download path."""
    return not candidate_eligibility_reasons(track, candidate, min_confidence)


def is_candidate_plausible(track: TrackInfo, candidate: CandidateInfo) -> bool:
    """Return whether a candidate is safe enough for the opt-in parachute path."""
    return not candidate_eligibility_reasons(track, candidate, 0, require_confidence=False)


def score_candidate(track: TrackInfo, candidate: CandidateInfo) -> CandidateInfo:
    """Score title, artists, album, duration and suspicious modifiers."""
    title_score = _ratio(_title_core(track.title), _title_core(candidate.title))
    artist_score = _artist_score(track, candidate)
    album_score = _ratio(track.album, candidate.album) if candidate.album else 0.0

    target_duration = track.duration_ms / 1000
    if target_duration > 0 and candidate.duration > 0:
        difference = abs(target_duration - candidate.duration)
        duration_score = math.exp(-0.10 * difference) * 100
    else:
        difference = None
        duration_score = 50.0

    target_modifiers = {
        normalize(word) for word in FORBIDDEN_WORDS if contains_match_term(track.title, word)
    }
    candidate_modifiers = {
        normalize(word) for word in FORBIDDEN_WORDS if contains_match_term(candidate.title, word)
    }
    forbidden = sorted(set(candidate_modifiers) - set(target_modifiers))
    missing_required = sorted(set(target_modifiers) - set(candidate_modifiers))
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
    soundtrack = re.search(r"[\[(]\s*(?:ост|ost)\s+([^\])]+)", candidate.title, re.IGNORECASE)
    if not soundtrack and re.search(r"\b(?:soundtrack|score)\b", track.album, re.I):
        soundtrack = re.search(r"""[\[(]\s*from\s+["“]([^"”]+)["”]""", candidate.title, re.I)
    part = r"\b(?:part|pt|часть)\s+(\d+|i{1,3}|iv|v)\b"
    expected_part = re.findall(part, normalize(track.title))
    actual_part = re.findall(part, normalize(candidate.title))
    soundtrack_conflict = bool(
        track.album
        and soundtrack
        and _ratio(soundtrack.group(1), f"{track.album} {track.title}") < 65
    )
    candidate.confidence = "high" if score >= 82 else "medium" if score >= 68 else "low"
    candidate.details = {
        "title": round(title_score, 1),
        "artist": round(artist_score, 1),
        "duration": round(duration_score, 1),
        "duration_delta_seconds": round(difference, 1) if difference is not None else None,
        "album": round(album_score, 1),
        "penalty": round(penalty, 1),
        "forbidden_terms": forbidden,
        "required_terms": sorted(target_modifiers),
        "missing_required_terms": missing_required,
        "explicit": explicit_adjustment,
        "verified_bonus": 4.0 if candidate.verified else 0.0,
        "soundtrack_conflict": soundtrack_conflict,
        "part_conflict": expected_part != actual_part,
    }
    return candidate


def explain_candidate(
    track: TrackInfo,
    candidate: CandidateInfo,
    min_confidence: float,
) -> str:
    """Return a compact, human-readable explanation of a candidate score."""
    details = candidate.details
    parts = [
        f"оценка {candidate.score:.1f}% (порог {min_confidence:.1f}%)",
        f"название {float(details.get('title') or 0):.1f}%",
        f"исполнитель {float(details.get('artist') or 0):.1f}%",
    ]
    duration_delta = details.get("duration_delta_seconds")
    if duration_delta is None:
        parts.append("длительность кандидата неизвестна")
    else:
        parts.append(f"разница длительности {float(duration_delta):.1f} с")
    if candidate.verified:
        parts.append("верифицированный источник +4")
    explicit_adjustment = float(details.get("explicit") or 0)
    if explicit_adjustment > 0:
        parts.append("explicit совпадает +6")
    elif explicit_adjustment < 0:
        parts.append("explicit не совпадает −24")
    forbidden = details.get("forbidden_terms") or []
    if forbidden:
        parts.append(f"штраф за модификаторы: {', '.join(map(str, forbidden))}")
    missing = details.get("missing_required_terms") or []
    if missing:
        parts.append(f"не хватает версии: {', '.join(map(str, missing))}")
    verdict = (
        "подходит для обычного скачивания"
        if is_candidate_eligible(track, candidate, min_confidence)
        else "не подходит для обычного скачивания"
    )
    return "; ".join([*parts, verdict])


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
