"""Local historical split replay. All identities and receipts are synthetic."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.split_release import execute_split_release, preview_split_release
from music_brain.matching.uploads import private_video_owners
from music_brain.sync.ytm_private import playlist_uploads

SCOPE = "playlist:list"
LABELS = dict(artist="Example", title="Song (Live)", album="Tour 1999", duration_ms=201000)


def _seed(db, n, split):
    cid, catalog, library = f"original-{n}", f"1200{n}", f"i.apple{n}"
    video, handle = f"v{n:010d}", f"set-{n}"
    selected = [("ytm", video)]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES(?)", (cid,))
        conn.execute("INSERT OR IGNORE INTO playlists(playlist_id,name) VALUES('list','List')")
        for provider, key, track_handle in (
            ("apple", catalog, library), ("ytm", video, "sharedOpaqueKey1"),
        ):
            raw = dict(LABELS, canonical_id=cid, provider=provider, catalog_id=key,
                       library_item_id=track_handle)
            if provider == "ytm":
                raw.update(source_type="upload", explicit=False, duration_ms=203000)
            else:
                raw.update(isrc="USABC1234567", explicit=None)
            conn.execute("""
                INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,
                    raw_json) VALUES(?,?,?,?,?)
            """, (cid, provider, key, track_handle, json.dumps(raw)))
        item = conn.execute("""
            INSERT INTO playlist_items(playlist_id,canonical_id,position)
            VALUES('list',?,?)
        """, (cid, n - 1)).lastrowid
        for provider, key, remote_handle in (("apple", catalog, library), ("ytm", video, handle)):
            conn.execute("""
                INSERT OR IGNORE INTO playlist_provider_map
                    (playlist_id,provider,provider_playlist_id)
                VALUES('list',?,?)
            """, (provider, provider))
            conn.execute("""
                INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
                VALUES(?,?,?)
            """, (item, provider, provider + ":" + remote_handle))
            for name in (SCOPE, "live:" + SCOPE):
                old = conn.execute(
                    "SELECT snapshot_json FROM sync_snapshots WHERE provider=? AND scope=?",
                    (provider, name),
                ).fetchone()
                rows = json.loads(old[0])["items"] if old else []
                rows.append(dict(canonical_id=cid, item_id=item, position=len(rows),
                                 library_item_id=remote_handle, catalog_id=key))
                _write_snapshot(conn, provider, name, {"items": rows}, utcnow())
        _write_snapshot(conn, "apple", "apple_library", [
            dict(canonical_id=cid, catalog_id=catalog, library_item_id=library)
        ], utcnow())
        if split:
            preview = preview_split_release(conn, cid, selected)
    new = cid
    if split:
        result = execute_split_release(
            db, cid, selected, expected_split_revision=preview["split_revision"]
        )
        new = result["new_canonical_id"]
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='upload' WHERE canonical_id IN (?,?)",
                     (cid, new))
        conn.execute("""UPDATE track_provider_map SET raw_json=json_set(raw_json,
                     '$.source_type','upload','$.apple_cloud_status','Matched')
                     WHERE canonical_id=? AND provider='apple'""", (cid,))
        pin = dict(canonical_id=cid, binding_canonical_id=new, provider_item_id="ytm:" + handle,
                   catalog_id=video)
        conn.execute("UPDATE playlist_items SET provider_item_meta_json=? WHERE id=?", (
            json.dumps(dict(live=True, apple_ownership_ambiguous=True, ytm_private=pin)), item
        ))
    return video, cid


@pytest.mark.parametrize("split", [True, False])
def test_pinned_uploads_with_shared_receipts(tmp_path, split):
    db = init_db(tmp_path / "synthetic.sqlite")
    owners = dict(_seed(db, n, split) for n in (1, 2))
    with db.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        proof = playlist_uploads(conn, {SCOPE: None}, private_video_owners(conn))[SCOPE]
        assert len(proof) == 2
        if not split:
            assert private_video_owners(conn) == owners
            assert all(i.pinned and i.binding == i.logical for i in proof.values())
