"""Apple cloud provenance belongs to the saved copy, even with a public catalog ID."""

import json
from types import SimpleNamespace

import pytest

from music_brain.db import init_db
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.matching import uploads
from music_brain.matching.matcher import apply_dumps
from music_brain.routine.adoption import CatalogConflict
from music_brain.sync import catalog_lookup, live_plan
from tests.catalog_rows import catalog_index

_SONG = dict(
    artist="Singer", title="Song", album="Release", duration_ms=180_000,
    isrc="USABC1234567", artwork_url="https://is1-ssl.mzstatic.com/cover.jpg",
)
_IDS = {"apple": "123456789", "spotify": "s" * 22, "ytm": "y" * 11}
_HANDLE = "i.saved"
_CHANGED = "246813579"


@pytest.fixture(autouse=True)
def _no_upload_inventory(monkeypatch):
    monkeypatch.setattr(catalog_lookup, "load_apple_upload_ids", frozenset)


def _track(provider, **fields):
    song = dict(_SONG, provider=provider, catalog_id=_IDS[provider])
    return RemoteTrack(**(song | fields))


def _seed(db, source, status="Matched", *, peer=None):
    """Model an in-place migration or a mixed owner still awaiting a split."""
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO tracks(canonical_id, source_type, display_artist, display_title,
                   display_album, duration_ms, isrc, artwork_url)
               VALUES ('saved', :source, :artist, :title, :album, :duration_ms, :isrc, :artwork_url)
            """,
            dict(_SONG, source=source),
        )
        raw = dict(_SONG, catalog_id=_IDS["apple"], library_item_id=_HANDLE)
        if status:
            raw.update(source_type="upload", apple_cloud_status=status)
        conn.execute(
            """INSERT INTO track_provider_map(canonical_id, provider, catalog_id,
                   library_item_id, match_tier, raw_json)
               VALUES ('saved','apple',?,?, 'strict_meta',?)""",
            (_IDS["apple"], _HANDLE, json.dumps(raw)),
        )
        if peer:
            raw = dict(_SONG, catalog_id=_IDS[peer])
            if source == "upload":
                raw.update(source_type="upload", origin="paired")
            conn.execute(
                """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
                   VALUES ('saved',?,?,?)""",
                (peer, _IDS[peer], json.dumps(raw)),
            )
        return _saved(conn)


def _saved(conn):
    return [
        tuple(row) for row in conn.execute(
            """SELECT t.source_type, m.provider, m.catalog_id, m.library_item_id, m.match_tier,
                      m.raw_json FROM tracks t JOIN track_provider_map m USING(canonical_id)
               WHERE canonical_id='saved' AND m.status='active' ORDER BY m.provider"""
        )
    ]


def _verified_copy(db, *, alias=False, peer=None):
    _seed(db, "catalog" if alias or peer else "upload", peer=peer)
    with db.transaction() as conn:
        if alias:
            conn.execute("""
                UPDATE track_provider_map SET catalog_id='456', library_item_id='i.two',
                    raw_json=NULL WHERE provider='apple'
            """)
            conn.execute(
                """INSERT INTO track_provider_aliases
                       (canonical_id,provider,catalog_id,library_item_id,raw_json)
                   VALUES ('saved','apple',?,?,?)""",
                (_IDS["apple"], _HANDLE, json.dumps({"apple_cloud_status": "Purchased"})),
            )
        return _apple_bindings(conn)


def _apple_bindings(conn):
    return [tuple(row) for row in conn.execute("""
        SELECT id,canonical_id,catalog_id,library_item_id,raw_json FROM track_provider_bindings
        WHERE provider='apple' ORDER BY id
    """)]


def _reserved_file(conn):
    return tuple(conn.execute("""
        SELECT * FROM track_provider_map WHERE canonical_id='saved' AND provider='apple'
    """).fetchone())


@pytest.mark.parametrize(
    "status,mode", [("needs_review", "empty_audit"), ("unavailable", "adoption")]
)
def test_apple_file_without_a_catalog_number_still_reserves_its_handle(tmp_path, status, mode):
    db = init_db(tmp_path / "db")
    _seed(db, "catalog", "Purchased", peer="spotify")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET catalog_id=NULL,status=? WHERE provider='apple'",
            (status,),
        )
        original = _reserved_file(conn)
    claim = _track("apple", catalog_id=_CHANGED, library_item_id=_HANDLE)
    if mode.endswith("audit"):
        tracks = [] if mode == "empty_audit" else [claim]
        apple = ProviderDump(provider="apple", liked_tracks=tracks)
        assert not apply_dumps(db, {"apple": apple}).likes["apple"]
    else:
        playlist = RemotePlaylist(
            provider="apple", provider_playlist_id="p.new", name="New", is_owner=True,
            tracks=[claim],
        )
        with pytest.raises(CatalogConflict), db.transaction() as conn:
            from music_brain.matching.matcher import guard_apple_playlist_handles

            guard_apple_playlist_handles(conn, playlist.tracks)
    with db.connect() as conn:
        assert _reserved_file(conn) == original
        assert ("apple", _CHANGED) not in catalog_index(conn)
        assert not conn.execute("SELECT 1 FROM playlist_items").fetchone()


def test_unavailable_apple_file_is_not_an_open_slot_for_another_handle(tmp_path):
    db = init_db(tmp_path / "db")
    _seed(db, "catalog", "Matched", peer="spotify")
    other = _track("apple", catalog_id=_CHANGED, library_item_id="i.new")
    with db.transaction() as conn:
        conn.execute("""
            UPDATE track_provider_map SET catalog_id=NULL,status='unavailable'
            WHERE provider='apple'
        """)
        original = _reserved_file(conn)
    playlist = RemotePlaylist(
        provider="apple", provider_playlist_id="p.new", name="New", is_owner=True,
        tracks=[other],
    )
    with db.transaction() as conn:
        assert live_plan.index_fresh_tracks(conn, {"apple": {"playlist:p.new": playlist.tracks}})
    with db.connect() as conn:
        assert _reserved_file(conn) == original
        assert catalog_index(conn)["apple", other.catalog_id] != "saved"
        assert catalog_index(conn)["spotify", _IDS["spotify"]] == "saved"


@pytest.mark.parametrize("origin,peer", [("Matched", "private"), ("Matched", "ytm")])
def test_lookup_after_apple_file_retirement_needs_an_independent_public_peer(
    tmp_path, origin, peer,
):
    db = init_db(tmp_path / "db")
    source = "ytm" if peer in {"private", "inactive"} else peer
    _seed(db, "catalog", origin, peer=source)
    target = "ytm" if source == "spotify" else "spotify"
    allowed = peer in {"spotify", "ytm"}
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET status='unavailable' WHERE provider='apple'")
        if peer == "private":
            conn.execute("""UPDATE track_provider_map SET raw_json=json_set(
                raw_json,'$.source_type','upload') WHERE provider='ytm'""")
        original = _reserved_file(conn)
        for select_only in (False, True):
            work = catalog_lookup.lookup_work(
                conn, ["apple", target], "all_two_way", True, ["saved"], select_only=select_only,
            )
            assert not work["apple"]
            assert bool(work[target]) == allowed
        if allowed:
            # The only corroborating identity can disappear during the search.
            conn.execute("DELETE FROM track_provider_map WHERE provider=?", (source,))
        assert not catalog_lookup._lookup_slot_free(conn, "saved", target, active=True)
    candidate = _track(target)
    assert catalog_lookup._checkpoint(
        db, SimpleNamespace(provider=target, guard=lambda: None), {"canonical_id": "saved"},
        [candidate], "isrc", catalog_lookup.LookupProgress("all_two_way", total=1), None,
    ) is None
    with db.connect() as conn:
        assert _reserved_file(conn) == original
        assert not conn.execute(
            "SELECT 1 FROM track_provider_map WHERE provider=?", (target,)
        ).fetchone()
        assert not conn.execute("SELECT 1 FROM review_queue").fetchone()


def test_uncorroborated_peer_cannot_authorize_lookup_from_an_apple_file(tmp_path):
    raw = '{"catalog_id":"different"}'
    db = init_db(tmp_path / "db")
    _seed(db, "catalog", "Purchased", peer="ytm")
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET status='needs_review' WHERE provider='apple'")
        conn.execute("UPDATE track_provider_map SET raw_json=? WHERE provider='ytm'", (raw,))
        work = catalog_lookup.lookup_work(conn, ["spotify"], "all_two_way", True, ["saved"])
        assert not work["spotify"]
        assert not catalog_lookup._lookup_slot_free(conn, "saved", "spotify", active=True)


@pytest.mark.parametrize("owner", ["held", "alias"])
def test_offline_pairing_respects_apple_handles_on_numeric_copies(tmp_path, owner):
    db = init_db(tmp_path / "offline.db")
    before = _verified_copy(db, alias=owner == "alias", peer="spotify" if owner == "held" else None)
    handle = "i.different" if owner == "unclaimed" else _HANDLE
    song = dict(_SONG, id=handle, source_kind="upload")
    video = dict(_SONG, id=_IDS["ytm"], source_type="upload")
    with db.transaction(immediate=True) as conn:
        conn.execute("""
            INSERT INTO tracks(canonical_id,source_type,display_artist,display_title,
                               display_album,duration_ms)
            VALUES ('video','upload',:artist,:title,:album,:duration_ms)
        """, _SONG)
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,match_tier,raw_json)
            VALUES ('video','ytm',?,'strict_meta',?)
        """, (video["id"], json.dumps(video)))
        conn.execute("INSERT INTO playlists(playlist_id,name,sync_mode) VALUES ('p','P','two_way')")
        conn.execute("INSERT INTO playlist_items(playlist_id,canonical_id,position) "
                     "VALUES ('p','video',0)")
        assert not uploads.bind_library_twin(conn, "video", song)
        assert _apple_bindings(conn) == before


@pytest.mark.parametrize("status", ["needs_review", "unavailable"])
def test_local_matches_cannot_replace_an_inactive_apple_file(tmp_path, status):
    db = init_db(tmp_path / "local.db")
    _seed(db, "upload", "Purchased", peer="ytm")
    song = dict(_SONG, id="i.different", source_kind="purchase")
    with db.transaction(immediate=True) as conn:
        conn.execute("UPDATE track_provider_map SET status=? WHERE provider='apple'", (status,))
        conn.execute("INSERT INTO playlists(playlist_id,name,sync_mode) VALUES ('p','P','two_way')")
        conn.execute("INSERT INTO playlist_items(playlist_id,canonical_id,position) "
                     "VALUES ('p','saved',0)")
        before = _apple_bindings(conn)
        assert not uploads.bind_library_twin(conn, "saved", song)
        assert _apple_bindings(conn) == before
        assert conn.execute("SELECT status FROM track_provider_map "
                            "WHERE provider='apple'").fetchone()[0] == status


def test_conflicting_read_keeps_the_last_good_apple_receipts(tmp_path):
    db = init_db(tmp_path / "db")
    original = _verified_copy(db)
    saved = _track("apple", library_item_id=_HANDLE)
    playlist = RemotePlaylist(
        provider="apple", provider_playlist_id="p.list", name="List", is_owner=True,
        tracks=[saved],
    )
    apple = ProviderDump(provider="apple", playlists=[playlist], liked_tracks=[saved])
    assert apply_dumps(db, {"apple": apple}).likes["apple"] == {"saved"}
    claim = _track("apple", catalog_id=_CHANGED, library_item_id=_HANDLE)
    apple.liked_tracks = [claim]
    playlist.tracks = [claim]
    apply_dumps(db, {"apple": apple})
    with db.connect() as conn:
        assert _apple_bindings(conn) == original
        receipts = conn.execute("""
            SELECT scope, snapshot_json, latest_read_complete FROM sync_snapshots
            WHERE provider='apple' AND scope!='apple_library'
        """).fetchall()
        assert len(receipts) == 2
        for scope, payload, complete in receipts:
            assert not complete
            rows = json.loads(payload)
            row, = rows if scope == "likes" else rows["items"]
            assert row["canonical_id"] == "saved"
            assert row["catalog_id"] == _IDS["apple"]
            assert row["library_item_id"] == _HANDLE
        assert conn.execute(
            "SELECT canonical_id FROM playlist_items WHERE deleted_at IS NULL"
        ).fetchone()[0] == "saved"


@pytest.mark.parametrize(
    "peer,missing,mode", [("ytm", "spotify", "routine"), ("ytm", "spotify", "manual")]
)
def test_mixed_owner_does_not_gain_a_public_peer_when_apple_is_absent(
    tmp_path, peer, missing, mode,
):
    db = init_db(tmp_path / "db")
    original = _seed(db, "catalog", peer=peer)
    fresh = {p: {"likes": [_track(p)]} for p in (peer, missing)}
    with db.transaction() as conn:
        live_plan.index_fresh_tracks(conn, fresh, routine=mode == "routine")
    with db.connect() as conn:
        assert _saved(conn) == original
        assert catalog_index(conn)[missing, _IDS[missing]] != "saved"


def test_audits_keep_private_pair_and_duplicate_playlist_membership(tmp_path):
    db = init_db(tmp_path / "db")
    original = _seed(db, "upload", "Purchased", peer="ytm")
    song = _track("apple", library_item_id=_HANDLE)
    playlist = RemotePlaylist(
        provider="apple", provider_playlist_id="p.list", name="List", is_owner=True,
        tracks=[song, song],
    )
    apple = ProviderDump(provider="apple", playlists=[playlist])
    ytm = ProviderDump(provider="ytm", liked_tracks=[_track("ytm", album="")])
    for dumps in (
        {"apple": apple, "ytm": ytm},
        {"ytm": ytm},
        {"apple": apple, "ytm": ProviderDump(provider="ytm")},
    ):
        apply_dumps(db, dumps)
        with db.connect() as conn:
            assert _saved(conn) == original
            assert [tuple(row) for row in conn.execute(
                """SELECT i.canonical_id, m.provider_item_id FROM playlist_items i
                   JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
                   WHERE i.deleted_at IS NULL ORDER BY i.position"""
            )] == [("saved", "p.list:i.saved"), ("saved", "p.list:i.saved#1")]
            snapshot = conn.execute(
                "SELECT snapshot_json FROM sync_snapshots WHERE scope LIKE 'playlist:%'"
            ).fetchone()
            assert [(row["canonical_id"], row["catalog_id"], row["library_item_id"])
                    for row in json.loads(snapshot[0])["items"]] == [
                ("saved", song.catalog_id, _HANDLE)
            ] * 2


def test_catalog_work_and_in_flight_writes_recheck_the_apple_marker(tmp_path):
    source = "catalog"
    db = init_db(tmp_path / "db")
    original = _seed(db, source)
    with db.transaction() as conn:
        for select_only in (True, False):
            assert catalog_lookup.lookup_work(
                conn, ["spotify", "ytm"], "all_two_way", True, ["saved"], select_only=select_only
            ) == {"spotify": [], "ytm": []}
        for provider in ("spotify", "ytm"):
            assert not catalog_lookup._write_map_conn(
                conn, {"canonical_id": "saved"}, provider, _track(provider),
                "isrc", "active", _IDS[provider],
            )
        assert _saved(conn) == original


def test_saved_cloud_status_protects_legacy_binding_without_source_label(tmp_path):
    alias = True
    db = init_db(tmp_path / "db")
    _seed(db, "catalog", status=None)
    raw = json.dumps(dict(_SONG, apple_cloud_status="Matched"))
    with db.transaction() as conn:
        if alias:
            conn.execute("UPDATE track_provider_map SET catalog_id='456',library_item_id='i.two'")
            conn.execute(
                """INSERT INTO track_provider_aliases
                       (canonical_id,provider,catalog_id,library_item_id,raw_json)
                   VALUES ('saved','apple',?,?,?)""",
                (_IDS["apple"], _HANDLE, raw),
            )
        else:
            conn.execute("UPDATE track_provider_map SET raw_json=?", (raw,))
        assert not catalog_lookup._lookup_slot_free(conn, "saved", "ytm", active=True)
        apple = _track("apple", library_item_id="i.other")
        owners = live_plan.index_fresh_tracks(
            conn, {"apple": {"likes": [apple]}, "ytm": {"likes": [_track("ytm")]}}
        )
        assert owners["ytm", _IDS["ytm"]] != "saved"
    result = apply_dumps(db, {
        "apple": ProviderDump(provider="apple", liked_tracks=[apple]),
        "spotify": ProviderDump(provider="spotify", liked_tracks=[_track("spotify")]),
    })
    assert result.likes["apple"] == {"saved"} != result.likes["spotify"]
    with db.connect() as conn:
        assert tuple(conn.execute(
            """SELECT canonical_id,library_item_id,raw_json FROM track_provider_bindings
               WHERE provider='apple' AND catalog_id=?""", (_IDS["apple"],)
        ).fetchone()) == ("saved", _HANDLE, raw)


def test_unmarked_numeric_copy_still_matches_public_catalog(tmp_path):
    raw = '{"purchasedId":"234","apple_cloud_status":"Apple Music"}'
    db = init_db(tmp_path / "db")
    _seed(db, "catalog", status=None)
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET raw_json=?", (raw,))
        assert catalog_lookup._lookup_slot_free(conn, "saved", "spotify", active=True)
        owners = live_plan.index_fresh_tracks(conn, {"spotify": {"likes": [_track("spotify")]}})
        assert owners["spotify", _IDS["spotify"]] == "saved"


def test_changed_catalog_cannot_reuse_a_verified_library_handle(tmp_path):
    db = init_db(tmp_path / "db")
    original = _verified_copy(db, alias=False)
    claim = _track("apple", catalog_id=_CHANGED, library_item_id=_HANDLE)
    # A second sighting without a handle cannot hide the conflicting identity.
    sparse = _track("apple", catalog_id=_CHANGED, album="", duration_ms=None)
    with db.transaction() as conn:
        live_plan.index_fresh_tracks(conn, {"spotify": {"likes": [_track("spotify")]}})
    result = apply_dumps(db, {
        "apple": ProviderDump(
            provider="apple", liked_tracks=[claim], extra_library_tracks=[sparse]
        ),
    })
    assert result.likes["apple"] == result.apple_library == set()
    with db.connect() as conn:
        assert _apple_bindings(conn) == original
        assert not conn.execute("SELECT 1 FROM likes").fetchone()
        assert not conn.execute("SELECT 1 FROM routine_observed_work").fetchone()
