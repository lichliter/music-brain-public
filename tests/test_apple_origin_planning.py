"""An Apple upload conflict can outlive the only read carrying the library handle."""


import pytest

from music_brain.db import init_db
from music_brain.ingest.models import RemoteTrack
from music_brain.sync import catalog_lookup, live_plan
from tests.catalog_rows import catalog_index
from tests.test_apple_origin_matching import _CHANGED, _HANDLE, _IDS, _seed, _track

_SCOPE = "playlist:pl_x"


@pytest.fixture(autouse=True)
def _no_upload_inventory(monkeypatch):
    monkeypatch.setattr(catalog_lookup, "load_apple_upload_ids", frozenset)


@pytest.fixture
def db(tmp_path):
    db = init_db(tmp_path / "music_brain.db")
    _seed(db, "upload")
    public = _track("apple", catalog_id=_CHANGED, library_item_id="i.public")
    with db.transaction() as conn:
        live_plan.index_fresh_tracks(conn, {"apple": {"apple_library": [public]}})
    return db


def _claim(catalog=_CHANGED):
    return RemoteTrack(provider="apple", catalog_id=catalog, library_item_id=_HANDLE)


def test_only_a_projected_peer_cannot_bind_a_disputed_apple_owner(db):
    fresh = {
        "apple": {"likes": [], _SCOPE: [_claim()]},
        "spotify": {"likes": [_track("spotify")]}, "ytm": {"likes": []},
    }
    with db.transaction() as conn:
        touched = set()
        live_plan.index_fresh_tracks(conn, fresh, added=touched)
        assert not touched
        assert ("spotify", _IDS["spotify"]) not in catalog_index(conn)
