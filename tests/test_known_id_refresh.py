"""Independent observations update only the corresponding physical binding."""

import json

import pytest

from music_brain.db import init_db
from music_brain.ingest.apple import _library_track, _track_metadata
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.ingest.spotify import _track_from_saved
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import _manual_catalog_copy
from music_brain.sync.live_plan import index_fresh_tracks
from music_brain.sync.live_reads import ScopeTracks
from tests.test_known_id_acquisition import _apple, _spotify, _youtube
from tests.test_known_id_plans import APPLE, SONG, _catalog, _library


def _apple_reads(change, catalog=APPLE):
    song = _apple(catalog, "hi-res-lossless" if catalog == APPLE else "lossless")
    song["attributes"].update(
        albumName=SONG["album"],
        durationInMillis=SONG["duration_ms"],
        isrc=SONG["isrc"],
        trackNumber=2,
        discNumber=1,
    )
    song["attributes"].update(change)
    song["relationships"] = {"albums": {"data": [{"id": "667788"}]}}
    handle = "i.alias" if catalog == APPLE else "i.primary"
    detailed = _track_metadata({}, handle, catalog, song)
    sparse = _library_track(
        {
            "id": handle,
            "type": "library-songs",
            "attributes": {
                "playParams": {
                    "id": handle,
                    "catalogId": catalog,
                    "kind": "song",
                    "isLibrary": True,
                }
            },
        },
        {},
        upload_ids=frozenset(),
    )
    return detailed, sparse


def _apple_raw(conn, *, alias=False):
    table = "track_provider_aliases" if alias else "track_provider_map"
    raw, = conn.execute(f"SELECT raw_json FROM {table} WHERE provider='apple'").fetchone()
    return json.loads(raw)


@pytest.mark.parametrize("order", ["first", "last"])
def test_changed_primary_release_records_a_conflict_until_a_clean_read(tmp_path, order):
    db = _library(tmp_path)
    catalog = _catalog("apple", 1)
    detailed, sparse = _apple_reads({"albumName": "Record (Deluxe Edition)"}, catalog)
    reads = {"likes": [detailed]}
    if order == "first":
        reads["apple_library"] = [sparse]
    elif order == "last":
        reads = {"likes": [sparse], "apple_library": [detailed]}
    with db.transaction() as conn:
        index_fresh_tracks(conn, {"apple": reads}, routine=True)
        assert _apple_raw(conn)["copy_conflict"] is True
        assert "copy_conflict" not in detailed.raw_metadata
        assert not sparse.album
        clean, _ = _apple_reads({}, catalog)
        index_fresh_tracks(conn, {"apple": {"likes": [clean]}})
        assert not _apple_raw(conn).get("copy_conflict")


@pytest.mark.parametrize(
    "field,old_alias_value,sparse_last",
    [("album_id", "123456", True), ("disc_number", 2, False)],
)
def test_first_observed_release_position_updates_only_the_primary(
    tmp_path, field, old_alias_value, sparse_last
):
    db = _library(tmp_path)
    catalog = _catalog("apple", 1)
    detailed, sparse = _apple_reads({}, catalog)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_aliases SET raw_json=json_set(raw_json,?,?) "
            "WHERE provider='apple'",
            (f"$.{field}", old_alias_value),
        )
        reads = {"likes": [detailed]}
        if sparse_last:
            reads["apple_library"] = [sparse]
        index_fresh_tracks(conn, {"apple": reads}, routine=True)
        assert _apple_raw(conn, alias=True)[field] == old_alias_value
        saved = _apple_raw(conn)
        assert saved[field] == detailed.raw_metadata[field]
        assert not sparse.title and not sparse.raw_metadata.get(field)


@pytest.mark.parametrize(
    "alternate,field,change",
    [
        (False, "title", {"name": "Song (Live)"}),
        (True, "duration_ms", {"durationInMillis": 210000}),
    ],
)
def test_new_contrary_label_on_a_sparse_binding_stays_local(tmp_path, field, change, alternate):
    db = _library(tmp_path)
    detailed, sparse = _apple_reads(change, _catalog("apple", 1))
    with db.transaction() as conn:
        if not alternate:
            conn.execute("DELETE FROM track_provider_aliases WHERE provider='apple'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=json_remove(raw_json,?) WHERE provider='apple'",
            (f"$.{field}",),
        )
        index_fresh_tracks(
            conn, {"apple": {"likes": [detailed], "apple_library": [sparse]}}, routine=True,
        )
        assert _apple_raw(conn)["copy_conflict"] is True
        assert "copy_conflict" not in detailed.raw_metadata


@pytest.mark.parametrize("reverse,alternate,delta", [(False, True, 4000), (False, False, 4000)])
def test_every_observed_duration_must_fit_the_anchor(tmp_path, reverse, alternate, delta):
    db = _library(tmp_path)
    primary = _catalog("apple", 1)
    catalog = APPLE if alternate else primary
    clock = SONG["duration_ms"]
    detailed, _ = _apple_reads({"durationInMillis": clock + delta}, catalog)
    sparse = _track_metadata(
        {"durationInMillis": clock + delta // 2}, detailed.library_item_id, catalog, {}
    )
    first, last = (sparse, detailed) if reverse else (detailed, sparse)
    with db.transaction() as conn:
        if not alternate:
            conn.execute("DELETE FROM track_provider_aliases WHERE provider='apple'")
        table = "track_provider_aliases" if alternate else "track_provider_map"
        conn.execute(
            f"UPDATE {table} SET raw_json=json_remove(raw_json,'$.duration_ms') "
            "WHERE provider='apple'"
        )
        index_fresh_tracks(
            conn, {"apple": {"likes": [first], "apple_library": [last]}}, routine=True,
        )
        saved = conn.execute(f"SELECT raw_json FROM {table} WHERE provider='apple'").fetchone()[0]
        assert "_copy_duration_bounds" not in saved
        assert bool(json.loads(saved).get("copy_conflict")) == (abs(delta) > 3000)


@pytest.mark.parametrize("provider,different", [("spotify", False), ("ytm", True)])
def test_empty_legacy_primary_uses_its_library_identity_for_veto_only(
    tmp_path, provider, different
):
    db = _library(tmp_path)
    catalog = _catalog(provider, 1)
    title = "Song (Live)" if different else "Song"
    if provider == "spotify":
        data = _spotify(catalog, name=title, album={"name": "Record"}, duration_ms=180000)
        song = _track_from_saved({"track": data}, {})
    else:
        song = _youtube(catalog, album="Record", title=title, duration_seconds=180)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute("UPDATE track_provider_map SET raw_json=NULL WHERE provider=?", (provider,))
        index_fresh_tracks(conn, {provider: {"likes": [song]}})
        saved = json.loads(
            conn.execute(
                "SELECT raw_json FROM track_provider_map WHERE provider=?",
                (provider,),
            ).fetchone()[0]
            or "{}"
        )
        assert "title" not in saved
        assert bool(saved.get("copy_conflict")) == different


def test_complementary_sparse_rows_cannot_clear_a_copy_conflict(tmp_path):
    db = _library(tmp_path)
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
        conn.execute(
            "UPDATE track_provider_aliases SET raw_json=json_set(raw_json,"
            "'$.copy_conflict',json('true')) WHERE provider='apple'"
        )
    complete, _ = _apple_reads({})
    first = complete.model_copy(update={"title": ""})
    second = complete.model_copy(update={"album": ""})
    apply_dumps(
        db,
        {
            "apple": ProviderDump(
                provider="apple", liked_tracks=[first], extra_library_tracks=[second]
            )
        },
    )
    with db.transaction() as conn:
        assert _apple_raw(conn, alias=True)["copy_conflict"] is True
        index_fresh_tracks(conn, {"apple": {"likes": [complete]}})
        assert not _apple_raw(conn, alias=True).get("copy_conflict")


@pytest.mark.parametrize(
    "audit,reverse,change", [(True, True, {}), (False, True, {"trackNumber": 3})]
)
def test_sparse_sibling_cannot_restore_a_stale_alias(tmp_path, audit, reverse, change):
    db = _library(tmp_path)
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=json_set(raw_json,'$.track_number',2) "
            "WHERE provider='apple'"
        )
    detailed, sparse = _apple_reads(change)
    first, last = (sparse, detailed) if reverse else (detailed, sparse)
    if audit:
        apply_dumps(
            db,
            {
                "apple": ProviderDump(
                    provider="apple", liked_tracks=[first], extra_library_tracks=[last]
                )
            },
        )
    else:
        with db.transaction() as conn:
            reads = {"likes": [first], "apple_library": [last]}
            index_fresh_tracks(conn, {"apple": reads}, routine=True)
    with db.connect() as conn:
        raw, handle = conn.execute(
            "SELECT raw_json,library_item_id FROM track_provider_aliases WHERE provider='apple'"
        ).fetchone()
        assert handle == "i.alias"
        saved = json.loads(raw)
        for key in ("artist", "title", "album", "duration_ms"):
            assert saved[key] == getattr(detailed, key)
        for key in ("disc_number", "track_number", "album_id"):
            assert saved[key] == detailed.raw_metadata[key]
        assert not sparse.artist and not sparse.album and not sparse.duration_ms


def test_partial_observations_cannot_create_a_new_automatic_match(tmp_path):
    db = init_db(tmp_path / "partial.db")
    primary = RemoteTrack(provider="spotify", catalog_id=_catalog("spotify", 1), **SONG)
    first = RemoteTrack(provider="apple", catalog_id=APPLE, artist="Band", title="Song")
    last = RemoteTrack(provider="apple", catalog_id=APPLE, album="Record", duration_ms=180000)
    apply_dumps(
        db,
        {
            "spotify": ProviderDump(provider="spotify", liked_tracks=[primary]),
            "apple": ProviderDump(
                provider="apple", liked_tracks=[first], extra_library_tracks=[last]
            ),
        },
    )
    with db.connect() as conn:
        rows = dict(conn.execute("SELECT provider,canonical_id FROM track_provider_map"))
        assert rows["apple"] != rows["spotify"]


def test_guarded_label_conflict_preserves_negative_playback_evidence(tmp_path):
    change = {"musicVideoType": "MUSIC_VIDEO_TYPE_OMV"}
    db = _library(tmp_path)
    catalog = _catalog("ytm", 1)
    video = _youtube(catalog, album="Record", duration_seconds=180, isExplicit=True, **change)
    source = RemoteTrack(provider="spotify", catalog_id=_catalog("spotify", 1), **SONG)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_aliases SET raw_json=json_set(raw_json,'$.playable',"
            "json('false')) WHERE provider='ytm'"
        )
        index_fresh_tracks(conn, {
            "spotify": {"likes": [source]}, "ytm": {"likes": ScopeTracks([video])},
        }, routine=True)
        saved = json.loads(
            conn.execute("SELECT raw_json FROM track_provider_map WHERE provider='ytm'").fetchone()[
                0
            ]
        )
        assert saved["explicit"] is False and "content_rating" not in saved
        assert video.explicit is True


def test_changed_spotify_market_list_refreshes_a_singleton(tmp_path):
    markets = ["CA", "US"]
    db = _library(tmp_path)
    catalog = _catalog("spotify", 1)
    track = _track_from_saved(
        {
            "track": _spotify(
                catalog,
                album={"name": SONG["album"]},
                duration_ms=SONG["duration_ms"],
                available_markets=markets,
            )
        },
        {},
    )
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute("UPDATE provider_accounts SET storefront='US' WHERE provider='spotify'")
        conn.execute(
            """UPDATE track_provider_map SET raw_json=json_set(raw_json,
               '$.available_markets',json('["US"]'),'$.is_playable',json('true'))
               WHERE provider='spotify'"""
        )
        index_fresh_tracks(conn, {"spotify": {"likes": [track]}})
        saved, = conn.execute(
            "SELECT raw_json FROM track_provider_map WHERE provider='spotify'"
        ).fetchone()
        assert json.loads(saved)["available_markets"] == markets
        assert _manual_catalog_copy(conn, json.loads(saved), ("spotify", catalog), None)
