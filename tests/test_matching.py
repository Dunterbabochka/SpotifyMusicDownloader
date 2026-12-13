from matching import (
    explain_candidate,
    is_candidate_eligible,
    is_candidate_plausible,
    rank_candidates,
)
from models import CandidateInfo, TrackInfo


def _track() -> TrackInfo:
    return TrackInfo(
        id="spotify-id",
        title="Blinding Lights",
        artist="The Weeknd",
        artists=["The Weeknd"],
        album="After Hours",
        duration_ms=200_000,
    )


def test_exact_candidate_beats_remix_and_wrong_duration():
    candidates = [
        CandidateInfo(
            source="yt",
            url="https://example.com/remix",
            title="The Weeknd - Blinding Lights (slowed remix)",
            artist="Random",
            duration=240,
        ),
        CandidateInfo(
            source="yt",
            url="https://example.com/exact",
            title="Blinding Lights",
            artist="The Weeknd",
            album="After Hours",
            duration=200,
            verified=True,
        ),
    ]
    ranked = rank_candidates(_track(), candidates)
    assert ranked[0].url.endswith("/exact")
    assert ranked[0].score > ranked[1].score
    assert ranked[0].confidence == "high"


def test_forbidden_word_is_not_penalized_if_part_of_spotify_title():
    track = _track().model_copy(update={"title": "Blinding Lights - Remix"})
    candidate = CandidateInfo(
        source="yt",
        url="https://example.com/remix",
        title="The Weeknd - Blinding Lights Remix",
        artist="The Weeknd",
        duration=200,
    )
    assert rank_candidates(track, [candidate])[0].details["penalty"] == 0


def test_explicit_spotify_track_prefers_explicit_candidate():
    track = _track().model_copy(update={"explicit": True})
    candidates = [
        CandidateInfo(
            source="yt",
            url="https://example.com/clean",
            title="Blinding Lights",
            artist="The Weeknd",
            duration=200,
            explicit=False,
        ),
        CandidateInfo(
            source="yt",
            url="https://example.com/explicit",
            title="Blinding Lights",
            artist="The Weeknd",
            duration=200,
            explicit=True,
        ),
    ]
    ranked = rank_candidates(track, candidates)
    assert ranked[0].url.endswith("/explicit")
    assert ranked[0].score - ranked[1].score >= 20


def test_candidate_details_explain_duration_and_modifier_penalty():
    track = _track()
    candidate = CandidateInfo(
        source="yt",
        title="Song (slowed)",
        artist="Artist",
        duration=190,
    )
    ranked = rank_candidates(track, [candidate])

    details = ranked[0].details
    explanation = explain_candidate(track, ranked[0], 68)
    assert details["duration_delta_seconds"] == 10
    assert details["forbidden_terms"] == ["slowed"]
    assert "штраф за модификаторы" in explanation


def test_artist_and_duration_cannot_mask_unrelated_title():
    track = TrackInfo(
        id="body",
        title="Body",
        artist="Don Toliver",
        artists=["Don Toliver"],
        duration_ms=156_000,
    )
    candidate = rank_candidates(
        track,
        [
            CandidateInfo(
                source="yt",
                title="Don Toliver - No Idea",
                artist="Don Toliver",
                duration=154,
            )
        ],
    )[0]
    assert candidate.score >= 62
    assert not is_candidate_eligible(track, candidate, 62)
    assert not is_candidate_plausible(track, candidate)


def test_title_version_modifier_must_be_preserved():
    track = TrackInfo(
        id="money-rain",
        title="Money Rain (Phonk Remix)",
        artist="VTORNIK",
        artists=["VTORNIK"],
        duration_ms=150_900,
    )
    candidate = rank_candidates(
        track,
        [
            CandidateInfo(
                source="mp3party",
                title="VTORNIK - Money Rain",
                artist="VTORNIK",
                duration=157,
            )
        ],
    )[0]
    assert candidate.details["missing_required_terms"] == ["remix"]
    assert not is_candidate_eligible(track, candidate, 68)
    assert not is_candidate_plausible(track, candidate)


def test_live_modifier_does_not_match_inside_artist_name():
    track = _track().model_copy(
        update={
            "title": "Body",
            "artist": "Don Toliver",
            "artists": ["Don Toliver"],
        }
    )
    candidate = rank_candidates(
        track,
        [
            CandidateInfo(
                source="yt",
                title="Don Toliver - Body",
                artist="Don Toliver",
                duration=200,
            )
        ],
    )[0]
    assert candidate.details["forbidden_terms"] == []
