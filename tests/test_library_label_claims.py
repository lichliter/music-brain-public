"""Offline Library display checks for stale and sparse Apple label indexes."""

import hashlib
import json
from contextlib import contextmanager

import pytest

from music_brain.db import init_db
from music_brain.matching.queries import search_tracks

_SPARSE = {
    "provider": "apple",
    "canonical_id": "owner",
    "catalog_id": "123",
    "library_item_id": "i.song",
    "title": "Café",
    "duration_ms": 123456,
}
_UPLOAD = {
    "catalog_id": "i.song",
    "library_id": "i.song",
    "apple_library_only": True,
    "source_kind": "upload",
}


@pytest.fixture(autouse=True)
def labels_only(monkeypatch):
    """Without a label the page falls back to Apple's own mark. These tests are about the labels."""
    monkeypatch.setattr("music_brain.matching.queries._apple_file_kind", lambda *_: None)


@pytest.fixture
def db(tmp_path):
    db = init_db(tmp_path / "library.db")
    (tmp_path / "metadata").mkdir(mode=0o700)
    return db


def _add(db, raw=_SPARSE, *, source="catalog", owner="owner", catalog="123", handle="i.song"):
    payload = json.dumps(raw, ensure_ascii=False) if isinstance(raw, dict) else raw
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id,source_type) VALUES(?,?)", (owner, source))
        conn.execute(
            """INSERT INTO track_provider_map
               (canonical_id,provider,catalog_id,library_item_id,raw_json)
               VALUES (?,'apple',?,?,?)""",
            (owner, catalog, handle, payload),
        )


def _index(db):
    # Intentionally index even ineligible rows to exercise the independent reader guards.
    doc = {"format": "apple-cloud-labels-v1", "labels": {}}
    with db.connect() as conn:
        for row in conn.execute("""
            SELECT id, canonical_id, catalog_id, library_item_id, raw_json
            FROM track_provider_map WHERE provider='apple'
        """):
            data = json.dumps([doc["format"], *row], ensure_ascii=False).encode()
            doc["labels"][hashlib.sha256(data).hexdigest()] = "Matched"
    payload = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    doc["checksum"] = hashlib.sha256(payload).hexdigest()
    file = db.db_path.parent / "metadata" / "apple-cloud-labels.json"
    file.touch(mode=0o600)
    file.write_text(json.dumps(doc))


def _badges(db, **filters):
    return {
        t["canonical_id"]: p["apple_cloud_status"]
        for t in search_tracks(db, **filters)["tracks"]
        for p in t["providers"]
        if "apple_cloud_status" in p
    }


@pytest.mark.parametrize("raw", [{}, {"artist": "A", "album": " "}, {"album": "B", "artist": None}])
def test_sparse_catalog_only_page_keeps_source_and_url(db, raw):
    _add(db, _SPARSE | raw)
    _index(db)
    (track,) = search_tracks(db)["tracks"]
    (apple,) = track["providers"]
    assert apple["apple_cloud_status"] == "Matched"
    assert apple["provider_url"] == "https://music.apple.com/us/song/123"
    assert track["source_type"] == "catalog" and "apple_cloud_status" not in track
    assert "raw_json" not in json.dumps(track)


@pytest.mark.parametrize(
    "change",
    [
        {"artist": "A", "album": "B"},
        {"album": []},
        {"title": "   "},
        {"duration_ms": True},
        {"duration_ms": 1.5},
        {"duration_ms": 0},
        {"provider": "spotify"},
        {"canonical_id": "other"},
        {"catalog_id": "456"},
        {"library_item_id": "i.other"},
        {"source_type": None},
        {"other": [{"sourceKind": "purchase"}]},
        {"other": {"cloudStatus": None}},
        {"relationships": {"catalog": {"data": [{}]}}},
        {"source_kind": ""},
        {"apple_library_only": False},
        {"apple_cloud_status": "Apple Music"},
        {"apple_cloud_status": None},
        {"raw_metadata": {"appleCloudStatus": "Uploaded"}},
        {"_identity_conflict": True},
        {"copy_conflict": True},
        {"raw_metadata": {"copyConflict": True}},
        {"some_rows": [{"copyConflict": True}]},
        {"verified": None},
        {"representation": "fallback"},
        {"like_claims": [False]},
        {"attributes": {"playParams": {"id": "i.wrong"}}},
        {"relationships": {"catalog": {"data": [{"id": "456"}]}}},
    ],
)
def test_even_exact_digest_cannot_certify_invalid_sparse_rows(db, change):
    _add(db, _SPARSE | change)
    _index(db)
    assert _badges(db) == {}


def test_another_copy_with_the_same_title_invalidates_sparse_label(db):
    _add(db)
    _index(db)
    assert _badges(db) == {"owner": "Matched"}
    _add(
        db,
        '{"title":" CAFE\\u0301 ", "other":1, "other":2}',
        owner="another",
        catalog="456",
        handle="i.another",
    )
    assert _badges(db, q="owner") == {}


def test_conflict_also_prevents_upload_badge_from_export(db):
    _add(db, _UPLOAD | {"copy_conflict": True}, source="upload", catalog="i.song")
    _index(db)
    assert _badges(db) == {}


def test_broken_title_elsewhere_only_hides_sparse_badges(db):
    _add(db)
    _add(
        db,
        _UPLOAD | {"catalog_id": "i.up", "library_id": "i.up"},
        source="upload",
        owner="upload",
        catalog="i.up",
        handle="i.up",
    )
    _index(db)
    assert _badges(db) == {"owner": "Matched", "upload": "Matched"}
    _add(db, '{"title":"Café"', owner="broken", catalog="456", handle="i.broken")
    assert _badges(db) == {"upload": "Matched"}


@pytest.mark.parametrize(
    "payload", [None, "{", "[]", '{"a":NaN}', json.dumps(_SPARSE)[:-1] + ',"catalog_id":"123"}']
)
def test_malformed_or_duplicate_json_cannot_attest(db, payload):
    _add(db, payload)
    _index(db)
    assert _badges(db) == {}


@pytest.mark.parametrize("catalog,handle", [("0", "i.song"), ("-1", "i.song"), ("123", "bad")])
def test_invalid_physical_ids(db, catalog, handle):
    raw = dict(_SPARSE, catalog_id=catalog, library_item_id=handle)
    _add(db, raw, catalog=catalog, handle=handle)
    _index(db)
    assert _badges(db) == {}


@pytest.mark.parametrize("source", [None, "local", "upload"])
def test_catalog_source_is_explicit_even_if_library_defaults_null_to_catalog(db, source):
    _add(db)
    _index(db)
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type=?", (source,))
    assert _badges(db) == {}


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("upload", [False, True])
@pytest.mark.parametrize(
    "claim",
    [
        {"library_id": "i.song"},
        {"id": "i.song"},
        {"appleLibraryItemId": "i.song"},
        {"raw_metadata": {"librarySongId": "i.song"}},
        {"logicalCanonicalID": "owner"},
        {"binding_canonical_id": "owner"},
        {"canonical_id": "owner"},
        {"attributes": {"playParams": {"catalogId": "i.song"}}},
        {"like_claims": [{"historical_library_item_id": "i.song"}, {"verified": False}]},
        '{"library_id":"i.song","library_id":"i.different"}',
    ],
)
def test_off_page_raw_claim_vetoes_previously_valid_label(db, alias, upload, claim):
    if upload:
        _add(db, _UPLOAD, source="upload", catalog="i.song")
    else:
        _add(db)
    _index(db)
    assert _badges(db, q="owner") == {"owner": "Matched"}
    table = "track_provider_aliases" if alias else "track_provider_map"
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES ('other')")
        conn.execute(
            f"""INSERT INTO {table}(canonical_id,provider,catalog_id,library_item_id,raw_json)
                VALUES ('other','apple','456','i.new',?)""",
            (claim if isinstance(claim, str) else json.dumps(claim),),
        )
    assert _badges(db, q="owner") == {}


@pytest.mark.parametrize(
    "catalog,handle,raw",
    [
        ("i.song", None, "{"),
        ("123", "i.new", None),
        ("456", "i.song", "[]"),
        ("456", None, '{"apple_catalog_id":"123"}'),
        ("456", None, '{"physicalCatalogId":"123"}'),
        ("456", None, '{"relationships":{"catalog":{"data":[{"id":"123"}]}}}'),
    ],
)
def test_stale_catalog_and_column_claims(db, catalog, handle, raw):
    _add(db)
    _index(db)
    _add(db, raw, owner="different", catalog=catalog, handle=handle)
    assert _badges(db) == {}


def test_alias_veto_and_direct_status_are_independent(db):
    _add(db)
    _index(db)
    with db.transaction() as conn:
        conn.execute("""
            INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
            VALUES ('owner','apple','456','{"apple_cloud_status":"Purchased"}')
        """)
    assert _badges(db) == {}
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET raw_json=?",
            (json.dumps(dict(_SPARSE, apple_cloud_status="Uploaded")),),
        )
    _index(db)
    (track,) = search_tracks(db)["tracks"]
    (apple,) = track["providers"]
    assert apple["apple_cloud_status"] == "Uploaded"
    assert apple["aliases"][0]["apple_cloud_status"] == "Purchased"


def test_one_scan_for_hits_no_scan_for_misses_or_unrelated_rows(db, monkeypatch):
    _add(db)
    _add(
        db,
        {"artist": {"id": "i.song"}, "relationships": {"albums": {"data": [{"id": "123"}]}}},
        owner="ordinary",
        catalog="456",
        handle=None,
    )
    _add(
        db,
        _UPLOAD | {"catalog_id": "i.up", "library_id": "i.up"},
        source="upload",
        owner="upload",
        catalog="i.up",
        handle="i.up",
    )
    _index(db)
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES ('other')")
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,status)
            VALUES ('other','apple','789','i.song','unavailable'),
                   ('other','spotify','123','i.song','active')
        """)
    scans = []
    connect = db.connect

    @contextmanager
    def traced():
        with connect() as conn:
            conn.set_trace_callback(lambda sql: scans.append(" ".join(sql.split())))
            yield conn

    monkeypatch.setattr(db, "connect", traced)
    query = "FROM track_provider_bindings WHERE provider='apple' AND status='active'"
    assert _badges(db, q="ordinary") == {}
    assert not any(query in sql for sql in scans)
    assert _badges(db) == {"owner": "Matched", "upload": "Matched"}
    assert sum(query in sql for sql in scans) == 1
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET raw_json=raw_json || ' '")
    assert _badges(db) == {}
    assert sum(query in sql for sql in scans) == 1


def test_multiple_hits_only_disputed_copies_are_withheld(db):
    _add(db)
    _add(
        db,
        dict(_SPARSE, title="Second", canonical_id="second", catalog_id="456"),
        owner="second",
        catalog="456",
    )
    _add(
        db,
        dict(
            _SPARSE,
            title="Third",
            canonical_id="third",
            catalog_id="789",
            library_item_id="i.third",
        ),
        owner="third",
        catalog="789",
        handle="i.third",
    )
    _index(db)
    assert _badges(db) == {"third": "Matched"}
    with db.transaction() as conn:
        conn.execute("""
            UPDATE track_provider_map SET raw_json='{"apple_cloud_status":"Purchased"}'
            WHERE canonical_id='second'
        """)
    assert _badges(db) == {"second": "Purchased", "third": "Matched"}
