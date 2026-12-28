"""Guarded private YTM playlist membership, using synthetic SQLite and transports."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemotePlaylist
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.guards import ReviewConflict
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import merge_tracks
from music_brain.sync.ytm_private import playlist_uploads
from tests.test_playlist_removal_holds import (
    _align,
    _insert_b,
    _Library,
    _remote,
    _seed,
    _snapshot_items,
)

SCOPE = "playlist:pl_jazz"
REMOTE = _remote("ytm", "pl_jazz")
FALLBACK = dict(
    canonical_id="logical", binding_canonical_id="physical",
    representation="recording_fallback", group_id="historical-group", group_revision=13,
)


def _upload(cid):
    from collections import Counter

    from music_brain.ingest.ytm import _ytm_track

    return _ytm_track(
        dict(
            videoId="yt-" + cid, setVideoId="set" + cid, title="Private title",
            videoType="MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK",
        ),
        Counter(), allow_uploads=True,
    )


def _seed_private(conn, history):
    """One historical fallback and one private primary on a legacy catalog track."""
    _insert_b(conn)
    conn.execute(
        """INSERT INTO tracks(canonical_id,source_type) VALUES
           ('logical','catalog'),('physical','upload'),('exact','catalog')"""
    )
    for cid in ("logical", "physical", "exact"):
        conn.execute(
            "INSERT INTO likes(canonical_id,is_liked,deleted_at) VALUES(?,0,?)", (cid, utcnow())
        )
        for provider, prefix in (("spotify", "sp"), ("apple", "ap")):
            conn.execute(
                "INSERT INTO track_provider_map(canonical_id,provider,catalog_id) VALUES(?,?,?)",
                (cid, provider, f"{prefix}-{cid}"),
            )
    rows = _snapshot_items(conn, "ytm", SCOPE)
    expected = []
    for cid in ("physical", "exact"):
        track = _upload(cid)
        conn.execute(
            """INSERT INTO track_provider_map(
                 canonical_id,provider,catalog_id,library_item_id,raw_json
               ) VALUES(?,'ytm',?,'a-different-playlist',?)""",
            (cid, track.catalog_id, json.dumps(dict(source_type="upload", catalog_id="yt-" + cid))),
        )
        receipt = FALLBACK if cid == "physical" else {"canonical_id": cid}
        key = f"{REMOTE}:{track.library_item_id}"
        metadata = {"live": True} if history == "live" else {"provider": "ytm", "catalog_id": key}
        rid = conn.execute(
            """INSERT INTO playlist_items(
                 playlist_id,canonical_id,position,provider_item_meta_json
               ) VALUES('pl_jazz',?,?,?)""",
            (receipt["canonical_id"], len(rows), json.dumps(metadata)),
        ).lastrowid
        conn.execute(
            """INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
               VALUES(?,'ytm',?)""",
            (rid, key),
        )
        item = dict(
            receipt, item_id=rid, catalog_id=track.catalog_id,
            library_item_id=track.library_item_id, position=len(rows),
        )
        expected.append(item.copy())
        if history == "audit":
            item["library_item_id"] = None
            if cid == "exact":
                del item["item_id"]
        if history == "catalog_only":
            del item["library_item_id"], item["item_id"]
        rows.append(item)
    _write_snapshot(conn, "ytm", SCOPE, {"items": rows}, utcnow())
    if history == "live":
        _write_snapshot(conn, "ytm", "live:" + SCOPE, {"items": rows}, utcnow())
    else:
        conn.execute(
            "DELETE FROM sync_snapshots WHERE scope=? AND provider='ytm'", ("live:" + SCOPE,)
        )
    return expected


def _playlist_state(db):
    with db.connect() as conn:
        return [
            list(conn.execute(query))
            for query in (
                "SELECT * FROM playlist_items WHERE playlist_id='pl_jazz' ORDER BY id",
                "SELECT m.* FROM playlist_item_provider_map m JOIN playlist_items i "
                "ON i.id=m.playlist_item_id WHERE playlist_id='pl_jazz' ORDER BY i.id,m.provider",
                "SELECT provider,scope,snapshot_json,latest_read_complete FROM sync_snapshots "
                "WHERE scope IN ('playlist:pl_jazz','live:playlist:pl_jazz') "
                "ORDER BY provider,scope",
                "SELECT * FROM pending_removal_evidence WHERE source_scope='playlist:pl_jazz' "
                "OR destination_scope='playlist:pl_jazz'",
            )
        ]


def _primary_bindings(conn, source, target):
    return list(map(tuple, conn.execute(
        """SELECT canonical_id,provider,catalog_id,'primary' FROM track_provider_map
           WHERE canonical_id IN (?,?)""", (source, target)
    )))


@pytest.mark.parametrize("source,target", [("exact", "A"), ("A", "exact")])
def test_known_private_video_blocks_library_merge_without_changes(tmp_path, source, target):
    db = init_db(tmp_path / "proof.db")
    _seed(db, jazz_tombstone=False)
    with db.transaction() as conn:
        # Both owners are catalog tracks, but yt-exact is already known to be private.
        _seed_private(conn, "live")
        bindings = _primary_bindings(conn, source, target)
        before = tuple(conn.iterdump())
    with pytest.raises(ReviewConflict, match="Uploads cannot be merged with streaming catalog"):
        merge_tracks(
            db, source, target, primary_overrides={"ytm": "yt-A"}, expected_bindings=bindings
        )
    with db.connect() as conn:
        assert tuple(conn.iterdump()) == before


def _identify_private_alias(db, owner, video, *, original=None):
    """Inventory learned the video's private origin after the catalog merge."""
    raw = dict(source_type="upload", artist="", title="", album="", duration_ms=None,
               catalog_id=video)
    assert "canonical_id" not in raw
    if original is not None:
        raw["canonical_id"] = original
    with db.transaction() as conn:
        assert conn.execute(
            """UPDATE track_provider_aliases SET raw_json=?
               WHERE canonical_id=? AND provider='ytm' AND catalog_id=? AND raw_json IS NULL""",
            (json.dumps(raw), owner, video),
        ).rowcount == 1


def _audit_ytm(db, library, *, playlists=("pl_jazz", "pl_rock")):
    # Keep the unrelated, not-yet-playlisted destination available after the audit.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET match_tier='manual' "
            "WHERE provider='ytm' AND canonical_id='D'"
        )
    apply_dumps(db, {"ytm": ProviderDump(
        provider="ytm", liked_tracks=library.tracks("ytm", "likes", None),
        playlists=[
            RemotePlaylist(
                provider="ytm", provider_playlist_id=_remote("ytm", pid), name=pid, is_owner=True,
                tracks=library.tracks("ytm", "playlist:" + pid, _remote("ytm", pid)),
            )
            for pid in playlists
        ],
    )})


@pytest.mark.parametrize("change", ["raw_owner", "map", "truncated"])
def test_only_private_binding_is_an_alias_and_public_proof_is_disputed(tmp_path, change):
    db = init_db(tmp_path / "proof.db")
    _seed(db, jazz_tombstone=False)
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('old')")
        conn.execute(
            """INSERT INTO track_provider_map(canonical_id,provider,catalog_id)
               VALUES('old','ytm','yt-old')"""
        )
    merge_tracks(db, "old", "A")
    _identify_private_alias(db, "A", "yt-old")
    library = _Library()
    _align(library)
    _audit_ytm(db, library)
    fresh = library.tracks("ytm", SCOPE, REMOTE)
    with db.transaction() as conn:
        assert playlist_uploads(conn, {SCOPE: fresh}, set()) == {}
        public = _snapshot_items(conn, "ytm", SCOPE)
        assert public[0]["catalog_id"] == "yt-A" and "item_id" not in public[0]
        if change.startswith("raw_"):
            key = "canonical_id" if change == "raw_owner" else "videoId"
            conn.execute(
                """UPDATE track_provider_map SET raw_json=json_set(raw_json,?,'other')
                   WHERE provider='ytm' AND canonical_id='A'""", ("$." + key,)
            )
        elif change == "map":
            conn.execute(
                """UPDATE playlist_item_provider_map SET provider_item_id=?
                   WHERE provider='ytm' AND provider_item_id=?""",
                (REMOTE + ":changed", REMOTE + ":setA"),
            )
        else:
            public.pop(0)
            _write_snapshot(conn, "ytm", "live:" + SCOPE, {"items": public}, utcnow())
            _write_snapshot(conn, "ytm", SCOPE, {"items": public}, utcnow())
        assert playlist_uploads(conn, {SCOPE: fresh}, set()) == {SCOPE: None}
