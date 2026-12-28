"""Release links change only local metadata, including on review undo."""

import json
from unittest.mock import patch

import pytest

from music_brain import db as database
from music_brain.db import Database, init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.queries import list_reviews, search_tracks
from music_brain.matching.recording_groups import (
    clear_provider_fallback,
    hydrate_recording_groups,
    link_canonical_aliases,
    set_provider_fallback,
    unlink_canonical_alias,
)
from music_brain.matching.reviews import (
    ReviewConflict,
    ReviewRejected,
    resolve_review,
    undo_review,
)
from music_brain.sync import catalog_lookup
from music_brain.sync.catalog_lookup import (
    _catalog_decision,
    _refresh_evidence,
    _save_review_conn,
)
from tests.audit_rows import enqueue_audit_review


def get_track_recording_group(conn, canonical_id):
    return hydrate_recording_groups(conn, [canonical_id]).get(canonical_id)


def test_recording_migration(tmp_path, monkeypatch):
    db = Database(tmp_path / "migrate.db")
    migrations = database.load_migrations()
    scripts = {v: sql for v, _, sql in migrations}
    assert "track_provider_aliases" in scripts[20]
    assert "recording_groups" not in scripts[20]
    assert scripts[22].startswith("-- Migration 22.")
    with db.connect() as conn:
        with monkeypatch.context() as patch:
            before_groups = [m for m in migrations if m[0] <= 21]
            patch.setattr(database, "load_migrations", lambda: before_groups)
            database.apply_migrations(conn)
            assert (
                conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 21
            )
            assert not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='recording_groups'"
            ).fetchone()
            conn.execute("INSERT INTO tracks(canonical_id) VALUES('preserved')")
            conn.commit()
        database.apply_migrations(conn)
        database.apply_migrations(conn)
        assert conn.execute("SELECT canonical_id FROM tracks").fetchone()[0] == "preserved"
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert {
            "recording_groups",
            "recording_group_members",
            "recording_group_history",
            "track_provider_fallbacks",
            "like_fallback_claims",
            "idx_rgm_group",
            "idx_tpf_via",
            "idx_lfc_logical",
        } <= names
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def seed(db):
    with db.transaction() as conn:
        conn.executemany(
            "INSERT INTO tracks(canonical_id,display_album,display_title) VALUES(?,?,'Song')",
            [("a", "Single"), ("b", "Album"), ("c", "Collection"), ("d", "Anthology")],
        )
        conn.executemany(
            """
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status)
            VALUES (?,?,?,?)
        """,
            [
                ("a", "spotify", "s", "active"),
                ("a", "apple", None, "unavailable"),
                ("a", "ytm", None, "needs_review"),
                ("b", "apple", "123", "active"),
                ("b", "ytm", "video", "active"),
                ("c", "apple", "456", "active"),
                ("c", "ytm", " ", "active"),
                ("d", "ytm", "d-video", "active"),
            ],
        )
        conn.execute("INSERT INTO likes(canonical_id) VALUES('a'),('b')")
        conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','My songs')")
        conn.execute(
            "INSERT INTO playlist_items(playlist_id,canonical_id,position) "
            "VALUES('p','a',0),('p','b',1)"
        )
        conn.execute(
            "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
            "VALUES('spotify','live:likes','unchanged','[]')"
        )
    return db


@pytest.fixture
def db(settings):
    return seed(init_db(settings.db_path))


def test_linked_catalog_owner_reports_its_own_youtube_upload_without_exposing_id(db):
    kind = "alias"
    link_canonical_aliases(db, "a", "b")
    marker = json.dumps({"source_type": "upload", "removal_unverified": kind == "held"})
    with db.transaction() as conn:
        if kind == "alias":
            conn.execute(
                "INSERT INTO track_provider_aliases(canonical_id, provider, catalog_id, raw_json) "
                "VALUES('b', 'ytm', 'private-id', ?)", (marker,),
            )
        else:
            conn.execute(
                "UPDATE track_provider_map SET raw_json=?, catalog_id=?, status=? "
                "WHERE canonical_id='b' AND provider='ytm'",
                (
                    {"invalid": "{", "public": None}.get(kind, marker),
                    " \t" if kind == "blank" else "private-id",
                    "unavailable" if kind == "inactive" else "active",
                ),
            )
        before = conn.total_changes
        groups = hydrate_recording_groups(conn, ["a", "b"])
        assert conn.total_changes == before
    sibling, = groups["a"]["siblings"]
    assert sibling["source_type"] == "catalog"
    assert sibling["has_ytm_upload"] is (kind in {"primary", "held", "alias"})
    assert "private-id" not in json.dumps(groups)
    assert not groups["b"]["siblings"][0].get("has_ytm_upload")
    assert "ytm" in sibling["exact_providers"]


def protected(db):
    with db.connect() as conn:
        return {
            table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in (
                "tracks",
                "track_provider_map",
                "track_provider_aliases",
                "likes",
                "playlist_items",
                "sync_snapshots",
            )
        }


def pointers(db):
    with db.connect() as conn:
        return {
            tuple(r)
            for r in conn.execute(
                "SELECT canonical_id,provider,via_canonical_id FROM track_provider_fallbacks"
            )
        }


def test_union_exclusions_and_precise_auto_fill(db):
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('a','spotify','alias')"
        )
        insert_exclusion(conn, "spotify", "alias", "apple", "456", utcnow())
    original = protected(db)
    result = link_canonical_aliases(db, "a", "b")
    assert result["group_revision"] == 1
    assert pointers(db) == {("a", "apple", "b"), ("b", "spotify", "a")}
    assert len(result["auto_fallbacks"]) == 2
    with pytest.raises(ReviewConflict, match="exclusion"):
        link_canonical_aliases(db, "b", "c")
    with pytest.raises(ReviewConflict, match="changed"):
        link_canonical_aliases(db, "b", "c", expected_group_revisions={result["group_id"]: 0})
    merged = link_canonical_aliases(
        db, "b", "c", override_exclusions=True, expected_group_revisions={result["group_id"]: 1}
    )
    assert merged["group_revision"] == 2
    assert pointers(db) == {("a", "apple", "b"), ("b", "spotify", "a"), ("c", "spotify", "a")}
    assert protected(db) == original
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM manual_exclusions").fetchall()
        group = get_track_recording_group(conn, "a")
        assert {s["canonical_id"] for s in group["siblings"]} == {"b", "c"}
        assert group["fallbacks"]["apple"]["via_canonical_id"] == "b"
        assert len(group["used_as_fallback_by"]) == 2
        assert conn.execute("SELECT count(*) FROM recording_group_history").fetchone()[0] == 2


def test_fill_in_invariants(db):
    link_canonical_aliases(db, "a", "b", auto_fill_unavailable=False)
    link_canonical_aliases(db, "a", "c", auto_fill_unavailable=False)
    assert not pointers(db)
    with pytest.raises(ReviewRejected):
        set_provider_fallback(db, "a", "spotify", "a")
    with pytest.raises(ReviewRejected):
        clear_provider_fallback(db, "a", "apple")
    with pytest.raises(ReviewRejected):
        set_provider_fallback(db, "a", "radio", "b")
    for source, provider, via in [
        ("d", "apple", "b"),
        ("c", "apple", "b"),
        ("a", "ytm", "b"),
        ("b", "spotify", "c"),
        ("c", "spotify", "b"),
    ]:
        with pytest.raises(ReviewConflict):
            set_provider_fallback(db, source, provider, via)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_map WHERE canonical_id='a' AND provider='ytm'")
    with pytest.raises(ReviewConflict, match="active exact"):
        set_provider_fallback(db, "a", "ytm", "c")
    set_provider_fallback(db, "b", "spotify", "a")
    with pytest.raises(ReviewConflict, match="active exact"):
        set_provider_fallback(db, "c", "spotify", "b")
    set_provider_fallback(db, "a", "apple", "b")
    set_provider_fallback(db, "a", "apple", "c")
    assert pointers(db) == {("a", "apple", "c"), ("b", "spotify", "a")}
    clear_provider_fallback(db, "a", "apple")
    assert pointers(db) == {("b", "spotify", "a")}
    with db.connect() as conn:
        assert [
            r[0] for r in conn.execute("SELECT action FROM recording_group_history ORDER BY id")
        ][-2:] == ["set_fallback", "clear_fallback"]


def test_reject_local_and_missing(db):
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='local' WHERE canonical_id='b'")
    with pytest.raises(ReviewConflict):
        link_canonical_aliases(db, "a", "b")
    for target in ("a", "missing"):
        with pytest.raises(ReviewRejected):
            link_canonical_aliases(db, "a", target)
    assert not pointers(db)


def test_lock_and_sync_exclusion(db):
    lock = try_acquire_job_lock(db.db_path.parent)
    assert lock is not None
    try:
        with pytest.raises(ReviewConflict, match="running"):
            link_canonical_aliases(db, "a", "b")
    finally:
        release_job_lock(lock)
    link_canonical_aliases(db, "a", "b")
    with db.transaction() as conn:
        conn.execute("INSERT INTO sync_runs(run_id,mode,status) VALUES('run','audit','running')")
    for operation, args in [
        (link_canonical_aliases, ("a", "c")),
        (unlink_canonical_alias, ("a",)),
        (set_provider_fallback, ("a", "apple", "b")),
        (clear_provider_fallback, ("a", "apple")),
    ]:
        with pytest.raises(ReviewConflict, match="running"):
            operation(db, *args)


def test_unlink_detaches_claims_and_preserves_receipts(db):
    original = protected(db)
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "a", "c")
    with db.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO like_fallback_claims(provider,scope,physical_catalog_id,
                logical_canonical_id,binding_canonical_id,representation)
            VALUES ('apple','likes',?,?,?,'recording_fallback')
        """,
            [("123", "a", "b"), ("s", "b", "a"), ("456", "b", "c")],
        )
    unlink_canonical_alias(db, "a")
    assert not pointers(db)
    with db.connect() as conn:
        assert [
            r[0]
            for r in conn.execute("SELECT representation FROM like_fallback_claims ORDER BY rowid")
        ] == ["detached", "detached", "recording_fallback"]
        assert set(hydrate_recording_groups(conn, ["a", "b", "c"])) == {"b", "c"}
    unlink_canonical_alias(db, "b")
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM recording_groups").fetchall()
        assert not conn.execute("SELECT * FROM recording_group_members").fetchall()
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert original == protected(db)


def pair(db, source="a", target="b", reason="duplicate_recording"):
    return enqueue_audit_review(
        db,
        reason=reason,
        source_canonical_id=source,
        target_canonical_id=target,
        note="Compare the releases.",
    )


def test_review_link_reciprocal_and_undo(db):
    original = protected(db)
    rid = pair(db)
    with db.transaction() as conn:
        conn.execute("""
            INSERT INTO review_queue(review_id,source_provider,target_provider,canonical_id,
                source_track_json,candidates_json,reason)
            SELECT 'reverse',target_provider,source_provider,'b',
                   json_extract(candidates_json,'$[0]'),
                   json_array(json(source_track_json)),'exclusion_recheck' FROM review_queue
        """)
    with pytest.raises(ReviewConflict):
        resolve_review(db, rid, "link_alias", "b")
    revision = next(
        r["choice_revision"] for r in list_reviews(db)["reviews"] if r["review_id"] == rid
    )
    result = resolve_review(db, rid, "link_alias", "b", expected_choice_revision=revision)
    assert set(result["changed_review_ids"]) == {rid, "reverse"}
    assert not list_reviews(db)["reviews"]
    assert original == protected(db)
    assert len(result["auto_fallbacks"]) == 2
    for review in list_reviews(db, status="resolved")["reviews"]:
        assert review["resolution_action"] == "link_alias"
        assert review["recording_group"]["group_id"] == result["group_id"]
        assert review["candidates"][0]["recording_group"]["revision"] == 1
        assert review["source_track"]["provider_fallbacks"]
    undone = undo_review(db, rid)
    assert set(undone["changed_review_ids"]) == {rid, "reverse"}
    assert len(list_reviews(db)["reviews"]) == 2
    assert not pointers(db)
    assert original == protected(db)
    with db.connect() as conn:
        assert not get_track_recording_group(conn, "a")


def test_undo_union_restores_original_pairs_and_exclusions(db):
    left = link_canonical_aliases(db, "a", "b")
    right = link_canonical_aliases(db, "c", "d")
    original = pointers(db)
    previous = pair(db, "a", "d")
    decide(db, previous, "keep_separate")
    rid = pair(db, "b", "c", "exclusion_recheck")
    review = pending_review(db, rid)
    revision = review["choice_revision"]
    candidate = review["candidates"][0]
    assert not candidate.get("exclusion_blocked")
    assert candidate["link_exclusion_blocked"]
    (block,) = candidate["link_blocking_exclusions"]
    assert (block["catalog_id_a"], block["catalog_id_b"]) == ("s", "d-video")
    with pytest.raises(ReviewConflict):
        resolve_review(db, rid, "link_alias", "c", expected_choice_revision=revision)
    resolve_review(
        db, rid, "link_alias", "c", expected_choice_revision=revision, override_exclusions=True
    )
    with db.connect() as conn:
        assert len(get_track_recording_group(conn, "a")["siblings"]) == 3
    undo_review(db, rid)
    assert pointers(db) == original
    with db.connect() as conn:
        assert get_track_recording_group(conn, "b")["group_id"] == left["group_id"]
        assert get_track_recording_group(conn, "c")["group_id"] == right["group_id"]
        assert (
            conn.execute("SELECT review_id FROM manual_exclusion_reviews").fetchone()[0] == previous
        )


def test_choice_and_undo_drift(db):
    rid = pair(db)
    stale = list_reviews(db)["reviews"][0]["choice_revision"]
    link_canonical_aliases(db, "a", "c")
    with pytest.raises(ReviewConflict):
        resolve_review(db, rid, "link_alias", "b", expected_choice_revision=stale)
    revision = list_reviews(db)["reviews"][0]["choice_revision"]
    resolve_review(db, rid, "link_alias", "b", expected_choice_revision=revision)
    link_canonical_aliases(db, "b", "d")
    with pytest.raises(ReviewConflict, match="changed"):
        undo_review(db, rid)
    assert list_reviews(db, status="resolved")["total"] == 1


def test_alias_api(client):
    seed(client.app.state.db)
    path = "/api/tracks/a"
    resp = client.post(
        path + "/alias-links", json={"target_canonical_id": "b", "auto_fill_unavailable": False}
    )
    assert resp.status_code == 200, resp.text
    gid = resp.json()["group_id"]
    resp = client.put(path + "/fallbacks/apple", json={"via_canonical_id": "b"})
    assert resp.status_code == 200, resp.text
    assert client.put(path + "/fallbacks/ytm", json={"via_canonical_id": "b"}).status_code == 409

    def track():
        return next(
            t for t in client.get("/api/audit/tracks").json()["tracks"] if t["canonical_id"] == "a"
        )

    assert track()["recording_group"]["group_id"] == gid
    assert track()["provider_fallbacks"]["apple"] == dict(
        via_canonical_id="b", album="Album", active=True
    )
    assert client.delete(path + "/fallbacks/apple").status_code == 200
    assert track()["provider_fallbacks"] == {}
    assert client.delete(path + "/alias-links").status_code == 200
    assert track()["recording_group"] is None


def test_a_song_with_several_releases_is_one_row(client):
    db = seed(client.app.state.db)
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "a", "d")
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET display_artist='Star'")
        conn.execute(
            "UPDATE tracks SET source_type='upload', display_title='File' WHERE canonical_id='d'"
        )

    def rows(**search):
        page = search_tracks(db, songs=True, **search)
        return page["total"], [
            (song["canonical_id"], {release["canonical_id"] for release in song["releases"]})
            for song in page["tracks"]
        ]

    # The owner's own file names the song. Without an artist or album, a store release does.
    assert rows() == (2, [("d", {"a", "b"}), ("c", set())])
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='d'")
    assert rows() == (2, [("b", {"a", "d"}), ("c", set())])
    assert rows(limit=1, offset=1) == (2, [("c", set())])
    # A search or filter shows the release that it finds, with the rest of the song.
    assert rows(q="file") == (1, [("d", {"a", "b"})])
    assert rows(provider="spotify") == (1, [("a", {"b", "d"})])
    # Linked releases put the song on more services.
    assert rows(overlap="all_three") == (1, [("b", {"a", "d"})])
    assert rows(overlap="two_services") == (1, [("c", set())])
    assert rows(overlap="single_service") == (0, [])
    assert rows(liked_only=True) == (1, [("b", {"a", "d"})])
    # Without the choice there is one row for each release, as Bind and Link need it.
    assert search_tracks(db)["total"] == 4
    assert client.get("/api/audit/tracks?songs=true").json()["total"] == 2
    counts = client.get("/api/status").json()["counts"]
    assert (counts["tracks"], counts["likes"]) == (2, 1)


def test_link_review_batch_requires_current_revision(client):
    db = seed(client.app.state.db)
    rid = pair(db)
    body = {"action": "link_alias", "target_canonical_id": "b"}
    path = f"/api/reviews/{rid}/resolve"
    assert client.post(path, json=body).status_code == 409
    def batch():
        return client.post(
            "/api/reviews/batch-resolve", json={"items": [{"review_id": rid, **body}]}
        ).json()

    assert batch()["failed"][0]["status_code"] == 409
    body["expected_choice_revision"] = list_reviews(db)["reviews"][0]["choice_revision"]
    assert batch()["succeeded"][0]["review_id"] == rid
    assert list_reviews(db, status="resolved")["reviews"][0]["decision_kind"] == "link_group"
    assert client.post(f"/api/reviews/{rid}/undo").status_code == 200


def test_release_guard(settings):
    left, right = "Wind Chime - Single", "Orchard Signals"
    db = init_db(settings.db_path)
    a = RemoteTrack(
        provider="spotify",
        catalog_id="s",
        title="Song",
        artist="Ada",
        album=left,
        duration_ms=180000,
        isrc="USABC1234567",
    )
    b = a.model_copy(update=dict(provider="apple", catalog_id="123", album=right))
    dumps = {t.provider: ProviderDump(provider=t.provider, liked_tracks=[t]) for t in (a, b)}
    apply_dumps(db, dumps)
    result = _catalog_decision(a.model_dump(), [b], "isrc")
    with db.connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT canonical_id FROM tracks")]
    assert len(ids) == 2 and result == ("review", None, [b], "album")
    (review,) = list_reviews(db)["reviews"]
    assert review["reason"] == "duplicate_recording"
    link_canonical_aliases(db, *ids)
    apply_dumps(db, dumps)
    assert not list_reviews(db)["reviews"]
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_map")
    apply_dumps(db, {})
    with db.connect() as conn:
        assert {r[0] for r in conn.execute("SELECT canonical_id FROM tracks")} == set(ids)


def pending_review(db, rid):
    return next(r for r in list_reviews(db)["reviews"] if r["review_id"] == rid)


def decide(db, rid, action="link_alias", target=None, **kwargs):
    return resolve_review(
        db,
        rid,
        action,
        target,
        expected_choice_revision=pending_review(db, rid)["choice_revision"],
        **kwargs,
    )


@pytest.mark.parametrize("case", ['reassigned', 'inactive_source'])
def test_link_requires_current_source_and_candidate_ownership(db, case):
    rid = pair(db)
    with db.transaction() as conn:
        if case == "reassigned":
            conn.execute("UPDATE track_provider_map SET canonical_id='d' WHERE catalog_id='123'")
        elif case == "inactive_source":
            conn.execute("UPDATE track_provider_map SET status='unavailable' WHERE catalog_id='s'")
    # Even with a fresh revision the supplied target must own an offered recording.
    with pytest.raises(ReviewConflict):
        decide(db, rid, target="c" if case == "unrelated" else "b")
    assert pending_review(db, rid)
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM recording_groups").fetchone()


def test_link_research_candidate_uses_current_owner_and_indirect_exclusions(db):
    rid = pair(db)
    link_canonical_aliases(db, "a", "d")
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", "d-video", "apple", "456", utcnow())
        conn.execute(
            """
            UPDATE review_queue SET research_json=json_set(research_json, '$.candidate',
                json_object('provider','apple','catalog_id','456','title','Song'))
            WHERE review_id=?
        """,
            (rid,),
        )
    preview = pending_review(db, rid)["research"]["candidate"]
    assert preview["canonical_id"] == "c"
    assert preview["link_exclusion_blocked"] and not preview.get("exclusion_blocked")
    assert decide(db, rid, target="c", override_exclusions=True)["target_canonical_id"] == "c"


@patch.object(catalog_lookup, "linked_copy", lambda *_: None)
def lookup_review(db, catalog="123", *, album="Album"):
    """A question from before a linked release had the song. Later ones are not asked."""
    row = dict(canonical_id="a", artist="Singer", album="Single", title="Song", duration_ms=180000)
    candidate = RemoteTrack(
        provider="apple", catalog_id=catalog, artist="Singer", title="Song", album=album
    )
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_map WHERE canonical_id='a' AND status != 'active'")
        assert _save_review_conn(conn, row, "apple", [candidate], "album")
        return conn.execute("SELECT review_id FROM review_queue WHERE status='pending'").fetchone()[
            0
        ]


@pytest.mark.parametrize("undo", [False, True])
def test_link_lookup_retires_only_own_provisional_map(db, undo):
    rid = lookup_review(db)
    result = decide(db, rid, target="b")
    assert result["provisional_slot"]["id"]
    assert ("a", "apple", "b") in pointers(db)
    with db.connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM track_provider_map WHERE status='needs_review'"
        ).fetchone()
    if undo:
        undo_review(db, rid)
        assert pending_review(db, rid)
        assert not pointers(db)
        with db.connect() as conn:
            slot = conn.execute(
                "SELECT * FROM track_provider_map WHERE status='needs_review'"
            ).fetchone()
            assert slot["id"] == result["provisional_slot"]["id"]
            assert slot["match_tier"] == "unmatched"
    else:
        clear_provider_fallback(db, "a", "apple")
        set_provider_fallback(db, "a", "apple", "b")
        assert ("a", "apple", "b") in pointers(db)


@pytest.mark.parametrize("protected", ["another_review", "library_item"])
def test_link_lookup_preserves_claimed_provisional_map(db, protected):
    rid = lookup_review(db)
    with db.transaction() as conn:
        if protected == "another_review":
            conn.execute("""
                INSERT INTO review_queue(review_id,source_provider,target_provider,canonical_id,
                    source_track_json,candidates_json,reason)
                SELECT 'other',source_provider,target_provider,canonical_id,
                    source_track_json,candidates_json,reason FROM review_queue
            """)
        else:
            conn.execute(
                "UPDATE track_provider_map SET library_item_id='i.1' WHERE status='needs_review'"
            )
    result = decide(db, rid, target="b")
    assert result["provisional_slot"] is None
    assert ("a", "apple", "b") not in pointers(db)
    with db.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM track_provider_map WHERE status='needs_review'"
        ).fetchone()


def test_audit_offers_link_between_established_releases(settings):
    tier, providers = ("manual", ("all", "all"))
    db = init_db(settings.db_path)
    dumps = {}
    with db.transaction() as conn:
        for cid, service in zip(("first", "second"), providers, strict=True):
            conn.execute("INSERT INTO tracks(canonical_id) VALUES(?)", (cid,))
            conn.execute("INSERT INTO likes(canonical_id) VALUES(?)", (cid,))
            for provider in ("spotify", "apple", "ytm") if service == "all" else (service,):
                track = RemoteTrack(
                    provider=provider,
                    catalog_id=f"{cid}-{provider}",
                    title="Song",
                    artist="Singer",
                    album=cid,
                    duration_ms=180000,
                    isrc="USABC1234567",
                )
                dumps.setdefault(provider, ProviderDump(provider=provider)).liked_tracks.append(
                    track
                )
                conn.execute(
                    """
                    INSERT INTO track_provider_map(canonical_id,provider,catalog_id,match_tier)
                    VALUES(?,?,?,?)
                """,
                    (cid, provider, track.catalog_id, tier),
                )
        conn.execute("""INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json)
                        VALUES('spotify','live:likes','old','[]')""")
    apply_dumps(db, dumps)
    (review,) = list_reviews(db)["reviews"]
    assert review["reason"] == "duplicate_recording"
    assert {review["canonical_id"], review["candidates"][0]["canonical_id"]} == {"first", "second"}
    decide(db, review["review_id"], target=review["candidates"][0]["canonical_id"])
    apply_dumps(db, dumps)
    assert list_reviews(db)["total"] == 0


def test_sibling_exclusion_blocks_new_exact_identity(db):
    link_canonical_aliases(db, "a", "b")
    rid = lookup_review(db, "999", album="Single")
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", "video", "apple", "999", utcnow())
    with pytest.raises(ReviewConflict, match="linked release"):
        decide(db, rid, "merge", target_provider="apple", target_catalog_id="999")
    assert pending_review(db, rid)


def test_catalog_lookup_obeys_sibling_exclusion_without_borrowing_metadata(db):
    link_canonical_aliases(db, "a", "b")
    candidate = RemoteTrack(
        provider="apple",
        catalog_id="999",
        title="Song",
        artist="Singer",
        album="Single",
        duration_ms=180000,
    )
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", "video", "apple", "999", utcnow())
        for candidates in (None, [candidate]):
            row = dict(
                canonical_id="a", artist="Singer", title="Song", album="Single", duration_ms=180000
            )
            _refresh_evidence(conn, [row], candidates=candidates)
            assert row["identities"] == [("spotify", "s")]
            assert _catalog_decision(row, [candidate], "strict_meta")[0] == "unavailable"


def test_keep_separate_requires_unlink(db):
    rid = lookup_review(db)
    link_canonical_aliases(db, "a", "b")
    with pytest.raises(ReviewConflict, match="Unlink"):
        decide(db, rid, "keep_separate")
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM manual_exclusions").fetchone()
    unlink_canonical_alias(db, "a")
    decide(db, rid, "keep_separate")


def test_conflicted_group_suppresses_fill_ins_only_for_affected_group(db):
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "c", "d")
    with db.transaction() as conn:
        insert_exclusion(conn, "spotify", "s", "ytm", "video", utcnow())
        groups = hydrate_recording_groups(conn, ["a", "b", "d"])
        assert not groups["a"]["fallbacks"]["apple"]["active"]
        assert not groups["b"]["used_as_fallback_by"]
        assert not groups["a"]["fillable_providers"]
        assert groups["d"]["fallbacks"]["apple"]["active"]


def test_active_exact_binding_retires_outgoing_pointer(db):
    link_canonical_aliases(db, "a", "b")
    rid = lookup_review(db, "999", album="Single")
    decide(db, rid, "merge", target_provider="apple", target_catalog_id="999")
    assert pointers(db) == {("b", "spotify", "a")}
    with db.connect() as conn:
        assert get_track_recording_group(conn, "a")["revision"] == 2
        history = conn.execute("SELECT * FROM recording_group_history ORDER BY id DESC").fetchone()
        assert history["action"] == "clear_fallback"
        assert len(json.loads(history["before_json"])["fallbacks"]) == 2
        assert len(json.loads(history["after_json"])["fallbacks"]) == 1
        assert not get_track_recording_group(conn, "b")["used_as_fallback_by"]


def test_split_retires_incoming_pointer_before_new_fill(db):
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "b", "c")
    rid = enqueue_audit_review(db, reason="binding_conflict", canonical_id="b", note="Split this")
    decide(db, rid, "split_provider", split_provider="apple")
    assert ("a", "apple", "b") not in pointers(db)
    with db.connect() as conn:
        group = get_track_recording_group(conn, "b")
        assert group["revision"] == 3
        assert not group["used_as_fallback_by"]
        assert (
            conn.execute("SELECT action FROM recording_group_history ORDER BY id DESC").fetchone()[
                0
            ]
            == "clear_fallback"
        )
    set_provider_fallback(db, "b", "apple", "c")
    assert ("a", "apple", "b") not in pointers(db)


def test_undo_link_rejects_independently_undone_exclusion(db):
    previous = pair(db)
    decide(db, previous, "keep_separate")
    rid = pair(db, reason="exclusion_recheck")
    decide(db, rid, target="b", override_exclusions=True)
    undo_review(db, previous)
    with pytest.raises(ReviewConflict, match="support changed"):
        undo_review(db, rid)
    assert pending_review(db, previous)
    with db.connect() as conn:
        assert get_track_recording_group(conn, "a")
        assert not conn.execute("SELECT 1 FROM manual_exclusions").fetchone()
        assert not conn.execute("SELECT 1 FROM manual_exclusion_reviews").fetchone()


def test_alias_api_missing_tracks_and_unlinked_tracks(client):
    seed(client.app.state.db)
    for path in ("/api/tracks/missing/alias-links", "/api/tracks/missing/fallbacks/apple"):
        assert client.delete(path).status_code == 404
    for source, target in [("missing", "a"), ("a", "missing")]:
        assert (
            client.post(
                f"/api/tracks/{source}/alias-links", json={"target_canonical_id": target}
            ).status_code
            == 404
        )
        assert (
            client.put(
                f"/api/tracks/{source}/fallbacks/apple", json={"via_canonical_id": target}
            ).status_code
            == 404
        )
    assert client.delete("/api/tracks/a/alias-links").status_code == 400
    assert client.delete("/api/tracks/a/fallbacks/apple").status_code == 409


def test_alias_api_rejects_stale_library_edits(client):
    db = seed(client.app.state.db)
    group = link_canonical_aliases(db, "a", "b")
    url = "/api/tracks/a"
    stale = {"expected_group_revision": 0}
    assert (
        client.post(
            url + "/alias-links", json={"target_canonical_id": "c", "expected_group_revisions": {}}
        ).status_code
        == 409
    )
    assert (
        client.put(url + "/fallbacks/apple", json={"via_canonical_id": "b", **stale}).status_code
        == 409
    )
    for path in ["/fallbacks/apple", "/alias-links"]:
        assert client.delete(url + path, params=stale).status_code == 409
    assert ("a", "apple", "b") in pointers(db)
    assert (
        client.post(
            url + "/alias-links",
            json={"target_canonical_id": "c", "expected_group_revisions": {group["group_id"]: 1}},
        ).status_code
        == 200
    )
    assert (
        client.delete(url + "/fallbacks/apple", params={"expected_group_revision": 2}).status_code
        == 200
    )
    assert (
        client.put(
            url + "/fallbacks/apple", json={"via_canonical_id": "b", "expected_group_revision": 3}
        ).status_code
        == 200
    )
    assert (
        client.delete(url + "/alias-links", params={"expected_group_revision": 4}).status_code
        == 200
    )


def test_metadata_repackage_offers_actionable_link(settings):
    provider, album, clock = ("ytm", "Song - Single", 181000)
    db = init_db(settings.db_path)
    source = RemoteTrack(
        provider="spotify",
        catalog_id="s",
        title="Song",
        artist="Singer",
        album="Compilation",
        duration_ms=180001,
    )
    candidate = source.model_copy(
        update=dict(provider=provider, catalog_id="2", album=album, duration_ms=clock)
    )
    dumps = {
        t.provider: ProviderDump(provider=t.provider, liked_tracks=[t]) for t in (source, candidate)
    }
    apply_dumps(db, dumps)
    (review,) = list_reviews(db)["reviews"]
    assert review["reason"] == "duplicate_recording"
    target = review["candidates"][0]["canonical_id"]
    assert target and target != review["canonical_id"]
    decide(db, review["review_id"], target=target)
    apply_dumps(db, dumps)
    assert not list_reviews(db)["reviews"]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 2


@pytest.mark.parametrize("excluded", [True, False])
def test_audit_exact_assignment_obeys_sibling_and_reconciles_pointer(db, excluded):
    link_canonical_aliases(db, "a", "b")
    s = RemoteTrack(
        provider="spotify",
        catalog_id="s",
        artist="Singer",
        title="Song",
        album="Single",
        isrc="USABC1234567",
        duration_ms=180000,
    )
    apple = s.model_copy(update=dict(provider="apple", catalog_id="999"))
    if excluded:
        with db.transaction() as conn:
            insert_exclusion(conn, "ytm", "video", "apple", "999", utcnow())
    apply_dumps(
        db, {t.provider: ProviderDump(provider=t.provider, liked_tracks=[t]) for t in (s, apple)}
    )
    with db.connect() as conn:
        owner = conn.execute(
            "SELECT canonical_id FROM track_provider_map WHERE catalog_id='999'"
        ).fetchone()[0]
        assert (owner != "a") == excluded
        assert (("a", "apple", "b") in pointers(db)) == excluded
        assert get_track_recording_group(conn, "a")["revision"] == (1 if excluded else 2)


def test_link_preview_optimistic_lock_covers_new_indirect_exclusion(db):
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "c", "d")
    rid = pair(db, "b", "c")
    before = pending_review(db, rid)
    assert not before["candidates"][0]["link_exclusion_blocked"]
    with db.transaction() as conn:
        insert_exclusion(conn, "spotify", "s", "ytm", "d-video", utcnow())
    with pytest.raises(ReviewConflict, match="changed"):
        resolve_review(
            db,
            rid,
            "link_alias",
            "c",
            override_exclusions=True,
            expected_choice_revision=before["choice_revision"],
        )
    assert pending_review(db, rid)["candidates"][0]["link_exclusion_blocked"]


def test_incoming_excluded_pair_cannot_join_two_siblings_in_one_pass(settings):
    incremental = True
    from music_brain.sync.live_plan import index_fresh_tracks

    db = init_db(settings.db_path)
    songs = [
        RemoteTrack(
            provider="spotify",
            catalog_id="s" + album,
            artist="Singer",
            title="Song",
            album=album,
            isrc="USABC1234567",
            duration_ms=180000,
        )
        for album in ("A", "B")
    ]
    dumps = {"spotify": ProviderDump(provider="spotify", liked_tracks=songs)}
    apply_dumps(db, dumps)
    with db.transaction() as conn:
        ids = [r[0] for r in conn.execute("SELECT canonical_id FROM tracks")]
        link_canonical_aliases(conn, *ids)
        insert_exclusion(conn, "apple", "aA", "apple", "aB", utcnow())
    new = [t.model_copy(update=dict(provider="apple", catalog_id="a" + t.album)) for t in songs]
    if incremental:
        with db.transaction() as conn:
            index_fresh_tracks(conn, {"apple": {"likes": new}})
    else:
        dumps["apple"] = ProviderDump(provider="apple", liked_tracks=new)
        apply_dumps(db, dumps)
    with db.connect() as conn:
        assignments = dict(conn.execute("SELECT catalog_id, canonical_id FROM track_provider_map"))
        assert assignments["aA"] == assignments["sA"]
        assert assignments["aB"] not in ids
        assert "apple" not in get_track_recording_group(conn, assignments["sA"])["fallbacks"]


def test_lookup_link_with_concurrent_duplicate_retires_slot_as_unmatched_and_undoes(db):
    dup_rid = pair(db, "a", "b")
    assert dup_rid is not None
    lookup_review(db)
    with db.connect() as conn:
        lookup_rid = conn.execute(
            "SELECT review_id FROM review_queue WHERE status='pending' AND reason='album'"
        ).fetchone()[0]
    assert lookup_rid != dup_rid
    decide(db, lookup_rid, target="b")
    with db.connect() as conn:
        slot = conn.execute(
            "SELECT status, match_tier, catalog_id FROM track_provider_map "
            "WHERE canonical_id='a' AND provider='apple'"
        ).fetchone()
        assert dict(slot) == {
            "status": "unavailable",
            "match_tier": "unmatched",
            "catalog_id": None,
        }
        dup = conn.execute(
            "SELECT status FROM review_queue WHERE review_id=?", (dup_rid,)
        ).fetchone()
        assert dup["status"] == "resolved"
    assert ("a", "apple", "b") in pointers(db)
    undo_review(db, lookup_rid)
    with db.connect() as conn:
        slot = conn.execute(
            "SELECT status, match_tier FROM track_provider_map "
            "WHERE canonical_id='a' AND provider='apple'"
        ).fetchone()
        assert dict(slot) == {"status": "needs_review", "match_tier": "unmatched"}


def test_anchored_metadata_only_cross_release_pair_surfaces_duplicate_review(settings):
    db = init_db(settings.db_path)
    source = RemoteTrack(
        provider="spotify",
        catalog_id="s",
        title="Song",
        artist="Singer",
        album="Compilation",
        duration_ms=180001,
    )
    candidate = source.model_copy(
        update=dict(provider="apple", catalog_id="2", album="Another - EP", duration_ms=180002)
    )
    dumps = {
        t.provider: ProviderDump(provider=t.provider, liked_tracks=[t]) for t in (source, candidate)
    }
    apply_dumps(db, dumps)
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
        conn.execute("DELETE FROM review_queue")
    apply_dumps(db, dumps)
    reviews = list_reviews(db)["reviews"]
    assert len(reviews) == 1
    assert reviews[0]["reason"] == "duplicate_recording"


def test_stale_group_id_rejects_edits_after_group_replacement(client):
    db = seed(client.app.state.db)
    first = link_canonical_aliases(db, "a", "b")
    unlink_canonical_alias(db, "a")
    second = link_canonical_aliases(db, "a", "c")
    assert first["group_id"] != second["group_id"]
    assert first["group_revision"] == second["group_revision"] == 1
    stale_params = {"expected_group_id": first["group_id"], "expected_group_revision": 1}
    assert (
        client.delete("/api/tracks/a/alias-links", params=stale_params).status_code == 409
    )
    assert (
        client.put(
            "/api/tracks/a/fallbacks/apple",
            json={"via_canonical_id": "c", **stale_params},
        ).status_code
        == 409
    )
    assert (
        client.delete("/api/tracks/a/fallbacks/apple", params=stale_params).status_code == 409
    )
    with db.connect() as conn:
        assert get_track_recording_group(conn, "a")["group_id"] == second["group_id"]


def test_populated_v22_to_v23(tmp_path, monkeypatch):
    db = Database(tmp_path / "populated.db")
    migrations = [m for m in database.load_migrations() if m[0] <= 22]
    with db.connect() as conn, monkeypatch.context() as patch:
        patch.setattr(database, "load_migrations", lambda: migrations)
        database.apply_migrations(conn)
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 22
    seed(db)
    group = link_canonical_aliases(db, "a", "b")
    with db.transaction() as conn:
        conn.executemany(
            """INSERT INTO like_fallback_claims
               (provider,scope,physical_catalog_id,binding_canonical_id,logical_canonical_id,
                representation,group_id,group_revision)
               VALUES ('apple','likes','123','b',?,?,?,?)""",
            [
                ("a", "recording_fallback", group["group_id"], group["group_revision"]),
                ("b", "exact", None, None),
            ],
        )
        conn.execute(
            """INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json)
               VALUES('apple','likes','empty','[]'),('apple','live:likes','shared',?)""",
            (json.dumps([dict(canonical_id=cid, catalog_id="123") for cid in "ab"]),),
        )
        tables = ("recording_groups", "recording_group_members", "track_provider_fallbacks",
                  "like_fallback_claims", "sync_snapshots")

        def contents(conn):
            return {
                table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in tables
            }

        before = contents(conn)
        assert all(before.values())
    with db.connect() as conn:
        database.apply_migrations(conn)
        database.apply_migrations(conn)
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 35
        assert contents(conn) == before
        assert [tuple(r) for r in conn.execute(
            "SELECT provider,scope,physical_catalog_id FROM shared_like_absences"
        )] == [("apple", "likes", "123")]
        assert not conn.execute("SELECT * FROM shared_like_resolutions").fetchall()
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_lookup_confirms_only_the_exact_linked_fill_in_and_undo(db):
    existing, research = (False, False)
    rid = lookup_review(db, "999" if research else "123")
    with db.transaction() as conn:
        if research:
            conn.execute(
                "UPDATE review_queue SET research_json=? WHERE review_id=?",
                (json.dumps({"candidate": {"provider": "apple", "catalog_id": "123"}}), rid),
            )
    link = link_canonical_aliases(db, "a", "b")
    before = pointers(db)
    assert (("a", "apple", "b") in before) is existing
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET status='needs_review' "
            "WHERE canonical_id='a' AND provider='apple'"
        )
    row = pending_review(db, rid)
    candidate = row["research"]["candidate"] if research else row["candidates"][0]
    assert candidate["link_fallback"] == ("confirm" if existing else "set")
    assert not candidate.get("comparison_reason")
    result = decide(db, rid, target="b", target_provider="apple", target_catalog_id="123")
    assert result["confirmed_existing_link"] and result["group_id"] == link["group_id"]
    assert bool(result["fallback_history_id"]) is not existing
    assert result["provisional_slot"]["id"]
    assert pointers(db) == before | {("a", "apple", "b")}
    with db.connect() as conn:
        assert get_track_recording_group(conn, "a")["fallbacks"]["apple"]["active"]
        saved = conn.execute(
            "SELECT resolution_json FROM review_queue WHERE review_id=?", (rid,)
        ).fetchone()
        assert json.loads(saved[0])["target_catalog_id"] == "123"
    undo_review(db, rid)
    assert pending_review(db, rid)
    assert pointers(db) == before
    with db.connect() as conn:
        assert get_track_recording_group(conn, "a")["group_id"] == link["group_id"]
        slot = conn.execute(
            "SELECT status,catalog_id FROM track_provider_map "
            "WHERE canonical_id='a' AND provider='apple'"
        ).fetchone()
        assert tuple(slot) == ("needs_review", "999" if research else None)


@pytest.mark.parametrize("case", ['exclusion', 'hold', 'alias'])
def test_lookup_link_confirmation_rejects_conflicts_in_preview_and_resolution(db, case):
    rid = lookup_review(db)
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "a", "c")
    with db.transaction() as conn:
        if case == "exclusion":
            insert_exclusion(conn, "apple", "456", "ytm", "video", utcnow())
        elif case == "hold":
            conn.execute(
                "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
                "VALUES('apple','likes-catalog-holds','h',?)",
                (json.dumps({"entries": {"123": {"blocking": True}}}),),
            )
        elif case == "alias":
            conn.execute("UPDATE track_provider_map SET catalog_id='other' WHERE catalog_id='123'")
            conn.execute(
                "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
                "VALUES ('b','apple','123')"
            )
    before = pointers(db)
    choice = pending_review(db, rid)["candidates"][0]
    assert not choice.get("link_fallback")
    assert choice.get("comparison_reason")
    with pytest.raises(ReviewConflict):
        decide(db, rid, target="b", override_exclusions=case == "exclusion")
    assert pointers(db) == before
    assert pending_review(db, rid)


def test_confirm_existing_link_preserves_later_changes_and_never_consumes_other_reviews(db):
    rid = lookup_review(db)
    link_canonical_aliases(db, "a", "b")
    link_canonical_aliases(db, "a", "c")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason)
            SELECT 'other',canonical_id,source_provider,target_provider,source_track_json,
                candidates_json,'duplicate_recording' FROM review_queue WHERE review_id=?
        """,
            (rid,),
        )
    with pytest.raises(ReviewConflict):
        decide(db, rid, target="b", target_provider="apple", target_catalog_id="456")
    result = decide(db, rid, target="b")
    assert not result.get("changed_review_ids")
    assert pending_review(db, "other")
    set_provider_fallback(db, "a", "apple", "c")
    before = pointers(db)
    with pytest.raises(ReviewConflict):
        undo_review(db, rid)
    assert pointers(db) == before
    assert ("a", "apple", "c") in before


@pytest.mark.parametrize("absent", [True, False])
def test_confirm_link_without_a_provisional_slot_leaves_bindings_intact(db, absent):
    rid = lookup_review(db)
    with db.transaction() as conn:
        if absent:
            conn.execute(
                "DELETE FROM track_provider_map WHERE canonical_id='a' AND provider='apple'"
            )
        else:
            conn.execute(
                "UPDATE track_provider_map SET status='unavailable' "
                "WHERE canonical_id='a' AND provider='apple'"
            )
    link_canonical_aliases(db, "a", "b")
    before = protected(db), pointers(db)
    result = decide(db, rid, target="b")
    assert result["confirmed_existing_link"] and result["provisional_slot"] is None
    undo_review(db, rid)
    assert pending_review(db, rid)
    assert (protected(db), pointers(db)) == before


def test_confirming_a_new_fill_in_invalidates_its_original_undo(db):
    first = lookup_review(db)
    link_canonical_aliases(db, "a", "b")
    assert decide(db, first, target="b")["fallback_history_id"]
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason)
            SELECT 'second',canonical_id,source_provider,target_provider,source_track_json,
                candidates_json,reason FROM review_queue WHERE review_id=?
            """, (first,),
        )
    assert not decide(db, "second", target="b")["fallback_history_id"]
    with pytest.raises(ReviewConflict):
        undo_review(db, first)
    undo_review(db, "second")
    assert ("a", "apple", "b") in pointers(db)


def test_confirming_a_link_rejects_nested_private_metadata_on_either_side(db):
    cid = "b"
    rid = lookup_review(db)
    link_canonical_aliases(db, "a", "b")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id=? AND status='active'",
            (json.dumps({"raw_metadata": {"videoType": "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"}}),
             cid),
        )
    assert not pending_review(db, rid)["candidates"][0].get("link_fallback")
    with pytest.raises(ReviewConflict):
        decide(db, rid, target="b")
