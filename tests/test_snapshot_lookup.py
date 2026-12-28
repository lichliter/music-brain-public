"""Equivalence of bulk snapshot identity and single lookups."""

import json

from music_brain.db import init_db
from music_brain.sync.snapshots import (
    _like_payload,
    inherit_playlist_item_ids,
    resolve_snapshot_bindings,
    restore_legacy_playlist_owners,
)
from tests.playlist_fixtures import _seed


def test_snapshot_resolution_batches_and_preserves_legacy_ids(settings):
    db = init_db(settings.db_path)
    size = 1005
    with db.transaction() as conn:
        conn.executemany(
            "INSERT INTO tracks (canonical_id) VALUES (?)",
            ((f"t{i}",) for i in range(size)),
        )
        conn.executemany(
            "INSERT INTO track_provider_map (canonical_id, provider, catalog_id) "
            "VALUES (?, 'apple', ?)",
            ((f"t{i}", f"a{i}") for i in range(size - 1)),
        )
        # A legacy duplicate: the original point lookup selects the oldest map.
        conn.execute(
            "INSERT INTO track_provider_map (canonical_id, provider, catalog_id) "
            "VALUES (?, 'apple', 'a0')",
            (f"t{size - 1}",),
        )
        payload = [
            {"catalog_id": f"a{i}", "canonical_id": "pre-merge"} for i in range(size - 1)
        ] + [
            {"catalog_id": "a0", "canonical_id": "t1", "library_item_id": "i.duplicate"},
            {"catalog_id": "retired", "canonical_id": "t1"},
            {"catalog_id": [], "canonical_id": "t2"},
            {"catalog_id": "retired", "canonical_id": "gone"},
            {"catalog_id": False, "canonical_id": {}},
            None,
        ]
        conn.execute(
            "INSERT INTO sync_snapshots (provider, scope, snapshot_json, snapshot_hash) "
            "VALUES ('apple', 'likes', ?, 'synthetic')",
            (json.dumps(payload),),
        )
        queries = []
        conn.set_trace_callback(queries.append)
        saved = _like_payload(conn, "apple", "likes", require_complete=True)
        bindings = resolve_snapshot_bindings(conn, "apple", saved, require_recording=True)
        assert len(queries) <= 5  # One snapshot read and four batches of identities.
        assert saved == payload
        assert saved[-6]["library_item_id"] == "i.duplicate"
        assert bindings == [
            *((f"t{i}", f"a{i}") for i in range(size - 1)),
            ("t0", "a0"),
            ("t1", "retired"),
            ("t2", None),
            (None, "retired"),
            (None, None),
            (None, None),
        ]


def test_legacy_positional_receipts_keep_distinct_occurrences(settings):
    with init_db(settings.db_path).transaction() as conn:
        copies = _seed(conn, [(1, ("spotify",)), (1, ("spotify",))], pid="mix")["spotify"]
        entries = [{"catalog_id": row["catalog_id"]} for row in copies]
        restore_legacy_playlist_owners(conn, "spotify", "mix", entries, ["1", "1"])
        assert [row["item_id"] for row in entries] == [row["item_id"] for row in copies]


def test_inherit_playlist_item_ids_reserves_explicit_duplicate_receipts():
    old = [{"catalog_id": "s", "item_id": i} for i in (241, 329)]
    current = [{"catalog_id": "s", "item_id": 329}, {"catalog_id": "s"}, {"catalog_id": "s"}]
    inherit_playlist_item_ids("spotify", current, old)
    assert [row.get("item_id") for row in current] == [329, 241, None]
