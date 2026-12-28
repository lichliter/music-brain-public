"""A merge changes ownership, never the observed provider recording or occurrence."""

import hashlib
import json
import sqlite3

import pytest

from music_brain.db import apply_migrations, init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.ingest.snapshots import spotify_time_vetoes
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import ReviewConflict, merge_tracks
from music_brain.sync.live_plan import index_fresh_tracks
from music_brain.sync.snapshots import resolve_snapshot_ids
from tests.catalog_rows import catalog_index
from tests.test_review_research import attach, listed, put
from tests.test_reviews_power_ux import candidate, review

PRIMARY = {"spotify": "ssssssssssssssssssssss", "apple": "111111111", "ytm": "yyyyyyyyyyy"}
VIDEO = "zzzzzzzzzzz"
DELUXE = "222222222"


def recordings(conn):
    for provider, catalog in PRIMARY.items():
        attach(conn, "keep", provider, catalog)
    attach(conn, "other", "ytm", VIDEO)
    attach(conn, "other", "apple", DELUXE, library_id="i.deluxe")
    conn.execute(
        "UPDATE track_provider_map SET raw_json=? WHERE catalog_id=?",
        (json.dumps({"title": "Kite", "album": "Deluxe"}), DELUXE),
    )


def snapshot(conn, provider, scope, payload):
    return conn.execute(
        "INSERT INTO sync_snapshots(provider,scope,snapshot_json,snapshot_hash) "
        "VALUES(?,?,?,'old')",
        (provider, scope, json.dumps(payload)),
    ).lastrowid


def test_migration_and_bidirectional_identity_guards(tmp_path):
    legacy = True
    db = init_db(tmp_path / "library.db")
    with db.connect() as conn:
        recordings(conn)
        if legacy:
            conn.executescript("""
                DROP VIEW track_provider_bindings;
                DROP TRIGGER primary_insert_owner;
                DROP TRIGGER primary_update_owner;
                DROP TABLE track_provider_aliases;
                DELETE FROM schema_migrations WHERE version=20;
            """)
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('keep','ytm','v2')"
        )
        apply_migrations(conn)
        assert catalog_index(conn)["ytm", "v2"] == "keep"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE track_provider_aliases SET catalog_id=?", (VIDEO,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE track_provider_map SET catalog_id='v2' WHERE catalog_id=?", (VIDEO,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
                "VALUES('other','ytm','v2')"
            )


def test_direct_merge_preserves_membership_and_holds(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
        conn.execute(
            "UPDATE tracks SET isrc='USABC1234567', display_title='Kite' WHERE canonical_id='other'"
        )
        conn.execute("INSERT INTO likes(canonical_id,updated_at) VALUES('keep','2026-01-01')")
        conn.execute(
            "INSERT INTO likes(canonical_id,is_liked,deleted_at) VALUES('other',0,'2026-02-01')"
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('other','ytm','third')"
        )
        rows = [{"canonical_id": "other", "catalog_id": VIDEO}]
        sid = snapshot(conn, "ytm", "live:likes", rows)
        conn.execute("INSERT INTO routine_like_absences VALUES(?,'other'),(?,'keep')", (sid, sid))
        conn.execute("INSERT INTO routine_like_conflicts VALUES('other',?)", (sid,))
        conn.execute(
            "INSERT INTO contradicted_like_receipts VALUES(?,'other',1),(?,'keep',0)", (sid, sid)
        )
        conn.execute("INSERT INTO routine_observed_work VALUES('other','ytm','likes','now')")
        conn.execute(
            "INSERT INTO pending_playlist_writes VALUES('ytm','playlist:p','r',?)",
            (json.dumps(rows),),
        )
    with pytest.raises(ReviewConflict):
        merge_tracks(db, "other", "keep", allow_aliases=False)
    result = client.post("/api/tracks/other/merge", json={"target_canonical_id": "keep"})
    assert result.status_code == 200, result.text
    with db.connect() as conn:
        assert tuple(
            conn.execute("SELECT canonical_id,display_title,isrc FROM tracks").fetchone()
        ) == ("keep", "Kite", "USABC1234567")
        assert dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map")) == PRIMARY
        assert {r[0] for r in conn.execute("SELECT catalog_id FROM track_provider_aliases")} == {
            DELUXE,
            VIDEO,
            "third",
        }
        assert tuple(
            conn.execute("SELECT canonical_id,is_liked,deleted_at FROM likes").fetchone()
        ) == ("keep", 0, "2026-02-01")
        for table in (
            "routine_like_absences",
            "routine_like_conflicts",
            "routine_observed_work",
            "contradicted_like_receipts",
        ):
            assert [r[0] for r in conn.execute(f"SELECT canonical_id FROM {table}")] == ["keep"]
        assert conn.execute("SELECT observed_absent FROM contradicted_like_receipts").fetchone()[0]
        assert (
            "other"
            not in conn.execute("SELECT entries_json FROM pending_playlist_writes").fetchone()[0]
        )
        raw, digest = conn.execute(
            "SELECT snapshot_json,snapshot_hash FROM sync_snapshots"
        ).fetchone()
        assert hashlib.sha256(raw.encode()).hexdigest() == digest
        assert json.loads(raw) == [{"canonical_id": "keep", "catalog_id": VIDEO}]
        assert resolve_snapshot_ids(conn, "apple", [{"library_item_id": "i.deluxe"}]) == ["keep"]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    item = client.get("/api/audit/tracks", params={"q": DELUXE}).json()["tracks"][0]
    apple = next(m for m in item["providers"] if m["provider"] == "apple")
    assert apple["aliases"][0]["album"] == "Deluxe"
    assert DELUXE in apple["aliases"][0]["provider_url"]


def test_direct_merge_lock_and_alias_exclusion(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
    request = {"target_canonical_id": "keep"}
    fd = try_acquire_job_lock(db.db_path.parent)
    try:
        assert client.post("/api/tracks/other/merge", json=request).status_code == 409
    finally:
        release_job_lock(fd)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('other','ytm','third')"
        )
        insert_exclusion(conn, "ytm", "third", "spotify", PRIMARY["spotify"], utcnow())
    assert client.post("/api/tracks/other/merge", json=request).status_code == 409
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 2


def test_review_explicit_alias_consent_and_revision(client):
    research = True
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="987", canonical_id="keep")])
        attach(conn, "source", "ytm", VIDEO)
        attach(conn, "keep", "ytm", PRIMARY["ytm"])
        attach(conn, "keep", "apple", "987")
    body = {"action": "merge", "target_canonical_id": "keep"}
    put(client)
    body.update(expected_source_canonical_id="source", research_catalog_id="987")
    item = listed(client)
    choice = item["research"]["candidate"] if research else item["candidates"][0]
    assert choice["merge_aliases"] == [
        {"provider": "ytm", "catalog_id": VIDEO, "primary_catalog_id": PRIMARY["ytm"]}
    ]
    path = "/api/reviews/source/resolve"
    assert client.post(path, json=dict(body, allow_aliases=True)).status_code == 409
    body.update(expected_choice_revision=item["choice_revision"])
    assert client.post(path, json=body).status_code == 409
    body["allow_aliases"] = True
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET catalog_id='replacement' WHERE catalog_id=?",
            (PRIMARY["ytm"],),
        )
    assert client.post(path, json=body).status_code == 409
    body.update(expected_choice_revision=listed(client)["choice_revision"])
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", VIDEO, "apple", "987", utcnow())
    assert client.post(path, json=body).status_code == 409
    with db.transaction() as conn:
        conn.execute("DELETE FROM manual_exclusions")
    result = client.post(path, json=body)
    assert result.status_code == 200, result.text
    with db.connect() as conn:
        assert catalog_index(conn)["ytm", VIDEO] == "keep"
        assert catalog_index(conn)["spotify", "source"] == "keep"
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1


def test_audit_alias_membership_does_not_replace_primary(client):
    mixed = True
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
    merge_tracks(db, "other", "keep")
    alias = RemoteTrack(provider="ytm", catalog_id=VIDEO, raw_metadata={"source_type": "upload"})
    playlist = RemotePlaylist(
        provider="ytm",
        provider_playlist_id="r",
        name="Mix",
        is_owner=True,
        tracks=[
            alias,
            RemoteTrack(
                provider="ytm",
                catalog_id=PRIMARY["ytm"],
                raw_metadata={"source_type": "upload"} if mixed else {},
            ),
        ],
    )
    dump = ProviderDump(provider="ytm", liked_tracks=[alias], playlists=[playlist])
    dumps = {"ytm": dump}
    dumps["spotify"] = ProviderDump(
        provider="spotify",
        liked_tracks=[RemoteTrack(provider="spotify", catalog_id=PRIMARY["spotify"])],
    )
    for _ in range(2):
        assert apply_dumps(db, dumps).likes["ytm"] == {"keep"}
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1
        assert dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map")) == PRIMARY
        assert [
            r[0]
            for r in conn.execute(
                "SELECT canonical_id FROM playlist_items WHERE deleted_at IS NULL"
            )
        ] == ["keep", "keep"]


def test_merge_coalesces_legacy_duplicate_and_fills_placeholder(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
        attach(conn, "source", "ytm", VIDEO, library_id="saved")
        attach(conn, "keep", "ytm", VIDEO)
        attach(conn, "keep", "spotify", None, status="unavailable", origin="catalog_lookup")
        conn.execute("INSERT INTO likes(canonical_id) VALUES('source')")
        conn.execute("INSERT INTO sync_runs(run_id,mode,status) VALUES('job','audit','running')")
    with pytest.raises(ReviewConflict):
        merge_tracks(db, "source", "keep")
    with db.transaction() as conn:
        conn.execute("UPDATE sync_runs SET status='succeeded'")
    merge_tracks(db, "source", "keep")
    with db.connect() as conn:
        assert dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map")) == {
            "ytm": VIDEO,
            "spotify": "source",
        }
        assert (
            conn.execute(
                "SELECT library_item_id FROM track_provider_map WHERE provider='ytm'"
            ).fetchone()[0]
            == "saved"
        )
        assert tuple(conn.execute("SELECT status,canonical_id FROM review_queue").fetchone()) == (
            "pending",
            "keep",
        )
        assert conn.execute("SELECT canonical_id FROM likes").fetchone()[0] == "keep"
        assert conn.execute("SELECT count(*) FROM track_provider_aliases").fetchone()[0] == 0


def test_rewritten_spotify_checkpoint_keeps_save_veto(client):
    db = client.app.state.db
    stamp = "2026-01-01T10:00:00Z"
    with db.transaction() as conn:
        attach(conn, "other", "spotify", "alternate")
        attach(conn, "keep", "spotify", PRIMARY["spotify"])
        sid = snapshot(
            conn, "spotify", "live:likes", [{"canonical_id": "other", "catalog_id": "alternate"}]
        )
        checkpoint = conn.execute(
            "SELECT id, snapshot_hash, captured_at FROM sync_snapshots WHERE id=?", (sid,)
        ).fetchone()
        snapshot(
            conn,
            "spotify",
            "veto:likes",
            {"checkpoint": list(checkpoint), "saves": {"other": stamp, "unrelated": stamp}},
        )
    merge_tracks(db, "other", "keep")
    with db.connect() as conn:
        assert spotify_time_vetoes(conn) == {"keep": stamp, "unrelated": stamp}


@pytest.mark.parametrize("conflict", [False, True])
def test_library_merge_preserves_pending_apple_lookup(client, conflict):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")
        attach(conn, "keep", "ytm", VIDEO)
        if conflict:
            attach(conn, "keep", "apple", DELUXE)
    if conflict:
        with pytest.raises(ReviewConflict, match="pending review"):
            merge_tracks(db, "source", "keep")
    else:
        merge_tracks(db, "source", "keep")
    owner = "source" if conflict else "keep"
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM review_queue").fetchone()
        assert row["status"] == "pending" and row["canonical_id"] == owner
        if not conflict:
            assert json.loads(row["source_track_json"])["canonical_id"] == owner
        assert tuple(
            conn.execute(
                "SELECT canonical_id, status FROM track_provider_map WHERE catalog_id='123'"
            ).fetchone()
        ) == (owner, "needs_review")


def test_library_stale_alias_and_role_changes_reject_merge(client):
    owner = "keep"
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
        expected = [
            list(r)
            for r in conn.execute(
                "SELECT canonical_id, provider, catalog_id, 'primary' FROM track_provider_map"
            )
        ]
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES(?,'ytm','new')",
            (owner,),
        )
    body = {"target_canonical_id": "keep", "expected_bindings": expected}
    path = "/api/tracks/other/merge"
    assert client.post(path, json=body).status_code == 409
    expected.append([owner, "ytm", "new", "primary"])
    assert client.post(path, json=body).status_code == 409
    expected[-1][-1] = "alias"
    assert client.post(path, json=body).status_code == 200


@pytest.mark.parametrize("kind,owner", [('local', 'keep'), ('upload', 'source')])
def test_direct_and_ranked_alias_merges_reject_non_catalog_tracks(client, kind, owner):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(canonical_id="keep")])
        attach(conn, "source", "ytm", VIDEO)
        attach(conn, "keep", "ytm", PRIMARY["ytm"])
        attach(conn, "keep", "apple", "123")
        conn.execute("UPDATE tracks SET source_type=? WHERE canonical_id=?", (kind, owner))
    with pytest.raises(ReviewConflict, match="Local files" if kind == "local" else "Uploads"):
        merge_tracks(db, "source", "keep")
    item = listed(client)
    assert not item["candidates"][0].get("merge_aliases")
    body = dict(
        action="merge",
        target_canonical_id="keep",
        target_provider="apple",
        target_catalog_id="123",
        allow_aliases=True,
        expected_choice_revision=item["choice_revision"],
    )
    assert client.post("/api/reviews/source/resolve", json=body).status_code == 409


def test_empty_legacy_catalogs_do_not_claim_an_identity(client):
    with client.app.state.db.transaction() as conn:
        for key in ("first", "second"):
            attach(conn, key, "apple", "")
        attach(conn, "keep", "spotify", "saved")
        fresh = {"spotify": {"likes": [RemoteTrack(provider="spotify", catalog_id="saved")]}}
        assert (
            catalog_index(conn) == index_fresh_tracks(conn, fresh) == {("spotify", "saved"): "keep"}
        )
        for empty in ("", "  ", "\t", "\r", "\n", " \r\t\n "):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
                    "VALUES('first','apple',?)",
                    (empty,),
                )


def test_library_merge_completes_only_the_reviewed_recording_pair(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(canonical_id="keep")])
        attach(conn, "keep", "apple", "123")
        attach(conn, "source", "apple", None, status="needs_review", origin="catalog_lookup")
        attach(conn, "source", "ytm", None, status="needs_review", origin="catalog_lookup")
        conn.execute(
            """INSERT INTO review_queue(
                review_id,source_provider,target_provider,canonical_id,source_track_json,
                candidates_json,reason,status,created_at)
                SELECT 'other_lookup',source_provider,'ytm',canonical_id,source_track_json,
                    ?,reason,status,created_at FROM review_queue WHERE review_id='source'""",
            (json.dumps([candidate(provider="ytm", catalog_id=VIDEO)]),),
        )
    merge_tracks(db, "source", "keep")
    with db.connect() as conn:
        assert dict(
            conn.execute("SELECT review_id,status FROM review_queue WHERE canonical_id='keep'")
        ) == {"source": "resolved", "other_lookup": "pending"}
        assert dict(
            conn.execute("SELECT provider,status FROM track_provider_map WHERE canonical_id='keep'")
        ) == {"apple": "active", "spotify": "active", "ytm": "needs_review"}


@pytest.mark.parametrize("alias,local_candidate", [(True, True), (False, None)])
def test_audit_retains_manual_or_alias_review_research_and_protection(
    client, alias, local_candidate
):
    from music_brain.sync.snapshots import pending_review_blocks as _blocked

    db = client.app.state.db
    with db.transaction() as conn:
        choice = candidate()
        if local_candidate is not None:
            choice["canonical_id"] = "peer" if local_candidate else None
        review(conn, "source", [choice])
        attach(conn, "keep", "ytm", VIDEO)
        if alias:
            attach(conn, "keep", "spotify", PRIMARY["spotify"])
        if local_candidate:
            attach(conn, "peer", "apple", "123")
    put(client)
    merge_tracks(db, "source", "keep")
    with db.connect() as conn:
        before = conn.execute(
            "SELECT research_json FROM review_queue WHERE review_id='source'"
        ).fetchone()[0]
    dumps = {
        "spotify": ProviderDump(
            provider="spotify",
            liked_tracks=[
                RemoteTrack(provider="spotify", catalog_id="source", title="Tides", artist="Tivra")
            ],
        )
    }
    for _ in range(2):
        if local_candidate:
            dumps["apple"] = ProviderDump(
                provider="apple",
                liked_tracks=[
                    RemoteTrack(provider="apple", catalog_id="123", title="Tides", artist="Tivra")
                ],
            )
        apply_dumps(db, dumps)
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM review_queue WHERE review_id='source'").fetchone()
            assert (row["canonical_id"], row["status"], row["research_json"]) == (
                "keep",
                "pending",
                before,
            )
            assert json.loads(row["candidates_json"])[0]["catalog_id"] == "123"
            blocked = _blocked(conn)
            assert "keep" in blocked["spotify"] & blocked["apple"]
            if local_candidate:
                assert "peer" in blocked["spotify"] & blocked["apple"]


@pytest.mark.parametrize("excluded", [False, True])
def test_keep_separate_empty_manual_slot_does_not_block_unrelated_merge(client, excluded):
    db = client.app.state.db
    compilation = "tttttttttttttttttttttt"
    with db.transaction() as conn:
        review(
            conn,
            "other",
            [candidate(provider="spotify", catalog_id=compilation)],
            provider="ytm",
            catalog_id=VIDEO,
            origin="catalog_lookup",
        )
        conn.execute("UPDATE review_queue SET target_provider='spotify'")
        attach(
            conn, "other", "spotify", compilation, status="needs_review", origin="catalog_lookup"
        )
        attach(conn, "other", "apple", DELUXE)
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
    assert (
        client.post("/api/reviews/other/resolve", json={"action": "keep_separate"}).status_code
        == 200
    )
    with db.transaction() as conn:
        assert tuple(
            conn.execute(
                "SELECT status,match_tier,catalog_id FROM track_provider_map "
                "WHERE canonical_id='other' AND provider='spotify'"
            ).fetchone()
        ) == ("unavailable", "manual", None)
        if excluded:
            insert_exclusion(conn, "ytm", VIDEO, "spotify", PRIMARY["spotify"], utcnow())
    if excluded:
        with pytest.raises(ReviewConflict, match="Keep separate"):
            merge_tracks(db, "other", "keep")
    else:
        merge_tracks(db, "other", "keep")
    with db.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM manual_exclusions WHERE catalog_id_a=? OR catalog_id_b=?",
            (compilation, compilation),
        ).fetchone()
        if not excluded:
            assert (
                dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map")) == PRIMARY
            )
            assert catalog_index(conn)["ytm", VIDEO] == "keep"


def test_unowned_legacy_candidate_revision_includes_stored_owner(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(canonical_id="keep")])
        attach(conn, "keep", "spotify", "original")
    revision = listed(client)["choice_revision"]
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET catalog_id='changed' WHERE canonical_id='keep'")
    body = {
        "action": "merge",
        "target_canonical_id": "keep",
        "allow_aliases": True,
        "expected_choice_revision": revision,
    }
    assert client.post("/api/reviews/source/resolve", json=body).status_code == 409
    assert listed(client)["choice_revision"] != revision
