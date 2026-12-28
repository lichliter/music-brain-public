"""Fresh playback and release evidence belongs to the exact physical copy."""

import json

import pytest

from music_brain.constants import PROVIDERS
from music_brain.db import init_db
from music_brain.ingest.apple import _track_metadata
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.ingest.playback import playback_fields
from music_brain.ingest.spotify import _track_from_saved
from music_brain.ingest.ytm import _ytm_track
from music_brain.matching.matcher import _collect, _observation, _public_track, apply_dumps
from music_brain.matching.reviews import _manual_catalog_copy
from music_brain.sync.catalog_lookup import _apple_song, _public_remote, _spotify_track
from music_brain.sync.live_plan import index_fresh_tracks
from tests.test_playlist_fallback_receipts import CAT

ALTERNATE = {"apple": "12002", "spotify": "x" * 22, "ytm": "y" * 11}
SONG = dict(artist="Band", title="Song", album="Single", duration_ms=120000)


def _apple(catalog, quality="lossless"):
    return {
        "type": "songs",
        "id": catalog,
        "attributes": {
            "name": "Song",
            "artistName": "Band",
            "albumName": "Single",
            "durationInMillis": 120000,
            "audioTraits": [quality],
            "playParams": {"id": catalog, "kind": "song", "extra": "not-public"},
        },
    }


def _spotify(catalog, **changes):
    return {
        "id": catalog,
        "type": "track",
        "name": "Song",
        "artists": [{"name": "Band"}],
        "album": {"name": "Single"},
        "duration_ms": 120000,
        "is_playable": True,
        "extra": "not-public",
        **changes,
    }


def _youtube(catalog, **changes):
    return _ytm_track(
        {
            "videoId": catalog,
            "videoType": "MUSIC_VIDEO_TYPE_ATV",
            "title": "Song",
            "artists": "Band",
            "album": "Single",
            "duration_seconds": 120,
            "isAvailable": True,
            "extra": "not-public",
            **changes,
        },
        {},
    )


def _read(provider, catalog):
    if provider == "apple":
        return _track_metadata({}, "i." + catalog, catalog, _apple(catalog, "hi-res-lossless"))
    if provider == "spotify":
        return _track_from_saved({"track": _spotify(catalog)}, {})
    return _youtube(catalog)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_binding_and_search_retain_only_public_facts(provider):
    catalog = ALTERNATE[provider]
    track = _read(provider, catalog)
    lookup = {
        "apple": lambda: _apple_song(_apple(catalog)),
        "spotify": lambda: _spotify_track(_spotify(catalog)),
        "ytm": lambda: _youtube(catalog),
    }[provider]()
    for raw in (_public_track(_observation(track), "A"), _public_remote(lookup, "A")):
        assert raw["catalog_id"] == catalog
        assert playback_fields(raw) == {"media": "audio", "is_playable": True}
        assert "not-public" not in json.dumps(raw)
        assert not {"preferred", "playable", "raw_metadata", "playParams"} & raw.keys()


def test_restrictions_survive_spotify_library_and_lookup():
    changes = {"is_playable": False}
    row = _spotify(ALTERNATE["spotify"], **changes)
    for track in (_spotify_track(row), _track_from_saved({"track": row}, {})):
        assert _public_remote(track, "A")["is_playable"] is False


def test_apple_library_or_cross_id_playback_cannot_promote_a_catalog_copy():
    changes = {"kind": "musicVideo"}
    row = _apple(ALTERNATE["apple"])
    row["attributes"]["playParams"].update(changes)
    for track in (_track_metadata({}, "i.handle", row["id"], row), _apple_song(row)):
        assert _public_remote(track, "A")["is_playable"] is False


def test_unlabelled_upload_and_invalid_youtube_evidence_supply_no_playable_audio():
    private = _youtube(ALTERNATE["ytm"], artists=[{"id": "FEmusic_library_privately_owned_x"}])
    assert private.raw_metadata["source_type"] == "upload"
    assert not playback_fields(private.raw_metadata)
    assert not playback_fields(_youtube(ALTERNATE["ytm"], videoType=None).raw_metadata)
    for changes in (
        {"musicVideoType": "MUSIC_VIDEO_TYPE_OMV"},
        {"isAvailable": 1},
        {"isPlayable": False},
        {"isPrivate": True},
        {"videoType": []},
    ):
        track = _youtube(ALTERNATE["ytm"], **changes)
        assert playback_fields(track.raw_metadata) != {"media": "audio", "is_playable": True}


def test_negative_youtube_playback_fact_overrides_an_older_confirmation(tmp_path):
    changes = {"isPlayable": False, "videoType": None}
    db = init_db(tmp_path / "test.db")
    alias = ALTERNATE["ytm"]
    with db.transaction() as conn:
        _seed(conn, "ytm")
        index_fresh_tracks(conn, {"ytm": {"playlist:one": [_youtube(alias)]}})
        assert _alias(conn)["is_playable"] is True
        index_fresh_tracks(conn, {"ytm": {"likes": [_youtube(alias, **changes)]}})
        assert _alias(conn)["is_playable"] is False


@pytest.mark.parametrize("lookup,reverse", [(False, False), (True, True)])
def test_spotify_markets_are_checked_on_the_exact_copy_and_survive_sparse_rows(
    tmp_path, lookup, reverse
):
    db = init_db(tmp_path / "test.db")
    alias = ALTERNATE["spotify"]

    def copy(**values):
        item = _spotify(alias, **values)
        return _spotify_track(item) if lookup else _track_from_saved({"track": item}, {})

    rows = [copy(available_markets=["FR"]), copy()]
    if reverse:
        rows.reverse()
    with db.transaction() as conn:
        _seed(conn, "spotify")
        conn.execute("UPDATE provider_accounts SET storefront='US' WHERE provider='spotify'")
        index_fresh_tracks(conn, {"spotify": {"likes": rows}})
        assert not _manual_catalog_copy(conn, _alias(conn), ("spotify", alias), None)
        conn.execute("UPDATE provider_accounts SET storefront='fr' WHERE provider='spotify'")
        assert _manual_catalog_copy(conn, _alias(conn), ("spotify", alias), None)
        index_fresh_tracks(conn, {"spotify": {"likes": [copy(available_markets=["US"])]}})
        assert not _manual_catalog_copy(conn, _alias(conn), ("spotify", alias), None)
        index_fresh_tracks(conn, {"spotify": {"likes": [copy(available_markets=["US", "FR"])]}})
        assert _manual_catalog_copy(conn, _alias(conn), ("spotify", alias), None)


def _seed(conn, provider):
    conn.execute(
        "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album,duration_ms) "
        "VALUES ('A','Band','Song','Single',120000)"
    )
    for p in PROVIDERS:
        primary = CAT[p]["A"]
        raw = dict(SONG, catalog_id=primary, provider=p, media="audio", is_playable=p != provider)
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('A',?,?,?)",
            (p, primary, json.dumps(raw)),
        )
    conn.execute(
        "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) VALUES('A',?,?)",
        (provider, ALTERNATE[provider]),
    )


def _alias(conn):
    raw, = conn.execute("SELECT raw_json FROM track_provider_aliases").fetchone()
    return json.loads(raw) if raw else {}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_exact_read_enriches_legacy_copy_without_changing_membership(tmp_path, provider):
    db = init_db(tmp_path / "test.db")
    with db.transaction() as conn:
        _seed(conn, provider)
        assert not _alias(conn)
        alias = _read(provider, ALTERNATE[provider])
        index_fresh_tracks(conn, {provider: {"playlist:new": [alias]}})
        enriched = _alias(conn)
        assert enriched["catalog_id"] == alias.catalog_id and enriched["is_playable"] is True
        index_fresh_tracks(
            conn,
            {provider: {"likes": [RemoteTrack(provider=provider, catalog_id=alias.catalog_id)]}},
        )
        assert _alias(conn) == enriched
        assert (
            conn.execute(
                "SELECT catalog_id FROM track_provider_map WHERE provider=?", (provider,)
            ).fetchone()[0]
            == CAT[provider]["A"]
        )
        assert not conn.execute("SELECT 1 FROM likes").fetchone()
        assert not conn.execute("SELECT 1 FROM playlist_items").fetchone()


def test_new_apple_quality_tracks_each_copy_and_leaves_saved_identity(tmp_path):
    db = init_db(tmp_path / "test.db")
    with db.transaction() as conn:
        _seed(conn, "apple")
        primary, alias = CAT["apple"]["A"], ALTERNATE["apple"]
        index_fresh_tracks(
            conn,
            {
                "apple": {
                    "likes": [
                        _apple_song(_apple(primary)),
                        _apple_song(_apple(alias, "hi-res-lossless")),
                    ]
                }
            },
        )
        assert _alias(conn)["audio_traits"] == ["hi-res-lossless"]
        index_fresh_tracks(
            conn,
            {
                "apple": {
                    "apple_library": [
                        _apple_song(_apple(primary, "hi-res-lossless")),
                        _apple_song(_apple(alias)),
                    ]
                }
            },
        )
        assert _alias(conn)["audio_traits"] == ["lossless"]
        raw, = conn.execute(
            "SELECT raw_json FROM track_provider_map WHERE provider='apple'"
        ).fetchone()
        assert json.loads(raw)["audio_traits"] == ["hi-res-lossless"]
        assert not conn.execute("SELECT 1 FROM sync_snapshots").fetchone()


@pytest.mark.parametrize("audit,reverse", [(False, False), (True, True)])
def test_apple_quality_survives_sparse_duplicate_in_either_order(tmp_path, audit, reverse):
    db = init_db(tmp_path / "test.db")
    primary, alias = CAT["apple"]["A"], ALTERNATE["apple"]
    with db.transaction() as conn:
        _seed(conn, "apple")
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
    detailed = _apple_song(_apple(alias, "hi-res-lossless"))
    rows = [detailed, detailed.model_copy(update={"audio_traits": []})]
    if reverse:
        rows.reverse()
    rows.append(_apple_song(_apple(primary)))
    if audit:
        apply_dumps(db, {"apple": ProviderDump(provider="apple", liked_tracks=rows)})
    else:
        with db.transaction() as conn:
            index_fresh_tracks(conn, {"apple": {"likes": rows}})
    with db.connect() as conn:
        assert _alias(conn)["audio_traits"] == ["hi-res-lossless"]


@pytest.mark.parametrize(
    "provider,reverse,conflict",
    [
        ("spotify", False, {"title": "Song (Live)"}),
        ("apple", True, {"artist": "Cover Band"}),
        ("spotify", True, {"duration_ms": 124000}),
    ],
)
def test_contradictory_editions_with_a_sparse_row_between_are_held(
    tmp_path, provider, reverse, conflict
):
    db = init_db(tmp_path / "test.db")
    catalog = ALTERNATE[provider]
    good = _read(provider, catalog)
    sparse = RemoteTrack(provider=provider, catalog_id=catalog)
    rows = [good, sparse, good.model_copy(update=conflict)]
    if reverse:
        rows.reverse()
    dump = ProviderDump(provider=provider, liked_tracks=rows)
    (obs,) = _collect({provider: dump})
    assert _public_track(obs, "A")["copy_conflict"] is True
    with db.transaction() as conn:
        _seed(conn, provider)
        index_fresh_tracks(conn, {provider: {f"playlist:{n}": [r] for n, r in enumerate(rows)}})
        assert _alias(conn)["copy_conflict"] is True
        index_fresh_tracks(conn, {provider: {"playlist:one": [sparse]}})
        assert _alias(conn)["copy_conflict"] is True
        index_fresh_tracks(conn, {provider: {"playlist:one": [good]}})
        assert not _alias(conn).get("copy_conflict")


@pytest.mark.parametrize("reverse,conflict", [
    (False, {"isAvailable": False}), (True, {"videoType": "MUSIC_VIDEO_TYPE_OMV"}),
])
def test_disagreeing_youtube_scopes_do_not_depend_on_read_order(tmp_path, reverse, conflict):
    db = init_db(tmp_path / "test.db")
    alias = ALTERNATE["ytm"]
    rows = [_youtube(alias), _youtube(alias, **conflict)]
    if reverse:
        rows.reverse()
    dump = ProviderDump(
        provider="ytm",
        liked_tracks=rows[:1],
        playlists=[
            RemotePlaylist(provider="ytm", provider_playlist_id="a", name="a", tracks=rows[1:])
        ],
    )
    (obs,) = _collect({"ytm": dump})
    assert playback_fields(obs.raw) != {"media": "audio", "is_playable": True}
    with db.transaction() as conn:
        _seed(conn, "ytm")
        index_fresh_tracks(conn, {"ytm": {"likes": rows[:1], "playlist:a": rows[1:]}})
        assert playback_fields(_alias(conn)) != {"media": "audio", "is_playable": True}
    assert rows[reverse].raw_metadata["media"] == "audio"
