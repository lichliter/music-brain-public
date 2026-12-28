"""Private shelf inventory against synthetic databases only."""

import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest

from music_brain.db import init_db
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.ingest.snapshots import _catalog_hash
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.queries import search_tracks
from music_brain.matching.reviews import merge_tracks
from music_brain.matching.uploads import (
    private_video_owners,
    restricted_video_owners,
)
from music_brain.matching.ytm_upload_inventory import Upload, apply, plan
from music_brain.playlist_sync.identity import Identity
from music_brain.sync import catalog_lookup
from music_brain.sync.live_plan import index_fresh_tracks

SONG = Upload("v0000000001", "Café (Live)", "Straße", "Set II (Deluxe)", 200000)
BLANK = Upload("-000000000_", "Personal tape", duration_ms=180000)
OWNER = {SONG.video: "apple-owner"}
APPLE = dict(canonical_id="apple-owner", catalog_id="12345678", library_item_id="i.asset")


@pytest.fixture
def db(tmp_path):
    return init_db(tmp_path / "synthetic.db")


def _contents(conn, *, omit=()):
    tables = conn.execute("""
        SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'
    """)
    return {
        t: [dict(row) for row in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid')]
        for (t,) in tables
        if t not in omit
    }


def _apple(conn):
    conn.execute("""
        INSERT INTO tracks(canonical_id,display_artist,display_title,display_album,duration_ms,
                           isrc,norm_title,artwork_url,source_type)
        VALUES ('apple-owner','STRASSE','Café (Live)','Set II (Deluxe)',202000,
                'USABC1234567','saved','https://is1-ssl.mzstatic.com/art','upload')
    """)
    raw = dict(
        APPLE,
        source_type="upload",
        apple_cloud_status="Purchased",
        provider="apple",
        title="CAFE\u0301 (LIVE)",
        artist="Straße",
        album=SONG.album,
        duration_ms=201000,
        tags=["live"],
        isrc="USABC1234567",
        explicit=False,
    )
    conn.execute(
        """
        INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,raw_json)
        VALUES ('apple-owner','apple','12345678','i.asset',?)
    """,
        (json.dumps(raw),),
    )


def _ytm(conn, *, alias=False, tier="manual"):
    # Richer owner labels, saved occurrences and even a Like don't authorize
    # changing anything beyond the exact physical video's private marker.
    conn.execute("""
        INSERT INTO tracks(canonical_id,display_title,display_artist,display_album,duration_ms)
        VALUES ('mixed','A richer label','Artist','Album',179800)
    """)
    conn.execute("INSERT INTO likes(canonical_id) VALUES('mixed')")
    conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('mix','Mix')")
    conn.execute("""
        INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES('mix','mixed',0)
    """)
    conn.execute("""
        INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id)
        VALUES('mix','ytm','youtube')
    """)
    conn.execute("""
        INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
        VALUES(1,'ytm','youtube:copy')
    """)
    raw = json.dumps(
        dict(
            canonical_id="mixed",
            provider="ytm",
            catalog_id=BLANK.video,
            library_item_id="old-handle",
            artist="",
            album="",
            title=BLANK.title,
            duration_ms=BLANK.duration_ms,
            untouched={"note": "keep"},
        )
    )
    if alias:
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id)
            VALUES('mixed','ytm','other000001')
        """)
        conn.execute(
            """
            INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,library_item_id,
                                               raw_json)
            VALUES('mixed','ytm',?,'old-handle',?)
        """,
            (BLANK.video, raw),
        )
    else:
        conn.execute(
            """
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,
                                           match_tier,raw_json)
            VALUES('mixed','ytm',?,'old-handle',?,?)
        """,
            (BLANK.video, tier, raw),
        )


def _placement(conn):
    conn.execute("""
        INSERT INTO playlists(playlist_id,name,sync_mode) VALUES('extra','Extra','ignored')
    """)
    conn.execute("""
        INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id)
        VALUES('extra','apple','apple-list')
    """)
    item = conn.execute("""
        INSERT INTO playlist_items(playlist_id,canonical_id,position,provider_item_meta_json)
        VALUES('extra','apple-owner',0,'{"provider":"apple","catalog_id":"apple-list:i.asset"}')
    """).lastrowid
    conn.execute(
        """
        INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
        VALUES(?,'apple','apple-list:i.asset')
    """,
        (item,),
    )
    return item


def _snapshot(conn, scope, entry, provider="apple"):
    conn.execute(
        """
        INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json)
        VALUES(?,?,'synthetic',?)
    """,
        (provider, scope, json.dumps([entry])),
    )


def _hold(conn, row, *, owners=None):
    before = _contents(conn)
    report = plan(conn, [row], apple_owners=owners)
    (decision,) = report.decisions
    assert decision.action == "hold" and decision.reasons
    assert report.counts["hold"] == 1
    with pytest.raises(ValueError, match="holds"):
        apply(conn, [row], apple_owners=owners, expected_digest=report.digest)
    assert conn.in_transaction and _contents(conn) == before
    return decision.reasons


def _copy(provider, catalog, row=SONG, *, labeled=True):
    return RemoteTrack(
        provider=provider,
        catalog_id=catalog,
        library_item_id=catalog if provider == "apple" else "set-" + catalog,
        artist=row.artist,
        title=row.title,
        album=row.album,
        duration_ms=row.duration_ms,
        raw_metadata={"source_type": "upload"} if labeled else {},
    )


def _playlist(*tracks):
    provider = tracks[0].provider
    return ProviderDump(
        provider=provider,
        playlists=[
            RemotePlaylist(
                provider=provider,
                provider_playlist_id=provider + "-personal",
                name=provider + " list",
                is_owner=True,
                tracks=list(tracks),
            )
        ],
    )


@pytest.mark.parametrize("first_read", ["fresh", "ytm"])
def test_inventory_owner_stays_separate_across_fresh_reads_and_audits(db, first_read):
    apple = _copy("apple", "i.private")
    ytm = _copy("ytm", SONG.video)
    both = {"apple": _playlist(apple), "ytm": _playlist(ytm)}
    with db.transaction(immediate=True) as conn:
        report = plan(conn, [SONG])
        cid = report.decisions[0].canonical_id
        apply(conn, [SONG], expected_digest=report.digest)
        original = dict(conn.execute("SELECT * FROM track_provider_map").fetchone())
        if first_read == "fresh":
            owners = index_fresh_tracks(conn, {"apple": {"likes": [apple]}}, routine=True)
            assert owners["apple", apple.catalog_id] != cid
            assert not conn.execute(
                "SELECT 1 FROM likes UNION ALL SELECT 1 FROM playlist_items"
            ).fetchone()
    if first_read == "ytm":
        apply_dumps(db, {"ytm": both["ytm"]})
        with db.connect() as conn:
            assert dict(conn.execute("SELECT * FROM track_provider_map").fetchone()) == original
    for _ in range(2):
        apply_dumps(db, both)
        with db.transaction() as conn:
            owners = index_fresh_tracks(
                conn,
                {"apple": {"playlist:a": [apple]}, "ytm": {"playlist:y": [ytm]}},
                routine=True,
            )
            apple_id = owners["apple", apple.catalog_id]
            assert owners["ytm", SONG.video] == cid != apple_id
            occurrences = conn.execute("""
                SELECT m.provider,i.canonical_id FROM playlist_items i
                JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
                WHERE i.deleted_at IS NULL
                ORDER BY m.provider
            """)
            assert list(map(tuple, occurrences)) == [("apple", apple_id), ("ytm", cid)]
            assert not conn.execute(
                "SELECT 1 FROM likes UNION ALL SELECT 1 FROM review_queue"
            ).fetchone()
            (slot,) = conn.execute("SELECT * FROM track_provider_map WHERE canonical_id=?", (cid,))
            assert dict(slot) == original
            assert plan(conn, [SONG]).counts["existing"] == 1
            assert restricted_video_owners(conn) == {SONG.video: cid}
            identity = Identity(conn)
            for provider in ("apple", "spotify"):
                assert identity.target(provider, [cid]) is None
        apply_dumps(db, {"ytm": _playlist(_copy("ytm", SONG.video, labeled=False))})


def test_two_identical_shelf_videos_cannot_contribute_a_pair_or_lose_their_origins(db):
    second = replace(SONG, video="v0000000002")
    with db.transaction(immediate=True) as conn:
        report = plan(conn, [SONG, second])
        apply(conn, [SONG, second], expected_digest=report.digest)
        original = private_video_owners(conn)
        assert len(set(original.values())) == 2
    # A subsequent playlist read may see just one of the two identical copies.
    for videos in ([SONG, second], [second], [SONG]):
        apply_dumps(db, {"ytm": _playlist(*(_copy("ytm", v.video) for v in videos))})
        with db.transaction() as conn:
            assert restricted_video_owners(conn) == original
            assert private_video_owners(conn) == original
            apple = _copy("apple", "i." + videos[0].video)
            owners = index_fresh_tracks(conn, {"apple": {"playlist:a": [apple]}}, routine=True)
            assert owners["apple", apple.catalog_id] not in original.values()


def test_separate_upload_owners_can_still_be_merged_explicitly(db):
    apple = _copy("apple", "i.private")
    with db.transaction(immediate=True) as conn:
        report = plan(conn, [SONG])
        apply(conn, [SONG], expected_digest=report.digest)
        cid = report.decisions[0].canonical_id
        owners = index_fresh_tracks(conn, {"apple": {"playlist:a": [apple]}}, routine=True)
        apple_id = owners["apple", apple.catalog_id]
        assert apple_id != cid
    merge_tracks(db, apple_id, cid)
    apply_dumps(db, {"ytm": _playlist(_copy("ytm", SONG.video)), "apple": _playlist(apple)})
    with db.connect() as conn:
        assert dict(conn.execute("SELECT provider,canonical_id FROM track_provider_map")) == {
            "ytm": cid,
            "apple": cid,
        }
        assert private_video_owners(conn) == {SONG.video: cid}


@pytest.mark.parametrize("inventory", [True, False])
def test_only_standalone_inventory_is_excluded_from_lookup(
    db, monkeypatch, inventory
):
    monkeypatch.setattr("music_brain.ingest.apple.load_apple_upload_ids", frozenset)
    monkeypatch.setattr(catalog_lookup, "load_apple_upload_ids", frozenset)
    if inventory:
        with db.transaction(immediate=True) as conn:
            report = plan(conn, [SONG])
            apply(conn, [SONG], expected_digest=report.digest)
    apply_dumps(db, {"ytm": _playlist(_copy("ytm", SONG.video))})
    with db.connect() as conn:
        cid = private_video_owners(conn)[SONG.video]
        work = catalog_lookup.lookup_work(conn, ["spotify"], "owned_playlists", True)
        assert [s["canonical_id"] for s in work["spotify"]] == ([] if inventory else [cid])
        assert catalog_lookup._lookup_slot_free(conn, cid, "spotify") is not inventory


def test_independent_searchable_inventory_preserves_identity_and_omissions(db):
    same_song = replace(SONG, video="v0000000002")
    rows = [SONG, same_song, replace(BLANK, duration_ms=None)]
    with db.transaction() as conn:
        _apple(conn)
    with db.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        before = _contents(conn)
        report = plan(conn, iter(rows))
        assert report == plan(conn, reversed(rows))
        assert not conn.in_transaction and not conn.total_changes
        assert report.counts == dict(
            rows=3, create=3, existing=0, bind_apple=0, mark_private=0, hold=0
        )
        assert [d.video for d in report.decisions] == sorted(r.video for r in rows)
    with db.transaction(immediate=True) as conn:
        assert apply(conn, reversed(rows), expected_digest=report.digest) == report.counts
        assert conn.in_transaction
        saved = _contents(conn)
        for table in saved.keys() - {"tracks", "track_provider_map"}:
            assert saved[table] == before[table]
        assert saved["tracks"][:1] == before["tracks"]
        assert saved["track_provider_map"][:1] == before["track_provider_map"]
        assert len(saved["tracks"]) == len(saved["track_provider_map"]) == 4
        assert len(private_video_owners(conn)) == 3
        for slot in saved["track_provider_map"][1:]:
            video = slot["catalog_id"]
            cid = "trk_" + hashlib.sha256(f"ytm:{video}".encode()).hexdigest()[:20]
            assert slot["canonical_id"] == cid and slot["provider"] == "ytm"
            assert slot["library_item_id"] is None and slot["status"] == "active"
            assert slot["match_tier"] == "manual"
            raw = json.loads(slot["raw_json"])
            assert raw["canonical_id"] == cid and raw["provider"] == "ytm"
            assert raw["catalog_id"] == raw["videoId"] == video
            assert raw["origin"] == "ytm_upload_inventory" and raw["source_type"] == "upload"
            assert raw["library_item_id"] is None and {"entityId", "setVideoId"}.isdisjoint(raw)
            if video != BLANK.video:
                assert raw["tags"] == ["live"]
        for subset in (rows, rows[:1], []):
            repeat = plan(conn, subset)
            assert repeat.counts["existing"] == len(subset)
            changes = conn.total_changes
            assert apply(conn, subset, expected_digest=repeat.digest) == repeat.counts
            assert conn.total_changes == changes and _contents(conn) == saved

    assert search_tracks(db, q="café", provider="ytm")["total"] == 2
    assert search_tracks(db, liked_only=True)["total"] == 0
    (blank,) = search_tracks(db, q="tape", provider="ytm")["tracks"]
    assert blank["source_type"] == "upload" and blank["duration_ms"] is None
    assert blank["artist"] == blank["album"] == "" and not blank["liked"]
    (primary,) = blank["providers"]
    assert primary["catalog_id"] == BLANK.video and primary["library_item_id"] is None
    assert blank["has_ytm_upload"] and primary["is_ytm_upload"]
    assert primary["provider_url"] == f"https://music.youtube.com/watch?v={BLANK.video}"
    assert search_tracks(db, ytm_uploads_only=True)["total"] == 3
    apply_dumps(db, {"ytm": ProviderDump(provider="ytm")})
    with db.connect() as conn:
        assert plan(conn, rows).counts["existing"] == len(rows)
        assert _contents(conn)["tracks"] == saved["tracks"]


def test_selected_apple_owner_ignored_extra_and_empty_ytm_audit(db):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        item = _placement(conn)
        _snapshot(conn, "apple_library", APPLE)
        _snapshot(conn, "playlist:extra", dict(APPLE, item_id=item))
        before = _contents(conn)
        report = plan(conn, [SONG], apple_owners=OWNER)
        (decision,) = report.decisions
        assert decision.action == "bind_apple" and decision.canonical_id == "apple-owner"
        assert plan(conn, [SONG]).decisions[0].action == "create"
        assert (
            apply(conn, [SONG], apple_owners=OWNER, expected_digest=report.digest) == report.counts
        )
        after = _contents(conn)
        added = after["track_provider_map"].pop()
        assert after == before and added["canonical_id"] == "apple-owner"
        assert added["library_item_id"] is None and added["match_tier"] == "manual"
        assert private_video_owners(conn) == {SONG.video: "apple-owner"}
        repeat = plan(conn, [SONG], apple_owners=OWNER)
        assert repeat.counts["existing"] == 1
        changes = conn.total_changes
        apply(conn, [SONG], apple_owners=OWNER, expected_digest=repeat.digest)
        assert conn.total_changes == changes
    for dump in (ProviderDump(provider="ytm"), _playlist(_copy("ytm", SONG.video, labeled=False))):
        apply_dumps(db, {"ytm": dump})
        with db.connect() as conn:
            assert private_video_owners(conn) == {SONG.video: "apple-owner"}
            assert _contents(conn)["tracks"] == before["tracks"]
            assert _contents(conn)["track_provider_map"] == [*before["track_provider_map"], added]
            assert Identity(conn).owners["apple", APPLE["catalog_id"]] == "apple-owner"
    (mixed,) = search_tracks(db, provider="ytm", overlap="two_services")["tracks"]
    assert mixed["source_type"] == "upload" and mixed["artist"] == "STRASSE"
    assert [p["provider"] for p in mixed["providers"]] == ["apple", "ytm"]
    assert mixed["has_ytm_upload"] and mixed["providers"][1]["is_ytm_upload"]


@pytest.mark.parametrize("alias,tier", [(True, "manual"), (False, "manual")])
def test_exact_existing_copy_only_gains_a_private_veto(db, alias, tier):
    with db.transaction(immediate=True) as conn:
        _ytm(conn, alias=alias, tier=tier)
        _snapshot(conn, "live:likes", dict(canonical_id="mixed", catalog_id=BLANK.video), "ytm")
        before = _contents(conn)
        report = plan(conn, [BLANK])
        assert report.counts["mark_private"] == 1
        apply(conn, [BLANK], expected_digest=report.digest)
        assert private_video_owners(conn) == {BLANK.video: "mixed"}
        after = _contents(conn)
        table = "track_provider_aliases" if alias else "track_provider_map"
        raw = json.loads(after[table][0].pop("raw_json"))
        assert raw.pop("source_type") == "upload"
        assert raw == json.loads(before[table][0].pop("raw_json"))
        assert before == after
        assert plan(conn, [BLANK]).counts["existing"] == 1
        if alias:
            assert Identity(conn).target("ytm", ["mixed"]) == ("other000001", "mixed")


@pytest.mark.parametrize("alias,source", [(False, "upload"), (True, "catalog")])
def test_exact_private_marker_survives_unlabeled_audits_without_hiding_public_sibling(
    db, alias, source
):
    with db.transaction(immediate=True) as conn:
        _ytm(conn, alias=alias)
        conn.execute("UPDATE tracks SET source_type=?", (source,))
        if not alias:
            conn.execute("""
                INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id)
                VALUES('mixed','ytm','other000001')
            """)
        before = _contents(conn)
        report = plan(conn, [BLANK])
        assert report.counts["mark_private"] == 1
        apply(conn, [BLANK], expected_digest=report.digest)
        table = "track_provider_aliases" if alias else "track_provider_map"
        after = _contents(conn)
        raw = json.loads(after[table][0].pop("raw_json"))
        assert raw.pop("source_type") == "upload"
        assert raw == json.loads(before[table][0].pop("raw_json"))
        assert before == after
    private = _copy("ytm", BLANK.video, BLANK, labeled=False)
    public = _copy("ytm", "other000001", labeled=False)
    for _ in range(2):
        apply_dumps(db, {"ytm": _playlist(private, public)})
        with db.transaction() as conn:
            index_fresh_tracks(conn, {"ytm": {"playlist:y": [public, private]}}, routine=True)
            assert private_video_owners(conn) == {BLANK.video: "mixed"}
            assert plan(conn, [BLANK]).counts["existing"] == 1
            if alias:
                assert Identity(conn).target("ytm", ["mixed"]) == ("other000001", "mixed")
        (mixed,) = search_tracks(db, ytm_uploads_only=True)["tracks"]
        (primary,) = mixed["providers"]
        (sibling,) = primary["aliases"]
        marked, playable = (sibling, primary) if alias else (primary, sibling)
        assert marked["is_ytm_upload"]
        assert marked["provider_url"] == f"https://music.youtube.com/watch?v={BLANK.video}"
        assert not playable.get("is_ytm_upload")
        assert playable["provider_url"] == "https://music.youtube.com/watch?v=other000001"
    apply_dumps(db, {"ytm": ProviderDump(provider="ytm")})
    with db.connect() as conn:
        assert private_video_owners(conn) == {BLANK.video: "mixed"}
        if alias:
            assert Identity(conn).target("ytm", ["mixed"]) == ("other000001", "mixed")


@pytest.mark.parametrize("source", ["upload", "catalog"])
def test_empty_audit_preserves_only_existing_active_private_video_evidence(db, source):
    with db.transaction(immediate=True) as conn:
        _ytm(conn, tier="unmatched")
        conn.execute("UPDATE tracks SET source_type=?", (source,))
        report = plan(conn, [BLANK])
        apply(conn, [BLANK], expected_digest=report.digest)
        original = dict(conn.execute("SELECT * FROM track_provider_map").fetchone())
        # The same labels do not preserve a public copy or activate a reserved ID.
        conn.execute("""
            INSERT INTO tracks(canonical_id,display_title) VALUES
                ('ordinary','Personal tape'),('reserved','Personal tape')
        """)
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status,raw_json)
            VALUES ('ordinary','ytm','other000001','active','{"title":"Personal tape"}'),
                   ('reserved','ytm','other000002','needs_review','{"source_type":"upload"}')
        """)
    for _ in range(2):
        apply_dumps(db, {"ytm": ProviderDump(provider="ytm")})
        with db.connect() as conn:
            assert private_video_owners(conn) == {BLANK.video: "mixed"}
            assert dict(conn.execute("SELECT canonical_id,status FROM track_provider_map")) == {
                "mixed": "active",
                "reserved": "needs_review",
            }
            (slot,) = conn.execute("SELECT * FROM track_provider_map WHERE canonical_id='mixed'")
            assert dict(slot) == original
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_map WHERE canonical_id='mixed'")
    apply_dumps(db, {"ytm": ProviderDump(provider="ytm")})
    with db.connect() as conn:
        assert not private_video_owners(conn)


@pytest.mark.parametrize('alias,raw', [(False, None), (True, '{"source_type":"catalog"}')])
def test_upload_owner_alone_cannot_establish_physical_privacy(db, alias, raw):
    with db.transaction(immediate=True) as conn:
        _ytm(conn, alias=alias)
        conn.execute("UPDATE tracks SET source_type='upload'")
        table = "track_provider_aliases" if alias else "track_provider_map"
        conn.execute(f"UPDATE {table} SET raw_json=?", (raw,))
        _hold(conn, BLANK)
        assert not private_video_owners(conn)


@pytest.mark.parametrize("alias", [False, True])
def test_unmarked_earlier_owner_cannot_be_rewritten(db, alias):
    with db.transaction(immediate=True) as conn:
        _ytm(conn, alias=alias)
        table = "track_provider_aliases" if alias else "track_provider_map"
        conn.execute(f"UPDATE {table} SET raw_json=json_set(raw_json,'$.canonical_id','stale')")
        assert "raw_identity" in _hold(conn, BLANK)
        conn.execute(f"UPDATE {table} SET raw_json=json_set(raw_json,'$.source_type','upload')")
        assert plan(conn, [BLANK]).counts["existing"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("duration_ms", 180001),
        ("videoId", "another0001"),
        ("raw_metadata", {"durationInMillis": 179999}),
        ("ytm_video_swap", {"pending": True}),
    ],
)
def test_existing_copy_needs_exact_noncontradictory_evidence(db, field, value):
    with db.transaction(immediate=True) as conn:
        _ytm(conn)
        conn.execute(
            "UPDATE track_provider_map SET raw_json=json_set(raw_json,?,json(?))",
            ("$." + field, json.dumps(value)),
        )
        _hold(conn, BLANK)


@pytest.mark.parametrize(
    "row",
    [
        replace(SONG, video="FEmusic_library_privately_owned_entity"),
        replace(SONG, title=" \u2002"),
        replace(SONG, title="\ud800"),
        replace(SONG, duration_ms=0),
        replace(SONG, duration_ms=2**63),
    ],
)
def test_invalid_input_cannot_enter_plan(db, row):
    with db.connect() as conn, pytest.raises(ValueError, match="typed metadata"):
        plan(conn, [row])


def test_no_duplicate_video_or_unknown_selector(db):
    with db.connect() as conn:
        with pytest.raises(ValueError, match="Duplicate"):
            plan(conn, [SONG, replace(SONG, title="other")])
        for bad in ({BLANK.video: "someone"}, {SONG.video: " "}, {SONG.video: 1}, []):
            with pytest.raises(ValueError, match="selections"):
                plan(conn, [SONG], apple_owners=bad)


def test_conflicting_and_missing_owners_are_holds_never_replacements(db):
    with db.transaction(immediate=True) as conn:
        assert "apple_owner" in _hold(conn, SONG, owners=OWNER)
        _apple(conn)
        other = replace(SONG, video=BLANK.video)
        rows = [SONG, other]
        owners = {v.video: "apple-owner" for v in rows}
        assert all(
            "duplicate_nomination" in d.reasons
            for d in plan(conn, rows, apple_owners=owners).decisions
        )
        assert "ambiguous_shelf" in plan(conn, rows, apple_owners=OWNER).decisions[1].reasons
        _ytm(conn)
        assert "already_bound" in _hold(conn, BLANK, owners={BLANK.video: "apple-owner"})
        conn.execute(
            """
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status)
            VALUES ('apple-owner','ytm',?,'needs_review')
        """,
            (BLANK.video,),
        )
        assert "multiple_video_owners" in _hold(conn, BLANK)
        conn.execute("DELETE FROM track_provider_map WHERE canonical_id='mixed'")
        assert "inactive_video" in _hold(conn, BLANK)
        conn.execute(
            """
            UPDATE track_provider_map SET catalog_id=NULL,raw_json=?
            WHERE provider='ytm'
        """,
            (json.dumps({"videoId": BLANK.video}),),
        )
        assert "reserved_video" in _hold(conn, BLANK)
        conn.execute(
            "INSERT INTO tracks(canonical_id) VALUES(?)",
            (plan(conn, [SONG]).decisions[0].canonical_id,),
        )
        assert "canonical_collision" in _hold(conn, SONG)


def test_prior_standalone_copy_never_becomes_its_own_apple_nomination(db):
    with db.transaction(immediate=True) as conn:
        report = plan(conn, [SONG])
        apply(conn, [SONG], expected_digest=report.digest)
        owner = report.decisions[0].canonical_id
        assert "already_bound" in _hold(conn, SONG, owners={SONG.video: owner})
        assert plan(conn, [SONG]).counts["existing"] == 1


@pytest.mark.parametrize(
    "field,value", [("title", "Cafe (Live)"), ("artist", "Strasse, Guest"), ("duration_ms", 199999)]
)
def test_apple_selection_requires_full_literal_labels_and_every_clock(db, field, value):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        _hold(conn, replace(SONG, **{field: value}), owners=OWNER)


@pytest.mark.parametrize(
    "field,value",
    [
        ("library_item_id", "i.other"),
        ("apple_cloud_status", "Apple Music"),
        ("tags", ["remix"]),
        ("isrc", "ZAABB9876543"),
        ("attributes", {"playParams": {"catalogId": "9999"}}),
    ],
)
def test_contradictory_apple_evidence_cannot_authorize_a_bind(db, field, value):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        conn.execute(
            "UPDATE track_provider_map SET raw_json=json_set(raw_json,?,json(?))",
            ("$." + field, json.dumps(value)),
        )
        _hold(conn, SONG, owners=OWNER)


@pytest.mark.parametrize(
    "sql,reason",
    [
        ("UPDATE track_provider_map SET status='unavailable'", "apple_identity"),
        ('UPDATE track_provider_map SET raw_json=\'{"title":"1","title":"2"}\'', "invalid_raw"),
        (
            "INSERT INTO track_provider_map(canonical_id,provider,status)\n"
            "        VALUES('apple-owner','ytm','unavailable')",
            "reserved_slot",
        ),
        (
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id)\n"
            "        VALUES('other','apple','i.asset')",
            "conflicting_owner",
        ),
        ("INSERT INTO split_guards VALUES('ytm','apple-owner')", "split_guards"),
        ("INSERT INTO likes(canonical_id) VALUES('apple-owner')", "likes"),
        (
            "INSERT INTO pending_like_writes VALUES(\n"
            "        'other','apple','likes','add','another','i.asset','run')",
            "pending_like_writes",
        ),
        (
            "INSERT INTO pending_playlist_writes VALUES(\n"
            "        'apple','playlist:p',NULL,'[{\"binding_canonical_id\":\"apple-owner\"}]')",
            "pending_playlist_writes",
        ),
        (
            "INSERT INTO sync_runs(run_id,mode,status) VALUES('run','audit','running')",
            "running_job",
        ),
        (
            "INSERT INTO recording_events(event_id,recorded_at,canonical_id,scope,kind)\n"
            "        VALUES('e','x','apple-owner','likes','observation')",
            "like_history",
        ),
    ],
)
def test_unresolved_claims_and_history_hold_the_specific_nomination(db, sql, reason):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('other')")
        conn.execute("INSERT INTO recording_groups(group_id) VALUES('group')")
        conn.execute(sql)
        assert reason in _hold(conn, SONG, owners=OWNER)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE playlists SET sync_mode='two_way'",
        "INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)\n"
        "       VALUES(1,'ytm','ytm-other:copy')",
        "INSERT INTO pending_playlist_writes VALUES('apple','playlist:extra',NULL,'[]')",
    ],
)
def test_ignored_apple_extra_must_have_no_other_mapping_or_pending_work(db, sql):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        _placement(conn)
        conn.execute(sql)
        _hold(conn, SONG, owners=OWNER)


def test_pending_hash_event_keys_and_conflicting_receipts(db):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        conn.execute("""
            INSERT INTO pending_like_writes VALUES('other','ytm','likes','add','other',NULL,'r')
        """)
        conn.execute(
            "INSERT INTO pending_like_catalogs VALUES('other',?)",
            (_catalog_hash("ytm", SONG.video),),
        )
        assert "pending_like_catalogs" in _hold(conn, SONG, owners=OWNER)
        conn.execute("DELETE FROM pending_like_writes")
        conn.execute("""
            INSERT INTO recording_events(event_id,recorded_at,scope,kind)
            VALUES('e','x','likes','confirmed')
        """)
        conn.execute("INSERT INTO recording_event_keys VALUES('e','apple','12345678')")
        assert "like_history" in _hold(conn, SONG, owners=OWNER)
        conn.execute("DELETE FROM recording_events")
        _snapshot(conn, "live:likes", {"catalog_id": SONG.video}, "ytm")
        assert "snapshot_claim" in _hold(conn, SONG, owners=OWNER)
        conn.execute("DELETE FROM sync_snapshots")
        _snapshot(conn, "apple_library", dict(APPLE, library_item_id="i.conflict"))
        assert "apple_snapshot_handle" in _hold(conn, SONG, owners=OWNER)
        assert plan(conn, [SONG]).counts["create"] == 1
        conn.execute("DELETE FROM sync_snapshots")
        _snapshot(conn, "apple_library", APPLE)
        conn.execute("UPDATE sync_settings SET apple_likes_mapping='both'")
        assert "snapshot_claim" in _hold(conn, SONG, owners=OWNER)


def test_direct_nomination_rejects_another_shelf_candidate_in_apple_clock_range(db):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        # The two shelf clocks are 3s apart. Each independently fits the
        # 201s raw Apple and 202s canonical clocks within 2s.
        other = replace(SONG, video="v0000000002", duration_ms=203000)
        report = plan(conn, [SONG, other], apple_owners=OWNER)
        assert report.decisions[0].reasons == ("ambiguous_shelf",)
        assert report.decisions[1].action == "create"


def test_unreadable_pending_receipt_cannot_silently_clear_an_ownership_hold(db):
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        conn.execute("""
            INSERT INTO pending_playlist_writes VALUES('apple','playlist:list',NULL,'broken')
        """)
        assert "invalid_pending_playlist_writes" in _hold(conn, SONG, owners=OWNER)
        conn.execute("DELETE FROM pending_playlist_writes")
        _snapshot(conn, "apple_library", APPLE)
        report = plan(conn, [SONG], apple_owners=OWNER)
        conn.execute("UPDATE sync_snapshots SET scope='live:apple_library'")
        assert plan(conn, [SONG], apple_owners=OWNER).digest != report.digest
        conn.execute("UPDATE sync_snapshots SET snapshot_json='broken'")
        assert "invalid_snapshot" in _hold(conn, SONG, owners=OWNER)


def test_requires_foreign_keys_and_caller_transaction_and_rejects_drift(db):
    with db.connect() as conn:
        report = plan(conn, [SONG])
        with pytest.raises(ValueError, match="BEGIN IMMEDIATE"):
            apply(conn, [SONG], expected_digest=report.digest)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="foreign keys"):
            apply(conn, [SONG], expected_digest=report.digest)
        assert conn.in_transaction
        conn.rollback()
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        _apple(conn)
        _ytm(conn)
        rows = [SONG, BLANK]
        report = plan(conn, rows, apple_owners=OWNER)
        assert report.counts["mark_private"] == report.counts["bind_apple"] == 1
        for changed, owners in ((rows, {}), ([replace(SONG, duration_ms=200001), BLANK], OWNER)):
            with pytest.raises(ValueError, match="plan changed"):
                apply(conn, changed, apple_owners=owners, expected_digest=report.digest)
        # Same counts / labels / eligibility, different library identity.
        conn.execute("""
            UPDATE track_provider_map SET library_item_id='i.next',
                raw_json=json_set(raw_json,'$.library_item_id','i.next')
            WHERE provider='apple'
        """)
        fresh = plan(conn, rows, apple_owners=OWNER)
        assert fresh.decisions == report.decisions and fresh.digest != report.digest
        with pytest.raises(ValueError, match="plan changed"):
            apply(conn, rows, apple_owners=OWNER, expected_digest=report.digest)
        conn.execute("INSERT INTO likes(canonical_id) VALUES('apple-owner')")
        before = _contents(conn)
        with pytest.raises(ValueError, match="plan changed"):
            apply(conn, rows, apple_owners=OWNER, expected_digest=fresh.digest)
        held = plan(conn, rows, apple_owners=OWNER)
        with pytest.raises(ValueError, match="holds"):
            apply(conn, rows, apple_owners=OWNER, expected_digest=held.digest)
        assert _contents(conn) == before and conn.in_transaction
        conn.rollback()
        assert not _contents(conn)["tracks"]


@pytest.mark.parametrize(
    "trigger,error",
    [
        ("SELECT RAISE(ABORT,'injected failure')", sqlite3.IntegrityError),
        ("INSERT INTO likes(canonical_id) VALUES(NEW.canonical_id)", ValueError),
        (
            "INSERT INTO likes(canonical_id) VALUES(NEW.canonical_id); SELECT RAISE(IGNORE)",
            ValueError,
        ),
    ],
)
def test_mid_write_failure_rolls_back_only_the_inventory_savepoint(db, trigger, error):
    rows = [BLANK, SONG, Upload("v0000000002", "Another recording")]
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _apple(conn)
        _ytm(conn)
        before = _contents(conn)
        report = plan(conn, rows, apple_owners=OWNER)
        assert report.counts == dict(
            rows=3, create=1, bind_apple=1, mark_private=1, existing=0, hold=0
        )
        conn.execute(f"""
            CREATE TEMP TRIGGER cause_failure BEFORE INSERT ON track_provider_map
            WHEN NEW.catalog_id='v0000000002' BEGIN {trigger}; END
        """)
        with pytest.raises(error):
            apply(conn, rows, apple_owners=OWNER, expected_digest=report.digest)
        assert conn.in_transaction and _contents(conn) == before
        conn.execute("DROP TRIGGER cause_failure")
        assert apply(conn, rows, apple_owners=OWNER, expected_digest=report.digest) == report.counts
        assert conn.in_transaction and len(private_video_owners(conn)) == 3
        conn.rollback()
        assert not _contents(conn)["tracks"]


def test_large_shelf_order_independence_and_partial_replay(db):
    # Exercise the same full batch path beyond traditional SQLite variable limits.
    rows = [Upload(f"x{n:010d}", f"Demo {n}") for n in range(2048)] + [SONG, BLANK]
    with db.transaction(immediate=True) as conn:
        _apple(conn)
        _ytm(conn)
        report = plan(conn, rows, apple_owners=OWNER)
        assert report.counts == dict(
            rows=2050, create=2048, bind_apple=1, mark_private=1, existing=0, hold=0
        )
        conn.execute("PRAGMA reverse_unordered_selects=ON")
        assert (
            apply(conn, reversed(rows), apple_owners=OWNER, expected_digest=report.digest)
            == report.counts
        )
        assert plan(conn, rows, apple_owners=OWNER).counts["existing"] == len(rows)
        partial = rows[::5]
        fresh = plan(conn, partial)
        changes = conn.total_changes
        apply(conn, partial, expected_digest=fresh.digest)
        assert conn.total_changes == changes
        assert len(private_video_owners(conn)) == len(rows)
