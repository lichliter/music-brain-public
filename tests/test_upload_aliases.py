"""Personal copies keep their owners while catalog copies carry streaming receipts."""

import json
from collections import Counter

import pytest

from music_brain.auth import spotify
from music_brain.db import init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.ingest.ytm import _tracks_from_container, _ytm_track
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.queries import list_reviews, search_tracks
from music_brain.matching.recording_groups import (
    link_canonical_aliases,
    reconcile_bulk_fallbacks,
    reconcile_provider_fallbacks,
    set_provider_fallback,
    unlink_canonical_alias,
)
from music_brain.matching.reviews import (
    ReviewConflict,
    merge_tracks,
    put_review_research,
    resolve_review,
    undo_review,
)
from music_brain.matching.split_release import execute_split_release, preview_split_release
from music_brain.models import ReviewResearchIn
from music_brain.playlist_sync.identity import Identity
from music_brain.sync import catalog_lookup as lookup
from music_brain.sync.fallback import eligible_fallbacks
from music_brain.sync.live_plan import index_fresh_tracks
from tests.audit_rows import enqueue_audit_review
from tests.http_mock import install_mock
from tests.test_catalog_lookup_speedups import full_track, search_body, setup_catalog
from tests.test_playlist_fallback_receipts import CAT

SP = CAT["spotify"]["B"]
YT = CAT["ytm"]["A"]
SONG = dict(artist="Ada", title="Moon", album="Blue", duration_ms=180000)


def add(conn, cid, provider, catalog, kind="upload", album="Blue"):
    conn.execute(
        """INSERT INTO tracks(canonical_id,display_artist,display_title,display_album,
           duration_ms,source_type) VALUES(?,'Ada','Moon',?,180000,?)""",
        (cid, album, kind),
    )
    conn.execute(
        """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status,library_item_id)
           VALUES(?,?,?,'active',?)""",
        (cid, provider, catalog, catalog if provider == "apple" else None),
    )


def review(db):
    (item,) = list_reviews(db)["reviews"]
    return item


def resolve(db, action, **options):
    item = review(db)
    return resolve_review(
        db, item["review_id"], action, expected_choice_revision=item["choice_revision"], **options
    )


def test_local_anchor_cannot_become_a_streaming_owner(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "local", "ytm", YT, "local")
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
    dumps = {
        p: ProviderDump(provider=p, liked_tracks=[RemoteTrack(provider=p, catalog_id=c, **SONG)])
        for p, c in (("ytm", YT), ("spotify", SP))
    }
    local = RemoteTrack(
        provider="ytm", catalog_id="file", raw_metadata={"source_type": "local"}, **SONG
    )
    dumps["ytm"].liked_tracks.append(local)
    result = apply_dumps(db, dumps)
    assert result.likes["ytm"] == {"local"}
    assert "local" not in result.likes["spotify"]
    with db.transaction() as conn:
        index_fresh_tracks(conn, {"ytm": {"likes": [local]}})
        assert dict(conn.execute("SELECT canonical_id, source_type FROM tracks")) == {
            "local": "local",
            next(iter(result.likes["spotify"])): "catalog",
        }


def test_upload_merge_split_and_distinct_album_guard(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "song", "apple", "i.song")
        add(conn, "video", "ytm", YT)
        add(conn, "other", "ytm", "x" * 11, album="Another Album")
    with pytest.raises(ReviewConflict, match="Different upload"):
        merge_tracks(db, "song", "other")
    enqueue_audit_review(
        db,
        reason="duplicate_recording",
        source_canonical_id="song",
        target_canonical_id="video",
        note="Same upload.",
    )
    candidate = review(db)["candidates"][0]
    assert candidate["source_type"] == "upload" and not candidate["requires_alias_link"]
    for catalog, distinct in ((YT, False), ("x" * 11, True)):
        research = put_review_research(
            db,
            review(db)["review_id"],
            ReviewResearchIn(
                note="Check release.", candidate=dict(provider="ytm", catalog_id=catalog, **SONG)
            ),
        )["research"]
        assert research["candidate"]["requires_alias_link"] == distinct
        assert not research["comparison_reason"]
        assert (research["resolution"] is None) == distinct
    resolve(db, "merge", target_canonical_id="video")
    with db.connect() as conn:
        assert dict(
            conn.execute(
                "SELECT provider,catalog_id FROM track_provider_map WHERE canonical_id='video'"
            )
        ) == {"apple": "i.song", "ytm": YT}
    enqueue_audit_review(
        db,
        reason="binding_conflict",
        canonical_id="video",
        note="Verify private copies.",
    )
    detached = resolve(db, "split_provider", split_provider="apple")["new_canonical_id"]
    with db.connect() as conn:
        assert dict(conn.execute("SELECT canonical_id,source_type FROM tracks")) == {
            "video": "upload",
            detached: "upload",
            "other": "upload",
        }
        assert (
            conn.execute(
                "SELECT canonical_id FROM track_provider_map WHERE catalog_id='i.song'"
            ).fetchone()[0]
            == detached
        )


def test_bidirectional_fallbacks_guard_spotify_and_catalog_lookup(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "up", "apple", "i.song")
        add(conn, "video", "ytm", YT)
        add(conn, "stream", "spotify", SP, None)
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status) "
            "VALUES('stream','ytm','stream-video','active'),('up','spotify',NULL,'unavailable')"
        )
    link_canonical_aliases(db, "up", "video")
    link_canonical_aliases(db, "stream", "up")
    # Catalog-first preference: stream's YTM streaming track is chosen over upload `video` for `up`,
    # while `up`'s Apple upload supplies Apple fill-in for `stream` and `video` when no catalog
    # sibling has Apple. Uploads can never supply Spotify.
    with pytest.raises(ReviewConflict, match="Spotify"):
        set_provider_fallback(db, "video", "spotify", "up")
    set_provider_fallback(db, "stream", "apple", "up")
    set_provider_fallback(db, "up", "spotify", "stream")
    with db.transaction() as conn:
        assert set(
            map(
                tuple,
                conn.execute(
                    "SELECT canonical_id,provider,via_canonical_id FROM track_provider_fallbacks"
                ),
            )
        ) == {
            ("up", "spotify", "stream"),
            ("up", "ytm", "video"),
            ("video", "apple", "up"),
            ("video", "spotify", "stream"),
            ("stream", "apple", "up"),
        }
        identity = Identity(conn)
        for owner in ("stream", "video", "up"):
            assert identity.target("apple", [owner]) == ("i.song", "up")
        assert identity.target("spotify", ["up"]) == (SP, "stream")
        # Catalog lookup excludes fill-ins that point to private copies.
        public = {
            (row["canonical_id"], row["provider"]): row["via_canonical_id"]
            for row in eligible_fallbacks(conn, allow_upload_targets=False)
        }
        assert ("stream", "apple") not in public
        assert ("video", "apple") not in public
        assert public["up", "spotify"] == "stream"
        # Malformed upload -> Spotify pointer is cleaned up by reconciliation, while
        # valid Apple upload fill-ins survive reconciliation.
        conn.execute(
            "INSERT OR REPLACE INTO track_provider_fallbacks"
            "(canonical_id,provider,via_canonical_id) VALUES('video','spotify','up')"
        )
        reconcile_provider_fallbacks(conn, "stream", "apple", utcnow())
        assert conn.execute(
            "SELECT via_canonical_id FROM track_provider_fallbacks "
            "WHERE canonical_id='stream' AND provider='apple'"
        ).fetchone()[0] == "up"
        reconcile_bulk_fallbacks(conn, utcnow())
        assert not conn.execute(
            "SELECT 1 FROM track_provider_fallbacks "
            "WHERE provider='spotify' AND via_canonical_id='up'"
        ).fetchone()
    # When linking a streaming catalog track first with uploads, catalog siblings win priority.
    with db.transaction() as conn:
        add(conn, "up2", "apple", "i.song2")
        add(conn, "vid2", "ytm", "yt-up2")
        add(conn, "cat2", "spotify", "sp-cat2", None)
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status) "
            "VALUES('cat2','ytm','yt-cat2','active')"
        )
    link_canonical_aliases(db, "up2", "cat2")
    link_canonical_aliases(db, "up2", "vid2")
    with db.connect() as conn:
        assert conn.execute(
            "SELECT via_canonical_id FROM track_provider_fallbacks "
            "WHERE canonical_id='up2' AND provider='ytm'"
        ).fetchone()[0] == "cat2"
    tracks = {t["canonical_id"]: t for t in search_tracks(db)["tracks"]}
    assert tracks["up"]["source_type"] == "upload"
    assert tracks["up"]["provider_fallbacks"]["spotify"]["active"]
    assert tracks["stream"]["provider_fallbacks"]["apple"]["active"]
    assert {t["source_type"] for t in tracks["stream"]["recording_group"]["siblings"]} == {"upload"}


@pytest.mark.parametrize("owned,research", [(False, True), (True, False)])
async def test_spotify_search_only_suggests_link_and_supports_undo(
    settings, monkeypatch, owned, research
):
    db, store = setup_catalog(settings, "spotify")
    with db.transaction() as conn:
        add(conn, "up", "ytm", YT)
        conn.execute("INSERT INTO likes(canonical_id) VALUES('up')")
        if owned:
            add(conn, "stream", "spotify", SP, "catalog")
    install_mock(monkeypatch, spotify, lambda request: search_body(full_track("Moon", SP)))
    result = await lookup.resolve_missing_catalog_mappings(
        settings, db, store, request_budget={"spotify": 1}
    )
    assert result["resolved"] == 0 and result["reviewed"] == 1
    item = review(db)
    rid = item["review_id"]
    assert item["source_track"]["source_type"] == "upload"
    candidate = item["candidates"][0]
    if research:
        suggestion = put_review_research(
            db,
            rid,
            ReviewResearchIn(
                note="Same take.", candidate=dict(provider="spotify", catalog_id=SP, **SONG)
            ),
        )["research"]
        assert suggestion["resolution"] is None and not suggestion["comparison_reason"]
        candidate = suggestion["candidate"]
    assert candidate["source_type"] == "catalog"
    assert candidate["requires_alias_link"] and not candidate["distinct_album"]
    assert not candidate.get("comparison_reason")
    options = dict(target_provider="spotify", target_catalog_id=SP)
    if owned:
        options["target_canonical_id"] = "stream"
    elif research:
        options = dict(research_catalog_id=SP, expected_source_canonical_id="up")
    with pytest.raises(ReviewConflict, match="Uploads|Streaming catalog"):
        resolve(db, "merge", **options)
    assert not lookup._missing_work(db, ["spotify"], "likes_only", True)["spotify"]
    decision = resolve(db, "link_alias", **options)
    target = decision["target_canonical_id"]
    assert (target == "stream") == owned
    with db.connect() as conn:
        assert dict(conn.execute("SELECT canonical_id,source_type FROM tracks")) == {
            "up": "upload",
            target: "catalog",
        }
        assert lookup._active_catalogs(conn, "up") == {"ytm": YT}
        assert lookup._active_catalogs(conn, target) == {"spotify": SP}
        assert Identity(conn).target("spotify", ["up"]) == (SP, target)
    undo_review(db, rid)
    assert review(db)["review_id"] == rid
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM track_provider_fallbacks").fetchone()
        assert not conn.execute("SELECT 1 FROM recording_group_members").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1 + owned
        assert tuple(
            conn.execute(
                "SELECT status,catalog_id FROM track_provider_map "
                "WHERE canonical_id='up' AND provider='spotify'"
            ).fetchone()
        ) == ("needs_review", None if owned else SP)


def private_video(marker):
    row = dict(
        videoId=YT,
        videoType=None,
        artists=[{"name": "Ada"}],
        album={"name": "Blue"},
        title="Moon",
        duration_seconds=180,
    )
    ref = row["album"] if marker == "album" else row["artists"][0]
    ref["id"] = "prefix_FEmusic_library_privately_owned_123"
    skipped = Counter()
    (video,) = _tracks_from_container({"tracks": [row]}, skipped)
    assert not skipped and video.raw_metadata["source_type"] == "upload"
    assert _ytm_track(row, skipped, allow_uploads=True) == video
    assert not lookup._ytm_tracks([row])
    return video


def test_new_upload_pair_and_duplicate_review(settings):
    same_album = True
    db = init_db(settings.db_path)
    song = RemoteTrack(
        provider="apple",
        catalog_id="i.song",
        library_item_id="i.song",
        raw_metadata={"source_type": "upload"},
        **SONG,
    )
    video = private_video("album")
    streaming = RemoteTrack(provider="spotify", catalog_id=SP, **SONG)
    dumps = {
        p: ProviderDump(provider=p, liked_tracks=[t])
        for p, t in (("apple", song), ("ytm", video), ("spotify", streaming))
    }
    for _ in range(2):
        result = apply_dumps(db, dumps)
        assert (result.likes["apple"] == result.likes["ytm"]) == same_album
        item = review(db)
        assert item["reason"] == "duplicate_recording"
        assert item["source_track"]["source_type"] == "upload"
        assert item["candidates"][0]["requires_alias_link"]
    (cid,) = result.likes["ytm"]
    (target,) = result.likes["spotify"]
    resolve(db, "link_alias", target_canonical_id=target)
    dumps["ytm"].liked_tracks[0].album = ""
    assert apply_dumps(db, dumps).likes == result.likes
    assert not list_reviews(db)["reviews"]
    unlink_canonical_alias(db, cid)
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", YT, "spotify", SP, utcnow())
    apply_dumps(db, dumps)
    assert not list_reviews(db)["reviews"]


def test_upload_lookup_skips_negative_excluded_linked_and_pending(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "cat", "spotify", SP, "catalog")
        for cid in ("negative", "excluded", "linked", "pending", "open"):
            add(conn, cid, "ytm", cid)
            conn.execute("INSERT INTO likes(canonical_id) VALUES(?)", (cid,))
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,status) "
            "VALUES('negative','spotify','unavailable')"
        )
        insert_exclusion(conn, "ytm", "excluded", "spotify", SP, utcnow())
    link_canonical_aliases(db, "linked", "cat")
    enqueue_audit_review(db, reason="binding_conflict", canonical_id="pending", note="Check.")
    work = lookup._missing_work(db, ["apple", "ytm", "spotify"], "likes_only", True)
    assert not work["apple"] and not work["ytm"]
    assert [row["canonical_id"] for row in work["spotify"]] == ["open"]


def test_choice_revision_guards_source_type_change(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "up", "ytm", YT)
        add(conn, "stream", "spotify", SP, "catalog")
    rid = enqueue_audit_review(
        db,
        reason="duplicate_recording",
        source_canonical_id="up",
        target_canonical_id="stream",
        note="Match.",
    )
    old = review(db)["choice_revision"]
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='catalog' WHERE canonical_id='up'")
    assert review(db)["choice_revision"] != old
    with pytest.raises(ReviewConflict, match="changed"):
        resolve_review(db, rid, "link_alias", "stream", expected_choice_revision=old)


@pytest.mark.parametrize("blank_album", ["", "\u2014"])
def test_upload_merge_requires_affirmative_album_agreement(settings, blank_album):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "up_a", "apple", "i.a", album=blank_album)
        add(conn, "up_b", "ytm", "yt-b", album="Blue")
    with pytest.raises(ReviewConflict, match="aliases"):
        merge_tracks(db, "up_a", "up_b")


def test_sequential_live_discovery_pairs_new_upload_into_existing_upload(settings):
    db = init_db(settings.db_path)
    apple_up = RemoteTrack(
        provider="apple",
        catalog_id="i.seq1",
        library_item_id="i.seq1",
        raw_metadata={"source_type": "upload"},
        **SONG,
    )
    ytm_up = private_video("album")
    with db.transaction() as conn:
        first = index_fresh_tracks(conn, {"apple": {"playlist:p1": [apple_up]}})
        second = index_fresh_tracks(conn, {"ytm": {"playlist:p1": [ytm_up]}})
        assert first["apple", "i.seq1"] == second["ytm", YT]
        uploads = conn.execute("SELECT COUNT(*) FROM tracks WHERE source_type='upload'").fetchone()
        assert uploads[0] == 1


def test_paired_apple_upload_with_removal_unverified_supplies_playlist_fallback(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "up", "ytm", YT)
        add(conn, "stream", "spotify", SP, "catalog")
        raw = dict(source_type="upload", artist="Ada", title="Moon", album="Blue",
                   duration_ms=180000, catalog_id="i.paired", apple_library_only=True,
                   removal_unverified=True, source_kind="upload")
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,
                match_tier,match_confidence,status,raw_json)
            VALUES('up','apple','i.paired','i.paired','strict_meta',0.9,'active',?)
        """, (json.dumps(raw),))
    link_canonical_aliases(db, "stream", "up")
    with db.connect() as conn:
        assert Identity(conn).target("apple", ["stream"]) == ("i.paired", "up")
        slot = ("apple", "stream")
        edge, = eligible_fallbacks(conn, allow_upload_targets=True, slot=slot)
        assert (edge["via_canonical_id"], edge["catalog_id"]) == ("up", "i.paired")
        assert not list(eligible_fallbacks(conn, allow_upload_targets=False, slot=slot))


def test_split_preview_projects_new_like_fallback_and_excludes_upload_likes(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "cat", "ytm", "yt-cat", "catalog", album="Main")
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status,raw_json) "
            "VALUES('cat','spotify','sp-cat','active','{\"album\":\"Other\"}')"
        )
        add(conn, "up", "apple", "i.test", "upload", album="Main")
        conn.execute("INSERT INTO likes(canonical_id, is_liked) VALUES('cat', 1)")
    link_canonical_aliases(db, "cat", "up")
    with db.connect() as conn:
        preview = preview_split_release(
            conn, "cat", [("spotify", "sp-cat")], link_as_alias=True, auto_fill_unavailable=True
        )
    # Preview must detect the upcoming Spotify Like via the extracted release (sentinel fix)
    # and must NEVER project an Apple Like against i.test!
    adds = preview["likes_effect"]["projected_adds"]
    assert any(a["provider"] == "spotify" and a["catalog_id"] == "sp-cat" for a in adds)
    assert not any(a["provider"] == "apple" and a["catalog_id"] == "i.test" for a in adds)
    execute_split_release(
        db,
        "cat",
        [("spotify", "sp-cat")],
        expected_split_revision=preview["split_revision"],
        link_as_alias=True,
        auto_fill_unavailable=True,
        allow_remote_changes=True,
    )
    with db.connect() as conn:
        assert conn.execute(
            "SELECT via_canonical_id FROM track_provider_fallbacks "
            "WHERE canonical_id='cat' AND provider='spotify'"
        ).fetchone() is not None


def test_sequential_upload_pairing_skips_reserved_slot_and_sibling_exclusion(settings):
    db = init_db(settings.db_path)
    apple_up = RemoteTrack(
        provider="apple",
        catalog_id="i.seq2",
        library_item_id="i.seq2",
        raw_metadata={"source_type": "upload"},
        **SONG,
    )
    ytm_up = private_video("album")
    with db.transaction() as conn:
        first = index_fresh_tracks(conn, {"apple": {"playlist:p1": [apple_up]}})
        cid = first["apple", "i.seq2"]
        # Unavailable slot that still retains a catalog_id must NOT be paired into.
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status) "
            "VALUES(?,'ytm','old-yt','unavailable')",
            (cid,),
        )
        second = index_fresh_tracks(conn, {"ytm": {"playlist:p1": [ytm_up]}})
        assert second["ytm", YT] != cid
        assert conn.execute(
            "SELECT catalog_id FROM track_provider_map WHERE canonical_id=? AND provider='ytm'",
            (cid,),
        ).fetchone()[0] == "old-yt"

    # Exclusion against a recording-group sibling must also block sequential upload pairing.
    db2 = init_db(settings.data_dir / "ex.db")
    with db2.transaction() as conn:
        first = index_fresh_tracks(conn, {"apple": {"playlist:p1": [apple_up]}})
        up_cid = first["apple", "i.seq2"]
        add(conn, "stream", "spotify", SP, "catalog")
    link_canonical_aliases(db2, up_cid, "stream")
    with db2.transaction() as conn:
        insert_exclusion(conn, "spotify", SP, "ytm", YT, utcnow())
        second = index_fresh_tracks(conn, {"ytm": {"playlist:p1": [ytm_up]}})
        assert second["ytm", YT] != up_cid
        assert Identity(conn).target("spotify", [up_cid]) == (SP, "stream")


def test_split_preview_skips_removing_private_ytm_like(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        add(conn, "cat", "ytm", YT, "catalog", album="Main")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id='cat' AND provider='ytm'",
            ('{"album":"Main","source_type":"upload"}',),
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status,raw_json) "
            "VALUES('cat','spotify','sp-cat','active','{\"album\":\"Other\"}')"
        )
        conn.execute("INSERT INTO likes(canonical_id, is_liked) VALUES('cat', 1)")
        _write_snapshot(
            conn, "ytm", "live:likes",
            {"items": [{"canonical_id": "cat", "catalog_id": YT}]},
            utcnow(),
        )
    with db.connect() as conn:
        preview = preview_split_release(
            conn, "cat", [("spotify", "sp-cat")],
            link_as_alias=True, like_mode="move_to_extracted", auto_fill_unavailable=True,
        )
    assert not any(
        r["provider"] == "ytm" and r["catalog_id"] == YT
        for r in preview["likes_effect"]["projected_removes"]
    )
