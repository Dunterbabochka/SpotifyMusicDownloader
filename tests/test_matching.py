from matching import rank_candidates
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
