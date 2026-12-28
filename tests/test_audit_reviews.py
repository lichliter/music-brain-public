"""Audit decisions are local, transactional, and pinned to the displayed recordings."""

import json

import pytest

from music_brain.db import utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import (
    ReviewConflict,
    ReviewRejected,
    merge_tracks,
)
from music_brain.playlist_sync.identity import Identity
from tests.audit_rows import enqueue_audit_review
from tests.test_review_research import attach, listed, put
from tests.test_reviews_power_ux import candidate, review
from tests.test_track_aliases import DELUXE, PRIMARY, VIDEO, recordings, snapshot


def enqueue_pair(db, reason="duplicate_recording", source="other", target="keep"):
    return enqueue_audit_review(
        db,
        reason=reason,
        note="Listen for the changed ending.",
        confidence_tier="medium",
        source_canonical_id=source,
        target_canonical_id=target,
        sources=["https://example.org/album"],
    )


def conflict(db):
    return enqueue_audit_review(
        db, reason="binding_conflict", canonical_id="keep", note="Check the lyrics."
    )


def resolve(client, rid, action, **kwargs):
    return client.post(f"/api/reviews/{rid}/resolve", json={"action": action, **kwargs})


def receipt(db, rid):
    with db.connect() as conn:
        return json.loads(
            conn.execute(
                "SELECT resolution_json FROM review_queue WHERE review_id=?", (rid,)
            ).fetchone()[0]
        )


def test_single_service_duplicate_audit_survives_refresh(client):
    provider = "ytm"
    db = client.app.state.db
    alternate = VIDEO if provider == "ytm" else DELUXE
    with db.transaction() as conn:
        attach(conn, "keep", provider, PRIMARY[provider])
        attach(conn, "other", provider, alternate)
        rid = enqueue_pair(conn)
    assert rid
    dump = ProviderDump(
        provider=provider,
        liked_tracks=[
            RemoteTrack(provider=provider, catalog_id=c, artist="Artist", title="Song")
            for c in (PRIMARY[provider], alternate)
        ],
    )
    apply_dumps(db, {provider: dump})
    item = listed(client)
    assert item["review_id"] == rid and item["confidence_tier"] == "medium"
    assert item["source_provider"] == item["target_provider"] == provider
    assert item["research"]["candidate"] is None
    assert item["research"]["sources"] == ["https://example.org/album"]
    assert len(item["candidates"]) == 1
    resp = resolve(
        client,
        rid,
        "merge",
        target_canonical_id="keep",
        target_provider=provider,
        target_catalog_id=PRIMARY[provider],
        allow_aliases=True,
        expected_choice_revision=item["choice_revision"],
    )
    assert resp.status_code == 200, resp.text


def test_research_shows_existing_binding(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "other", [candidate()])
        attach(conn, "keep", "apple", "123")
        attach(conn, "third", "apple", "987")
    put(client, path="/api/reviews/other")
    assert listed(client)["research"]["candidate"]["bindings"][0]["catalog_id"] == "987"


def test_primary_selection_and_precise_exclusion_override(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('other','ytm','extra')"
        )
        conn.execute("INSERT INTO likes(canonical_id) VALUES('keep')")
        for a, b in [("extra", PRIMARY["apple"]), (VIDEO, PRIMARY["apple"]), (VIDEO, "unused")]:
            insert_exclusion(conn, "ytm", a, "apple", b, utcnow())
        conn.execute(
            "INSERT INTO manual_exclusion_reviews SELECT id,'past','then' FROM manual_exclusions"
        )
    rid = enqueue_pair(db, "exclusion_recheck")
    item = listed(client)
    assert not item["source_in_likes"] and item["candidates"][0]["in_likes"]
    bindings = item["source_track"]["bindings"]
    assert len(bindings) == 3 and bindings[2]["is_alias"]
    assert bindings[0]["album"] == "Deluxe" and DELUXE in bindings[0]["provider_url"]
    choice = item["candidates"][0]
    assert choice["exclusion_blocked"] and len(choice["blocking_exclusions"]) == 2
    assert {a["provider"] for a in choice["merge_aliases"]} == {"apple", "ytm"}
    options = dict(
        target_canonical_id="keep",
        target_provider=choice["provider"],
        target_catalog_id=choice["catalog_id"],
        allow_aliases=True,
        primary_overrides={"apple": DELUXE, "ytm": PRIMARY["ytm"]},
    )
    assert resolve(client, rid, "merge", **options, override_exclusions=True).status_code == 409
    options["expected_choice_revision"] = item["choice_revision"]
    assert resolve(client, rid, "merge", **options).status_code == 409
    assert resolve(client, rid, "merge", **options, override_exclusions=1).status_code == 422
    options["override_exclusions"] = True
    assert (
        client.post(
            "/api/reviews/batch-resolve",
            json={"items": [dict(options, action="merge", review_id=rid)]},
        ).status_code
        == 422
    )
    for overrides in ({"ytm": "extra"}, {"spotify": PRIMARY["spotify"]}, {"apple": "bad"}):
        result = resolve(client, rid, "merge", **dict(options, primary_overrides=overrides))
        assert result.status_code == 400, result.text
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM manual_exclusion_reviews").fetchone()[0] == 3
        insert_exclusion(conn, "apple", DELUXE, "ytm", PRIMARY["ytm"], utcnow())
    assert resolve(client, rid, "merge", **options).status_code == 409
    options["expected_choice_revision"] = listed(client)["choice_revision"]
    result = resolve(client, rid, "merge", **options)
    assert result.status_code == 200, result.text
    decision = receipt(db, rid)
    assert decision["primary_overrides"] == options["primary_overrides"]
    assert len(decision["overridden_exclusions"]) == 3
    with db.connect() as conn:
        assert dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map")) == {
            **PRIMARY,
            "apple": DELUXE,
        }
        assert tuple(
            conn.execute(
                "SELECT status, match_tier, match_confidence FROM "
                "track_provider_map WHERE provider='apple'"
            ).fetchone()
        ) == (
            "active",
            "manual",
            1.0,
        )
        assert {r[0] for r in conn.execute("SELECT catalog_id FROM track_provider_aliases")} == {
            PRIMARY["apple"],
            VIDEO,
            "extra",
        }
        assert (
            conn.execute("SELECT catalog_id_a FROM manual_exclusions").fetchall()[0][0] == "unused"
        )
        assert conn.execute("SELECT count(*) FROM manual_exclusion_reviews").fetchone()[0] == 1


def test_noncolliding_override_and_keep_separate(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="987", canonical_id="keep")])
        attach(conn, "keep", "apple", "987")
        insert_exclusion(conn, "spotify", "source", "apple", "987", utcnow())
    put(client)
    item = listed(client)
    assert item["candidates"][0]["exclusion_blocked"]
    assert item["research"]["candidate"]["exclusion_blocked"]
    revision = item["choice_revision"]
    assert resolve(client, "source", "keep_separate", expected_choice_revision=revision).is_success
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 1
    # Enqueue a new decision over the preserved exclusion.
    rid = enqueue_pair(db, "exclusion_recheck", source="source")
    options = dict(target_canonical_id="keep", override_exclusions=True)
    put(client, path="/api/reviews/" + rid)
    options.update(research_catalog_id="987", expected_source_canonical_id="source")
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='upload' WHERE canonical_id='keep'")
    blocked = listed(client)
    assert not blocked["candidates"][0].get("exclusion_blocked")
    options["expected_choice_revision"] = blocked["choice_revision"]
    assert resolve(client, rid, "merge", **options).status_code == 409
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='catalog'")
    options["expected_choice_revision"] = listed(client)["choice_revision"]
    response = resolve(client, rid, "merge", **options)
    assert response.is_success, response.text
    assert len(receipt(db, rid)["overridden_exclusions"]) == 1


def test_direct_merge_primary_validation(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
    with pytest.raises(ReviewRejected):
        merge_tracks(db, "other", "keep", allow_aliases=False, primary_overrides={"ytm": VIDEO})
    path = "/api/tracks/other/merge"
    with db.transaction() as conn:
        insert_exclusion(conn, "apple", DELUXE, "ytm", PRIMARY["ytm"], utcnow())
    for options in ({"primary_overrides": {"ytm": VIDEO}}, {"override_exclusions": True}):
        with pytest.raises(ReviewConflict):
            merge_tracks(db, "other", "keep", **options)
        result = client.post(path, json=dict(options, target_canonical_id="keep"))
        assert result.status_code == 422, result.text
        stale = dict(
            options, target_canonical_id="keep", expected_bindings=displayed_bindings(db)[1:]
        )
        assert client.post(path, json=stale).status_code == 409
    result = client.post(
        path,
        json={
            "target_canonical_id": "keep",
            "primary_overrides": {"ytm": VIDEO},
            "override_exclusions": True,
            "expected_bindings": displayed_bindings(db),
        },
    )
    assert result.is_success, result.text
    with db.connect() as conn:
        assert (
            dict(conn.execute("SELECT provider,catalog_id FROM track_provider_map"))["ytm"] == VIDEO
        )


def test_conflict_confirmation_undo_and_split_guards(client):
    db = client.app.state.db
    with db.transaction() as conn:
        attach(conn, "keep", "apple", "987")
    rid = conflict(db)
    assert rid
    item = listed(client)
    assert item["candidates"] == [] and item["research"]["note"] == "Check the lyrics."
    assert resolve(client, rid, "keep_separate").status_code == 400
    assert resolve(client, rid, "confirm_bindings").status_code == 409
    assert resolve(
        client, rid, "confirm_bindings", expected_choice_revision=item["choice_revision"]
    ).is_success
    assert receipt(db, rid) == {"action": "confirm_bindings"}
    assert client.post(f"/api/reviews/{rid}/undo").is_success
    opts = dict(split_provider="apple", expected_choice_revision=item["choice_revision"])
    assert resolve(client, rid, "split_provider", **opts).status_code == 400
    with db.transaction() as conn:
        attach(conn, "keep", "spotify", "song")
    assert resolve(client, rid, "split_provider", **opts).status_code == 409
    opts["expected_choice_revision"] = listed(client)["choice_revision"]
    assert resolve(client, rid, "split_provider", split_provider="apple").status_code == 409
    assert (
        resolve(client, rid, "split_provider", **dict(opts, split_provider="ytm")).status_code
        == 400
    )
    assert (
        client.post(
            "/api/reviews/batch-resolve",
            json={"items": [dict(opts, review_id=rid, action="split_provider")]},
        ).status_code
        == 422
    )
    fd = try_acquire_job_lock(db.db_path.parent)
    try:
        assert resolve(client, rid, "split_provider", **opts).status_code == 409
    finally:
        release_job_lock(fd)


def test_split_blockers(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
        conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','Pop')")
        conn.execute(
            "INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES('p','keep',1)"
        )
        conn.execute(
            "INSERT INTO pending_playlist_writes VALUES('apple','playlist:p','r','[]')"
        )
    rid = conflict(db)
    response = resolve(
        client,
        rid,
        "split_provider",
        split_provider="apple",
        expected_choice_revision=listed(client)["choice_revision"],
    )
    assert response.status_code == 409, response.text
    assert listed(client)["review_id"] == rid


@pytest.mark.parametrize("split", ["spotify", "apple", "ytm"])
def test_split_detaches_only_provider_occurrences_and_like_receipts(client, split):
    db = client.app.state.db
    fresh = {}
    with db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
        conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','Mix')")
        for provider, catalog in PRIMARY.items():
            handle = {"apple": "i.song", "ytm": "set", "spotify": None}[provider]
            attach(conn, "keep", provider, catalog, library_id=handle)
            conn.execute(
                "INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id)"
                " VALUES('p',?,?)",
                (provider, provider),
            )
            song = dict(canonical_id="keep", catalog_id=catalog, library_item_id=handle)
            if provider == split:
                track = candidate(
                    catalog_id=catalog,
                    provider=provider,
                    album="Clean",
                    isrc="USABC1234567",
                    content_rating="clean",
                    explicit=False,
                    audio_traits=["lossless"],
                )
                conn.execute(
                    "UPDATE track_provider_map SET raw_json=? WHERE provider=?",
                    (json.dumps(track), provider),
                )
                conn.execute(
                    "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id)"
                    " VALUES('keep',?,'alternate')",
                    (provider,),
                )
            for prefix in ("", "live:"):
                snapshot(conn, provider, prefix + "likes", [song])
                snapshot(
                    conn,
                    provider,
                    prefix + "playlist:p",
                    {
                        "items": [dict(song, item_id=1), dict(song, item_id=2)],
                    },
                )
            remote = RemoteTrack(provider=provider, catalog_id=catalog, library_item_id=handle)
            fresh[provider] = {"likes": [remote], "playlist:p": [remote, remote]}
        conn.execute("INSERT INTO likes(canonical_id) VALUES('keep')")
        for i in (1, 2):
            conn.execute(
                "INSERT INTO playlist_items(id,playlist_id,canonical_id,position) "
                "VALUES(?,'p','keep',?)",
                (i, i - 1),
            )
            for provider in PRIMARY:
                conn.execute(
                    "INSERT INTO playlist_item_provider_map"
                    "(playlist_item_id,provider,provider_item_id) VALUES(?,?,?)",
                    (i, provider, f"{provider}:copy{i}"),
                )
    rid = conflict(db)
    item = listed(client)
    assert len(item["source_track"]["bindings"]) == 4
    binding = next(b for b in item["source_track"]["bindings"] if b["catalog_id"] == PRIMARY[split])
    assert binding["content_rating"] == "clean" and binding["audio_traits"] == ["lossless"]
    result = resolve(
        client,
        rid,
        "split_provider",
        split_provider=split,
        expected_choice_revision=item["choice_revision"],
    )
    assert result.is_success, result.text
    new = result.json()["new_canonical_id"]
    assert receipt(db, rid)["new_canonical_id"] == new
    assert client.post(f"/api/reviews/{rid}/undo").status_code == 400
    with db.connect() as conn:
        assert tuple(
            conn.execute(
                "SELECT display_album,isrc,norm_title FROM tracks WHERE canonical_id=?", (new,)
            ).fetchone()
        ) == (
            "Clean",
            "USABC1234567",
            "tides",
        )
        assert conn.execute("SELECT canonical_id FROM track_provider_aliases").fetchone()[0] == new
        assert (
            conn.execute(
                "SELECT count(*) FROM manual_exclusion_reviews WHERE review_id=?", (rid,)
            ).fetchone()[0]
            == 4
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM track_provider_map WHERE canonical_id='keep' AND provider=?",
                (split,),
            ).fetchone()[0]
            == 0
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        for row in conn.execute(
            "SELECT i.id,i.canonical_id,m.provider FROM playlist_items i "
            "JOIN playlist_item_provider_map m ON i.id=m.playlist_item_id"
        ):
            assert row["canonical_id"] == (new if row["provider"] == split else "keep")
            assert (row["id"] > 2) == (row["provider"] == split)
        for row in conn.execute("SELECT * FROM sync_snapshots WHERE provider=?", (split,)):
            payload = json.loads(row["snapshot_json"])
            if "playlist" in row["scope"]:
                payload = payload["items"]
                assert {e["item_id"] for e in payload} == {3, 4}
            assert all(e["canonical_id"] == new for e in payload)
        assert Identity(conn).target(split, ["keep"]) is None
        assert conn.execute("SELECT is_liked FROM likes WHERE canonical_id='keep'").fetchone()[0]
        assert (
            conn.execute(
                "SELECT count(*) FROM playlist_items WHERE canonical_id='keep' "
                "AND deleted_at IS NULL"
            ).fetchone()[0]
            == 2
        )

def test_override_rejects_protected_slot_and_normal_action_misuse(client):
    db = client.app.state.db
    with db.transaction() as conn:
        attach(conn, "other", "spotify", "s")
        attach(conn, "keep", "apple", "123")
        attach(conn, "other", "apple", "pending", status="needs_review", library_id="i.pending")
        insert_exclusion(conn, "spotify", "s", "apple", "123", utcnow())
    rid = enqueue_pair(db, "exclusion_recheck")
    item = listed(client)
    assert "comparison_reason" in item["candidates"][0]
    assert not item["candidates"][0].get("exclusion_blocked")
    options = dict(
        override_exclusions=True,
        target_canonical_id="keep",
        expected_choice_revision=item["choice_revision"],
    )
    assert resolve(client, rid, "merge", **options).status_code == 409
    assert resolve(client, rid, "confirm_bindings").status_code == 400
    assert resolve(client, rid, "skip", **options).status_code == 400
    assert resolve(client, rid, "merge", primary_overrides={"apple": "123"}).status_code == 400
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 1
        conn.execute(
            "UPDATE track_provider_map SET catalog_id=NULL, library_item_id=NULL, "
            "status='unavailable', match_tier='manual' WHERE catalog_id='pending'"
        )
    assert listed(client)["candidates"][0]["exclusion_blocked"]
    options["expected_choice_revision"] = listed(client)["choice_revision"]
    assert resolve(client, rid, "merge", **options).is_success
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1


def test_split_moves_legacy_occurrence_receipts_and_holds(client):
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
        conn.execute(
            "UPDATE track_provider_map SET library_item_id='i.one' "
            "WHERE canonical_id='keep' AND provider='apple'"
        )
        conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','Playlist')")
        conn.execute(
            "INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id)"
            " VALUES('p','apple','r')"
        )
        conn.execute(
            "INSERT INTO playlist_items(id,playlist_id,canonical_id,position) "
            "VALUES(1,'p','keep',0)"
        )
        conn.execute(
            "INSERT INTO playlist_item_provider_map"
            "(playlist_item_id,provider,provider_item_id) VALUES(1,'apple','r:i.one')"
        )
        for prefix in ("", "live:"):
            item = {"catalog_id": PRIMARY["apple"], "library_item_id": "i.one"}
            snapshot(conn, "apple", prefix + "playlist:p", [item])
            sid = snapshot(conn, "apple", prefix + "likes", [dict(item, canonical_id="keep")])
            conn.execute(
                "INSERT INTO routine_like_absences VALUES(?,'keep'),(?,'other')", (sid, sid)
            )
    rid = conflict(db)
    response = resolve(
        client,
        rid,
        "split_provider",
        split_provider="apple",
        expected_choice_revision=listed(client)["choice_revision"],
    )
    assert response.is_success, response.text
    new = response.json()["new_canonical_id"]
    with db.connect() as conn:
        for row in conn.execute(
            "SELECT snapshot_json FROM sync_snapshots WHERE scope LIKE '%playlist:p'"
        ):
            entry = json.loads(row[0])[0]
            assert entry["item_id"] == 2 and entry["canonical_id"] == new
        assert {
            row[0] for row in conn.execute("SELECT canonical_id FROM routine_like_absences")
        } == {
            "other",
            new,
        }
        assert (
            conn.execute("SELECT playlist_item_id FROM playlist_item_provider_map").fetchone()[0]
            == 2
        )


def displayed_bindings(db):
    with db.connect() as conn:
        return [
            (cid, provider, catalog, "primary" if key > 0 else "alias")
            for cid, provider, catalog, key in conn.execute(
                "SELECT canonical_id,provider,catalog_id,id FROM track_provider_bindings "
                "WHERE status='active'"
            )
        ]


def test_batch_rejects_individual_binding_decisions(client):
    option = {"split_provider": "apple"}
    response = client.post(
        "/api/reviews/batch-resolve",
        json={
            "items": [dict(review_id="id", action="merge", target_canonical_id="keep", **option)]
        },
    )
    assert response.status_code == 422


def test_audit_keep_separate_pins_and_undoes_all_displayed_pairs(client):
    reason = "exclusion_recheck"
    db = client.app.state.db
    with db.transaction() as conn:
        recordings(conn)
    rid = enqueue_pair(db, reason)
    item = listed(client)
    assert resolve(client, rid, "keep_separate").status_code == 409
    result = resolve(client, rid, "keep_separate", expected_choice_revision=item["choice_revision"])
    assert result.is_success, result.text
    expected = {
        tuple(sorted((source, target)))
        for source in [("ytm", VIDEO), ("apple", DELUXE)]
        for target in PRIMARY.items()
    }
    pairs = receipt(db, rid)["excluded_pairs"]
    assert len(pairs) == 6
    assert {
        ((p["provider_a"], p["catalog_id_a"]), (p["provider_b"], p["catalog_id_b"])) for p in pairs
    } == expected
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 6
        assert (
            conn.execute(
                "SELECT count(*) FROM manual_exclusion_reviews WHERE review_id=?", (rid,)
            ).fetchone()[0]
            == 6
        )
    assert client.post(f"/api/reviews/{rid}/undo").is_success
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM manual_exclusions").fetchall()
        assert not conn.execute("SELECT * FROM manual_exclusion_reviews").fetchall()


def split_track(client, provider):
    rid = conflict(client.app.state.db)
    result = resolve(
        client,
        rid,
        "split_provider",
        split_provider=provider,
        expected_choice_revision=listed(client)["choice_revision"],
    )
    assert result.is_success, result.text
    return result.json()["new_canonical_id"]


@pytest.mark.parametrize("promote,conflict_isrc", [(True, True), (False, False)])
def test_surviving_primaries_refresh_metadata_and_isrc(client, promote, conflict_isrc):
    db = client.app.state.db
    artwork = "https://i.scdn.co/image/current"
    raw = dict(
        artist="The Artist",
        title="Tides",
        album="Music",
        duration_ms=197000,
        artwork_url=artwork,
        isrc="USABC1234567",
    )
    with db.transaction() as conn:
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
        if promote:
            attach(conn, "other", "ytm", VIDEO)
        conn.execute(
            "UPDATE tracks SET display_title='Stale',isrc='USABC1111111',artwork_url='old'"
        )
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE catalog_id=?",
            (json.dumps(raw), VIDEO if promote else PRIMARY["spotify"]),
        )
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE catalog_id=?",
            (json.dumps(dict(raw, title="Stale", isrc="USABC1111111")), PRIMARY["ytm"]),
        )
        if conflict_isrc:
            conn.execute(
                "UPDATE track_provider_map SET raw_json=? WHERE provider='apple'",
                (json.dumps({"isrc": "USABC2222222"}),),
            )
    if promote:
        merge_tracks(
            db,
            "other",
            "keep",
            primary_overrides={"ytm": VIDEO},
            expected_bindings=displayed_bindings(db),
        )
    else:
        split_track(client, "ytm")
    with db.connect() as conn:
        track = conn.execute(
            "SELECT display_artist,display_title,display_album,norm_artist,norm_title,norm_album,"
            "duration_ms,artwork_url,isrc FROM tracks WHERE canonical_id='keep'"
        ).fetchone()
        assert tuple(track) == (
            "The Artist",
            "Tides",
            "Music",
            "the artist",
            "tides",
            "music",
            197000,
            artwork,
            None if conflict_isrc else raw["isrc"],
        )


def paired_membership(conn, previous, current, *, live=True, tombstone=False):
    """One shared occurrence and Like, with independent saved and observed membership."""
    conn.execute("UPDATE provider_accounts SET auth_status='connected'")
    conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','Mix')")
    conn.execute("INSERT INTO tracks(canonical_id) VALUES('keep')")
    if previous:
        deleted = "2026-01-01" if tombstone else None
        conn.execute(
            "INSERT INTO likes(canonical_id,is_liked,deleted_at) VALUES('keep',?,?)",
            (not tombstone, deleted),
        )
        conn.execute(
            """INSERT INTO playlist_items
               (id,playlist_id,canonical_id,position,deleted_at,provider_item_meta_json)
               VALUES(1,'p','keep',0,?,'{"live":true}')""",
            (deleted,),
        )
    fresh = {}
    for provider, catalog in PRIMARY.items():
        handle = {"apple": "i.song", "ytm": "set", "spotify": None}[provider]
        attach(conn, "keep", provider, catalog, library_id=handle)
        conn.execute(
            "INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id)"
            " VALUES('p',?,?)",
            (provider, provider),
        )
        if provider in previous:
            conn.execute(
                "INSERT INTO playlist_item_provider_map"
                "(playlist_item_id,provider,provider_item_id) VALUES(1,?,?)",
                (provider, provider + ":" + (handle or "0:" + catalog)),
            )
        song = dict(canonical_id="keep", catalog_id=catalog, library_item_id=handle)
        for prefix, members in [("", current), ("live:", previous)]:
            if prefix and not live:
                continue
            present = provider in members
            snapshot(conn, provider, prefix + "likes", [song] if present else [])
            entry = dict(song, item_id=1) if provider in previous else song
            snapshot(conn, provider, prefix + "playlist:p", {"items": [entry] if present else []})
        remote = RemoteTrack(provider=provider, catalog_id=catalog, library_item_id=handle)
        rows = [remote] if provider in current else []
        fresh[provider] = {"likes": rows, "playlist:p": rows}
    return fresh


@pytest.mark.parametrize(
    "provider,event", [("spotify", "gain"), ("ytm", "tombstone"), ("apple", "gain")]
)
def test_pending_binding_conflict_freezes_likes_and_occurrences(client, provider, event):
    db = client.app.state.db
    previous = set() if event == "gain" else set(PRIMARY)
    current = set(PRIMARY) - {provider} if event == "loss" else {provider}
    with db.transaction() as conn:
        paired_membership(conn, previous, current, tombstone=event == "tombstone")
    rid = conflict(db)
    assert rid
    with db.connect() as conn:
        identity = Identity(conn)
        assert all(identity.target(p, ["keep"]) is None for p in PRIMARY)
        likes = [tuple(r) for r in conn.execute("SELECT is_liked,deleted_at FROM likes")]
        items = [r[0] for r in conn.execute("SELECT deleted_at FROM playlist_items")]
        if event == "gain":
            assert likes == items == []
        else:
            assert likes == [(0, "2026-01-01")] and items == ["2026-01-01"]


def test_split_seeds_only_authoritative_like_membership(client):
    baseline = "unverified"
    db = client.app.state.db
    with db.transaction() as conn:
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
            if provider != "apple":
                snapshot(conn, provider, "likes", [])
                snapshot(conn, provider, "live:likes", [])
        item = dict(canonical_id="keep", catalog_id=PRIMARY["apple"])
        snapshot(conn, "apple", "likes", [item])
        if baseline.startswith("empty"):
            snapshot(conn, "apple", "live:likes", [])
        else:
            snapshot(
                conn,
                "apple",
                "live:likes",
                [dict(item, like_receipt_unverified=baseline == "unverified")],
            )
    new = split_track(client, "apple")
    with db.transaction() as conn:
        for row in conn.execute("SELECT snapshot_json FROM sync_snapshots WHERE provider='apple'"):
            assert all(e["canonical_id"] == new for e in json.loads(row[0]))
        assert bool(
            conn.execute(
                "SELECT 1 FROM likes WHERE canonical_id=? AND is_liked AND deleted_at IS NULL",
                (new,),
            ).fetchone()
        ) == (baseline == "verified")


def test_split_conflict_gain_follows_provider(client):
    gain_provider = "spotify"
    db = client.app.state.db
    with db.transaction() as conn:
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
            sid = snapshot(conn, provider, "live:likes", [])
            if provider == gain_provider:
                gain = sid
        conn.execute("INSERT INTO routine_like_conflicts VALUES('keep',?)", (gain,))
    new = split_track(client, "apple")
    owner, other = (new, "keep") if gain_provider == "apple" else ("keep", new)
    with db.transaction() as conn:
        assert dict(conn.execute("SELECT * FROM routine_like_conflicts")) == {
            owner: gain,
            other: None,
        }


def unbound_splits(conn, provider, scope="likes"):
    """Split songs without a complete live checkpoint of the scope for their new binding."""
    return {
        row[0]
        for row in conn.execute(
            """SELECT g.canonical_id FROM split_guards g WHERE g.provider=? AND NOT EXISTS (
                   SELECT 1 FROM sync_snapshots s
                   JOIN split_checkpoints c ON c.snapshot_id=s.id
                   JOIN track_provider_map m ON m.id=c.binding_id
                   WHERE s.provider=g.provider AND s.scope='live:' || ?
                     AND s.latest_read_complete AND m.provider=g.provider
                     AND m.canonical_id=g.canonical_id
               )""", (provider, scope),
        )
    }


def test_split_protection_releases_per_complete_live_scope(client):
    from music_brain.ingest.snapshots import _write_snapshot

    db = client.app.state.db
    with db.transaction() as conn:
        paired_membership(conn, set(PRIMARY), set(PRIMARY), live=False)
    split_track(client, "ytm")
    with db.transaction() as conn:
        attach(conn, "keep", "ytm", VIDEO)
        _write_snapshot(conn, "ytm", "live:likes", [], utcnow(), fresh=False)
        assert unbound_splits(conn, "ytm", "likes") == {"keep"}
        _write_snapshot(conn, "ytm", "live:likes", [], utcnow(), fresh=True)
        _write_snapshot(conn, "ytm", "live:playlist:p", {"items": []}, utcnow(), fresh=True)
        conn.execute(
            "UPDATE sync_snapshots SET latest_read_complete=0 WHERE scope='live:playlist:p'"
        )
        assert not unbound_splits(conn, "ytm", "likes")
        assert unbound_splits(conn, "ytm", "playlist:p") == {"keep"}
        conn.execute("UPDATE sync_snapshots SET latest_read_complete=1")
        assert not unbound_splits(conn, "ytm", "playlist:p")
        conn.execute(
            "UPDATE track_provider_map SET catalog_id='another' "
            "WHERE canonical_id='keep' AND provider='ytm'"
        )
        assert unbound_splits(conn, "ytm", "likes") == {"keep"}
        assert unbound_splits(conn, "ytm", "playlist:p") == {"keep"}
        _write_snapshot(conn, "ytm", "live:likes", [], utcnow(), fresh=True)
        assert not unbound_splits(conn, "ytm", "likes")
        assert unbound_splits(conn, "ytm", "playlist:p") == {"keep"}


@pytest.mark.parametrize("tombstone", [True, False])
def test_split_cannot_revive_superseded_like(client, tombstone):
    db = client.app.state.db
    with db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
            item = dict(canonical_id="keep", catalog_id=catalog)
            snapshot(conn, provider, "likes", [item] if provider == "apple" else [])
            snapshot(conn, provider, "live:likes", [])
        if tombstone:
            conn.execute(
                "INSERT INTO likes(canonical_id,is_liked,deleted_at) VALUES('keep',0,'2026-01-01')"
            )
    detached = split_track(client, "apple")
    with db.transaction() as conn:
        attach(conn, detached, "spotify", "2" * 22)
    with db.connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM likes WHERE is_liked AND deleted_at IS NULL"
        ).fetchone()


def test_split_cannot_revive_like_from_incomplete_checkpoint(client):
    state = "incomplete"
    db = client.app.state.db
    with db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
        for provider, catalog in PRIMARY.items():
            attach(conn, "keep", provider, catalog)
            item = dict(canonical_id="keep", catalog_id=catalog)
            snapshot(conn, provider, "likes", [item] if provider == "apple" else [])
            if provider != "apple":
                snapshot(conn, provider, "live:likes", [])
        live_item = dict(
            canonical_id="keep",
            catalog_id=PRIMARY["apple"],
            like_receipt_unverified=state == "unverified",
        )
        sid = snapshot(conn, "apple", "live:likes", [live_item])
        conn.execute("UPDATE sync_snapshots SET latest_read_complete=0 WHERE id=?", (sid,))
    detached = split_track(client, "apple")
    with db.transaction() as conn:
        attach(conn, detached, "spotify", "2" * 22)
    with db.connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM likes WHERE is_liked AND deleted_at IS NULL"
        ).fetchone()


def test_cached_scope_save_does_not_release_split_protection(client):
    db = client.app.state.db
    with db.transaction() as conn:
        paired_membership(conn, set(PRIMARY), set(PRIMARY), live=False)
        attach(conn, "unrelated", "ytm", "UNREL_YTM_1")
        attach(conn, "unrelated", "spotify", "3" * 22)
        conn.execute("INSERT INTO likes(canonical_id) VALUES('unrelated')")
    split_track(client, "ytm")
    with db.transaction() as conn:
        attach(conn, "keep", "ytm", VIDEO)
        assert unbound_splits(conn, "ytm", "likes") == {"keep"}
