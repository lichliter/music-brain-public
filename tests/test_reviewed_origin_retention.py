"""Offline refreshes of public copies separated by an Apple origin correction."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching import reviews
from music_brain.matching.guards import ReviewRejected
from music_brain.matching.matcher import apply_dumps
from music_brain.playlist_sync.identity import Identity
from music_brain.sync.catalog_disappearance import HOLD_MEMORY_SCOPE
from music_brain.sync.live_plan import index_fresh_tracks
from tests.origin_rows import IDS, _bind, _redirect

VETO = "apple_origin_split_veto"


def _song(provider, letter, title, **metadata):
    return RemoteTrack(
        provider=provider, catalog_id=letter * len(IDS[provider]),
        artist="Singer", title=title, album="Album", duration_ms=180000,
        raw_metadata=dict(media="audio", is_playable=True, **metadata),
    )


def _check_veto(conn, provider):
    identity = Identity(conn)
    assert identity.owners[provider, IDS[provider]] == "saved"
    assert identity.fallback["sibling", provider] == "saved"
    raw, = conn.execute(
        "SELECT raw_json FROM track_provider_map WHERE provider=? AND canonical_id='saved'",
        (provider,),
    ).fetchone()
    assert not reviews._manual_catalog_copy(conn, json.loads(raw), (provider, IDS[provider]), None)


@pytest.mark.parametrize(
    "provider,refresh,tier",
    [("spotify", "audit", "strict_meta"), ("ytm", "incremental", "strict_meta")],
)
def test_playable_repeat_keeps_only_the_stored_split_veto(tmp_path, provider, refresh, tier):
    db = init_db(tmp_path / "synthetic.db")
    held = _song(provider, IDS[provider][0], "Song")
    healthy = _song(provider, "h", "Different", catalog_hold=VETO)
    regional = _song(provider, "r", "Elsewhere")
    songs = [held, healthy, regional]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('saved')")
        _bind(conn, provider, catalog_hold=VETO, media="audio", is_playable=True,
              copy_conflict=True, verified=True)
        conn.execute("UPDATE track_provider_map SET match_tier=?", (tier,))
        _redirect(conn, provider)
        _write_snapshot(conn, provider, HOLD_MEMORY_SCOPE, {
            "entries": {regional.catalog_id: {"blocking": True}},
        }, utcnow())
        _check_veto(conn, provider)

    if refresh == "audit":
        apply_dumps(db, {provider: ProviderDump(provider=provider, liked_tracks=songs)})
    else:
        with db.transaction() as conn:
            index_fresh_tracks(conn, {provider: {"likes": songs}})

    with db.connect() as conn:
        _check_veto(conn, provider)
        identity = Identity(conn)
        rows = {row["catalog_id"]: row for row in conn.execute(
            "SELECT * FROM track_provider_map WHERE provider=?", (provider,)
        )}
        copy = rows[held.catalog_id]
        assert copy["canonical_id"] == "saved" and copy["match_tier"] == tier
        raw = json.loads(copy["raw_json"])
        assert raw["catalog_hold"] == VETO and not raw.get("copy_conflict")
        if refresh == "audit":
            assert "verified" not in raw
        other = rows[healthy.catalog_id]
        assert "catalog_hold" not in json.loads(other["raw_json"])
        cid = other["canonical_id"]
        assert identity.target(provider, [cid]) == (healthy.catalog_id, cid)
        assert identity.target(provider, [rows[regional.catalog_id]["canonical_id"]]) is None


def test_omission_and_different_catalog_cannot_reassign_a_held_primary(tmp_path):
    db = init_db(tmp_path / "synthetic.db")
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('saved')")
        _bind(conn, "spotify", catalog_hold=VETO)
    other = _song("spotify", "d", "Song")
    for songs in ([other], [other, _song("spotify", "s", "Song")]):
        apply_dumps(db, {"spotify": ProviderDump(provider="spotify", liked_tracks=songs)})
        with db.connect() as conn:
            identity = Identity(conn)
            assert identity.owners["spotify", IDS["spotify"]] == "saved"
            raw, = conn.execute(
                "SELECT raw_json FROM track_provider_map WHERE canonical_id='saved'"
            ).fetchone()
            assert json.loads(raw)["catalog_hold"] == VETO
            owner = conn.execute(
                "SELECT canonical_id FROM track_provider_map WHERE catalog_id=?",
                (other.catalog_id,),
            ).fetchone()[0]
            assert identity.target("spotify", [owner]) == (other.catalog_id, owner)


def test_undo_cannot_reopen_an_operator_origin_correction(tmp_path):
    db = init_db(tmp_path / "synthetic.db")
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id,source_type) VALUES('saved','upload')")
        _bind(conn, "apple", apple_cloud_status="Matched", source_type="upload")
        conn.execute("""
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason,status,resolution_json,resolved_at)
            VALUES('review','saved','apple','apple','{}','[]','binding_conflict','resolved',
                   '{"action":"apple_origin_correction"}','prior')
        """)
        row = reviews._lock_review(conn, "review")
    with pytest.raises(ReviewRejected, match="Apple origin correction"):
        reviews.undo_review(db, "review", expected_choice_revision=reviews._undo_revision(row))
    with db.connect() as conn:
        assert dict(reviews._lock_review(conn, "review")) == dict(row)
