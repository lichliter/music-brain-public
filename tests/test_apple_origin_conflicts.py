"""A verified Apple handle can veto a read even when its own scope is hidden."""

from types import SimpleNamespace

import pytest

from music_brain.db import init_db
from music_brain.sync import catalog_lookup
from tests.catalog_rows import catalog_index
from tests.test_apple_origin_matching import _CHANGED, _IDS, _seed, _track


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog_lookup, "load_apple_upload_ids", frozenset)
    return init_db(tmp_path / "conflicts.db")


def _apple_slots(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT * FROM track_provider_bindings WHERE provider='apple' ORDER BY id"
    )]


def test_lookup_preserves_inactive_apple_slot_and_allows_a_public_peer(db):
    origin = "Uploaded"
    _seed(db, "catalog", origin, peer="spotify")
    with db.transaction() as conn:
        conn.execute("""
            UPDATE track_provider_map SET status='unavailable', updated_at=datetime('now','-9 days')
            WHERE provider='apple'
        """)
        original = _apple_slots(conn)
        for force in (False, True):
            work = catalog_lookup.lookup_work(
                conn, ["apple", "ytm"], "all_two_way", force, ["saved"], select_only=force
            )
            assert not work["apple"]
            assert [row["canonical_id"] for row in work["ytm"]] == ["saved"]
    progress = catalog_lookup.LookupProgress("all_two_way", total=2)
    for provider in ("apple", "ytm"):
        candidate = _track(provider, catalog_id=_CHANGED if provider == "apple" else _IDS["ytm"])
        result = catalog_lookup._checkpoint(
            db, SimpleNamespace(provider=provider, guard=lambda: None),
            {"canonical_id": "saved"}, [candidate], "isrc", progress, None,
        )
        assert result == (candidate if provider == "ytm" else None)
    with db.connect() as conn:
        assert _apple_slots(conn) == original
        assert catalog_index(conn)["ytm", _IDS["ytm"]] == "saved"
