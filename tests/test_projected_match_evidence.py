"""Membership projections must not become recording evidence.

A held, injected, ambiguous, or likes-only YouTube handle can carry the
replacement's title. Indexing and planning still use the real read, or the
stored recording when that is the only genuine copy.
"""

import json

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.sync.live_plan import index_fresh_tracks

_KEPT = ("trk_a", "trk_b", "trk_c")


def _song(
    provider,
    catalog,
    title,
    *,
    handle=None,
    isrc=None,
    album="Album",
    duration=180000,
    projected=False,
):
    return RemoteTrack(
        provider=provider,
        catalog_id=catalog,
        library_item_id=handle,
        artist="Artist",
        title=title,
        album=album,
        duration_ms=duration,
        isrc=isrc,
        raw_metadata={"ytm_swap_projected": True} if projected else {},
    )


def _seed(conn):
    rows = (
        ("trk_a", "Alpha", "Album", 180000, "USAAA0000001", "yt-a"),
        ("trk_b", "Bravo", "Second", 150000, "USBRV0000003", "yt-bravo"),
        ("trk_c", "Distinct", "Third", 140000, "USCCC0000004", "yt-c"),
    )
    for cid, title, album, duration, isrc, catalog in rows:
        conn.execute(
            """
            INSERT INTO tracks (
                canonical_id, display_artist, display_title, display_album, duration_ms,
                source_type, isrc
            ) VALUES (?, 'Artist', ?, ?, ?, 'catalog', ?)
            """,
            (cid, title, album, duration, isrc),
        )
        raw = json.dumps(
            {
                "album": album,
                "artist": "Artist",
                "duration_ms": duration,
                "isrc": isrc,
                "title": title,
            },
            sort_keys=True,
        )
        conn.execute(
            """
            INSERT INTO track_provider_map (
                canonical_id, provider, catalog_id, status, match_tier, raw_json
            ) VALUES (?, 'ytm', ?, 'active', 'isrc', ?)
            """,
            (cid, catalog, raw),
        )
        conn.execute("INSERT INTO likes (canonical_id, is_liked) VALUES (?, 1)", (cid,))
    conn.execute(
        "INSERT INTO playlists (playlist_id, name, sync_mode) VALUES ('pl', 'Owned', 'two_way')"
    )
    conn.execute(
        """
        INSERT INTO playlist_provider_map (playlist_id, provider, provider_playlist_id, is_owner)
        VALUES ('pl', 'ytm', 'PL', 1)
        """
    )
    items = {}
    for position, cid, _catalog, handle in (
        (0, "trk_a", "yt-a", "set-1"),
        (1, "trk_c", "yt-c", "set-c"),
    ):
        items[cid] = conn.execute(
            "INSERT INTO playlist_items (playlist_id, canonical_id, position) VALUES ('pl', ?, ?)",
            (cid, position),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO playlist_item_provider_map (playlist_item_id, provider, provider_item_id)
            VALUES (?, 'ytm', ?)
            """,
            (items[cid], f"PL:{handle}"),
        )
    now = utcnow()
    likes = [
        {"canonical_id": cid, "catalog_id": catalog, "library_item_id": None}
        for cid, _title, _album, _duration, _isrc, catalog in rows
    ]
    playlist = {
        "items": [
            {
                "position": 0,
                "item_id": items["trk_a"],
                "canonical_id": "trk_a",
                "catalog_id": "yt-a",
                "library_item_id": "set-1",
            },
            {
                "position": 1,
                "item_id": items["trk_c"],
                "canonical_id": "trk_c",
                "catalog_id": "yt-c",
                "library_item_id": "set-c",
            },
        ]
    }
    for scope in ("likes", "live:likes"):
        _write_snapshot(conn, "ytm", scope, likes, now)
    for scope in ("playlist:pl", "live:playlist:pl"):
        _write_snapshot(conn, "ytm", scope, playlist, now)
    return items


def _db(tmp_path):
    db = init_db(tmp_path / "evidence.sqlite")
    with db.transaction() as conn:
        _seed(conn)
    return db


def _library(conn, catalog):
    return conn.execute(
        """
        SELECT canonical_id, match_tier FROM track_provider_map
        WHERE provider=? AND catalog_id=?
        """,
        (catalog[0], catalog[1]),
    ).fetchone()


def _assert_kept(conn):
    for cid, title, isrc in (
        ("trk_a", "Alpha", "USAAA0000001"),
        ("trk_b", "Bravo", "USBRV0000003"),
        ("trk_c", "Distinct", "USCCC0000004"),
    ):
        row = conn.execute(
            "SELECT display_title, isrc FROM tracks WHERE canonical_id=?", (cid,)
        ).fetchone()
        assert tuple(row) == (title, isrc)
        liked = conn.execute(
            "SELECT is_liked, deleted_at FROM likes WHERE canonical_id=?", (cid,)
        ).fetchone()
        assert tuple(liked) == (1, None)
    raw = conn.execute(
        "SELECT raw_json FROM track_provider_map WHERE provider='ytm' AND catalog_id='yt-a'"
    ).fetchone()[0]
    assert "Beta" not in raw and "USBBB0000002" not in raw
    assert conn.execute(
        "SELECT canonical_id FROM playlist_items WHERE deleted_at IS NOT NULL"
    ).fetchall() == []
    beta = _library(conn, ("spotify", "sp-beta"))
    if beta is not None:
        assert beta["canonical_id"] not in _KEPT
    assert _library(conn, ("ytm", "yt-a"))["canonical_id"] == "trk_a"
    assert _library(conn, ("ytm", "yt-bravo"))["canonical_id"] == "trk_b"
    assert _library(conn, ("ytm", "yt-c"))["canonical_id"] == "trk_c"
    assert not conn.execute(
        """
        SELECT 1 FROM review_queue
        WHERE canonical_id IN ('trk_a', 'trk_b', 'trk_c')
          AND (source_track_json LIKE '%sp-beta%' OR candidates_json LIKE '%sp-beta%'
               OR source_track_json LIKE '%yt-b%' OR candidates_json LIKE '%yt-b%')
        """
    ).fetchone()


def test_projected_only_call_does_not_invent_a_recording(tmp_path):
    ghost = _song(
        "ytm",
        "yt-a",
        "Beta",
        handle="set-1",
        isrc="USBBB0000002",
        album="Other",
        duration=200000,
        projected=True,
    )
    missing = _song(
        "ytm",
        "yt-missing",
        "Ghost",
        handle="set-missing",
        isrc="USBBB0000002",
        album="Other",
        duration=200000,
        projected=True,
    )
    db = _db(tmp_path)
    with db.transaction() as conn:
        before = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
        added = set()
        owners = index_fresh_tracks(
            conn,
            {"ytm": {"playlist:pl": [missing, ghost], "likes": [ghost]}},
            added=added,
        )
        assert owners["ytm", "yt-a"] == "trk_a"
        assert ("ytm", "yt-missing") not in owners
        assert ("spotify", "sp-beta") not in owners
        assert added == set()
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == before
        _assert_kept(conn)
