"""Audit replays must preserve actionable recording choices across live checkpoints."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import list_review_page, put_review_research, resolve_review
from music_brain.models import ResearchCandidateIn, ReviewResearchIn


@pytest.fixture
def db(tmp_path):
    return init_db(tmp_path / "audit.db")


def _dumps(*, apples=("101",), videos=("video1",)):
    def song(provider, catalog, album):
        return RemoteTrack(
            provider=provider,
            catalog_id=catalog,
            artist="Artist",
            title="Title",
            album=album,
            duration_ms=180_111 if provider == "apple" else 182_000,
        )

    return {
        "apple": ProviderDump(
            provider="apple", liked_tracks=[song("apple", a, "Release " + a) for a in apples]
        ),
        "ytm": ProviderDump(
            provider="ytm", liked_tracks=[song("ytm", v, "Collection") for v in videos]
        ),
    }


def _pending(db):
    with db.connect() as conn:
        return list(conn.execute("SELECT * FROM review_queue WHERE status='pending'"))


def _pin(db, *, apple=True):
    with db.transaction() as conn:
        _write_snapshot(conn, "ytm", "live:likes", [], utcnow())
        if not apple:
            conn.execute(
                "DELETE FROM likes WHERE canonical_id IN "
                "(SELECT canonical_id FROM track_provider_map WHERE provider='apple')"
            )


def _research(db, row):
    put_review_research(
        db,
        row["review_id"],
        ReviewResearchIn(
            note="Compare the alternate release.",
            candidate=ResearchCandidateIn(
                provider="apple",
                catalog_id="987",
                artist="Artist",
                title="Title",
                album="Collection",
                duration_ms=182_000,
            ),
        ),
    )


def test_incomplete_favorites_keep_last_active_choice_and_source_research(db):
    dumps = _dumps()
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _research(db, before)
    _pin(db, apple=False)
    dumps["apple"] = ProviderDump(provider="apple", favorites_complete=False)
    dumps["ytm"].liked_tracks[0].duration_ms = 182_123
    apply_dumps(db, dumps)
    (after,) = _pending(db)
    assert after["review_id"] == before["review_id"]
    assert after["candidates_json"] == before["candidates_json"]
    assert json.loads(after["source_track_json"])["duration_ms"] == 182_123
    assert json.loads(after["research_json"])["candidate"]["catalog_id"] == "987"
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT latest_read_complete FROM sync_snapshots "
                "WHERE provider='apple' AND scope='likes'"
            ).fetchone()[0]
            == 0
        )


def test_research_still_binds_after_someone_else_claims_the_last_ranked_candidate(db):
    dumps = _dumps(videos=("video1", "video2"))
    # Same release, but enough clock drift to require a manual decision.
    dumps["apple"].liked_tracks[0].album = "Collection"
    dumps["apple"].liked_tracks[0].duration_ms = 177_500
    apply_dumps(db, dumps)
    rows = {json.loads(r["source_track_json"])["catalog_id"]: r for r in _pending(db)}
    first, winner = rows["video1"], rows["video2"]
    _research(db, first)
    target = json.loads(winner["candidates_json"])[0]["canonical_id"]
    resolve_review(db, winner["review_id"], "merge", target)
    (remaining,) = _pending(db)
    assert json.loads(remaining["candidates_json"])[0]["canonical_id"] == target
    apply_dumps(db, dumps)
    (review,) = list_review_page(db)["reviews"]
    assert review["review_id"] == first["review_id"]
    assert review["candidates"][0]["merge_aliases"] == [
        {"provider": "ytm", "catalog_id": "video1", "primary_catalog_id": "video2"}
    ]
    assert review["research"]["resolution"]["research_catalog_id"] == "987"
    resolve_review(db, first["review_id"], **review["research"]["resolution"])
    with db.connect() as conn:
        assert dict(
            conn.execute(
                "SELECT catalog_id, canonical_id FROM track_provider_map WHERE provider='apple'"
            )
        ) == {"101": target, "987": first["canonical_id"]}


@pytest.mark.parametrize("block", ["target_exclusion", "overlap"])
def test_absent_manual_maps_on_either_side_can_block_the_choice(db, block):
    dumps = _dumps()
    apply_dumps(db, dumps)
    (row,) = _pending(db)
    source = row["canonical_id"]
    target = json.loads(row["candidates_json"])[0]["canonical_id"]
    _pin(db)
    with db.transaction() as conn:
        for cid, name in ((source, "source"), (target, "target")):
            if block == "overlap" or block == name + "_exclusion":
                conn.execute(
                    "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,match_tier) "
                    "VALUES (?, 'spotify', ?, 'manual')",
                    (cid, name),
                )
        if block == "target_exclusion":
            insert_exclusion(conn, "spotify", "target", "ytm", "video1", utcnow())
    apply_dumps(db, dumps)
    if block == "overlap":
        [review] = list_review_page(db)["reviews"]
        assert review["candidates"][0]["merge_aliases"] == [
            {"provider": "spotify", "catalog_id": "source", "primary_catalog_id": "target"}
        ]
    else:
        assert not _pending(db)


def test_reverse_reviews_do_not_duplicate_a_pinned_multi_candidate_review(db):
    dumps = _dumps(apples=("101", "102"))
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _pin(db, apple=False)
    for _ in range(2):
        apply_dumps(db, dumps)
        (after,) = _pending(db)
        assert after["review_id"] == before["review_id"]
        assert after["reason"] == "multiple_candidates"
        assert [c["catalog_id"] for c in json.loads(after["candidates_json"])] == ["101", "102"]


def test_reverse_review_keeps_its_unrelated_candidate(db):
    dumps = _dumps(videos=("video1", "video2"))
    dumps["ytm"].liked_tracks[1].title = "Unrelated"
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _pin(db, apple=False)
    dumps["ytm"].liked_tracks[1].title = "Title"
    apply_dumps(db, dumps)
    by_source = {json.loads(r["source_track_json"])["catalog_id"]: r for r in _pending(db)}
    assert by_source["video1"]["review_id"] == before["review_id"]
    assert [c["catalog_id"] for c in json.loads(by_source["101"]["candidates_json"])] == ["video2"]


def test_complete_empty_favorites_remove_unpinned_candidate(db):
    dumps = _dumps()
    apply_dumps(db, dumps)
    _pin(db, apple=False)
    dumps["apple"] = ProviderDump(provider="apple")
    apply_dumps(db, dumps)
    assert not _pending(db)


def test_new_rating_conflict_refreshes_reason_without_reversing_research(db):
    dumps = _dumps()
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    assert before["reason"] == "album_mismatch"
    _research(db, before)
    dumps["apple"].liked_tracks[0].content_rating = "clean"
    dumps["ytm"].liked_tracks[0].explicit = True
    apply_dumps(db, dumps)
    (after,) = _pending(db)
    assert after["reason"] == "explicitness"
    assert after["review_id"] == before["review_id"]
    assert after["canonical_id"] == before["canonical_id"]
    assert json.loads(after["source_track_json"])["explicit"] is True
    assert json.loads(after["candidates_json"])[0]["content_rating"] == "clean"
    assert json.loads(after["research_json"])["candidate"]["catalog_id"] == "987"


def test_absent_manual_rating_can_veto_without_creating_a_like(db):
    dumps = _dumps()
    apply_dumps(db, dumps)
    (row,) = _pending(db)
    _pin(db)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,match_tier,raw_json) "
            "VALUES (?, 'spotify', 'other', 'manual', ?)",
            (row["canonical_id"], json.dumps({"explicit": True})),
        )
    dumps["apple"].liked_tracks[0].content_rating = "clean"
    result = apply_dumps(db, dumps)
    assert not result.likes["spotify"]
    (after,) = _pending(db)
    assert after["review_id"] == row["review_id"]
    assert after["reason"] == "explicitness"


@pytest.mark.parametrize("apples,action", [(("101",), "keep_separate"), (("101", "102"), "merge")])
def test_reversed_comparison_respects_decisions(db, action, apples):
    dumps = _dumps(apples=apples)
    if action == "merge":
        for track in dumps["apple"].liked_tracks:
            track.album = "Collection"
            track.duration_ms = 177_500
    apply_dumps(db, dumps)
    (row,) = _pending(db)
    _pin(db, apple=False)
    target = json.loads(row["candidates_json"])[0]["canonical_id"]
    resolve_review(db, row["review_id"], action, target if action == "merge" else None)
    apply_dumps(db, dumps)
    assert not _pending(db)


@pytest.mark.parametrize("pin,remaining", [("apple", 1), ("ytm", 0)])
def test_incomplete_read_cannot_shrink_a_researched_choice(db, pin, remaining):
    dumps = _dumps(apples=("101", "102"))
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _research(db, before)
    _pin(db, apple=pin != "ytm")
    if pin == "apple":
        with db.transaction() as conn:
            conn.execute("DELETE FROM likes WHERE canonical_id=?", (before["canonical_id"],))

    partial = _dumps(apples=("101", "102")[:remaining])
    partial["apple"].favorites_complete = False
    for read in (partial, dumps):
        apply_dumps(db, read)
        (review,) = _pending(db)
        assert review["review_id"] == before["review_id"]
        assert json.loads(review["research_json"])["candidate"]["catalog_id"] == "987"
        assert {c["catalog_id"] for c in json.loads(review["candidates_json"])} == {"101", "102"}
        assert review["reason"] == "multiple_candidates"


def test_reverse_suggestions_through_a_new_spotify_representative_do_not_duplicate_merges(db):
    dumps = _dumps(apples=("101", "102"))
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _research(db, before)
    _pin(db, apple=False)
    song = (
        dumps["ytm"].liked_tracks[0].model_copy(update={"provider": "spotify", "catalog_id": "sp"})
    )
    dumps["spotify"] = ProviderDump(provider="spotify", liked_tracks=[song])
    for _ in range(2):
        apply_dumps(db, dumps)
        (review,) = _pending(db)
        assert review["review_id"] == before["review_id"]
        assert json.loads(review["research_json"])["candidate"]["catalog_id"] == "987"
        assert {c["catalog_id"] for c in json.loads(review["candidates_json"])} == {"101", "102"}
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT canonical_id FROM track_provider_map WHERE provider='spotify'"
                ).fetchone()[0]
                == review["canonical_id"]
            )


def test_resolved_rating_disagreement_restores_the_current_reason(db):
    dumps = _dumps()
    apply_dumps(db, dumps)
    (before,) = _pending(db)
    _research(db, before)
    _pin(db)
    dumps["apple"].liked_tracks[0].content_rating = "clean"
    for explicit, reason in [
        (True, "explicitness"),
        (False, "album_mismatch"),
        (False, "album_mismatch"),
    ]:
        dumps["ytm"].liked_tracks[0].explicit = explicit
        apply_dumps(db, dumps)
        (row,) = _pending(db)
        assert row["review_id"] == before["review_id"]
        assert json.loads(row["research_json"])["candidate"]["catalog_id"] == "987"
        assert row["reason"] == reason
