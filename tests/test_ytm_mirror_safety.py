"""The source, and only the source, can supply a removal or a missing catalog track."""

import pytest

from music_brain.db import init_db
from music_brain.sync.catalog_lookup import _missing_work
from tests.test_playlist_removal_holds import FILLERS, _seed


@pytest.fixture
def mirror(tmp_path):
    db = init_db(tmp_path / "mirror.db")
    _seed(db, jazz_tombstone=False)
    with db.transaction() as conn:
        conn.execute("UPDATE playlists SET sync_mode='ignored'")
        conn.execute("UPDATE playlists SET sync_mode='from_ytm' WHERE playlist_id='pl_jazz'")
        conn.execute("UPDATE playlist_provider_map SET is_owner=0 WHERE provider='ytm'")
    return db


def test_mirror_catalog_backfill_only_uses_youtube_members(mirror):
    with mirror.transaction() as conn:
        conn.execute("DELETE FROM likes")
        conn.execute("DELETE FROM sync_snapshots WHERE scope IN ('likes','live:likes')")
        conn.execute("DELETE FROM track_provider_map WHERE provider='spotify'")
        conn.execute(
            "DELETE FROM playlist_item_provider_map WHERE provider='ytm' AND playlist_item_id IN "
            "(SELECT id FROM playlist_items WHERE canonical_id='A')"
        )
    jobs = _missing_work(mirror, ["spotify"], "all_two_way", False)
    assert {r["canonical_id"] for r in jobs["spotify"]} == set(FILLERS)
