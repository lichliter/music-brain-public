"""Apple ratings and Favorite Songs can describe the same catalog ID differently."""

import json

import pytest

from music_brain.ingest.apple import Ratings, SongCollection, _track_metadata, resolve_favorites
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.matching.matcher import apply_dumps
from tests.test_known_id_plans import APPLE, SONG, _catalog, _library
from tests.test_known_id_refresh import _apple_reads


def _favorites(library_rows, system, *, source="library"):
    library = SongCollection(tracks=library_rows)
    handles = set(library.library_ids)
    catalogs = {t.catalog_id for t in library_rows}
    return resolve_favorites(
        library,
        library_rows,
        Ratings(checked=handles, loved=handles if source == "library" else set()),
        Ratings(checked=catalogs, loved=catalogs if source == "catalog" else set()),
        system,
    )


@pytest.mark.parametrize(
    "order,change,held",
    [
        ("sparse", {"durationInMillis": 184000}, True),
        ("merged", {"durationInMillis": 183000}, False),
    ],
)
def test_audit_checks_the_full_observation_before_replacing_a_primary(
    tmp_path, order, change, held
):
    db = _library(tmp_path)
    catalog = _catalog("apple", 1)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases WHERE provider='apple'")
        conn.execute("UPDATE track_provider_map SET match_tier='manual'")
        conn.execute("UPDATE track_provider_map SET raw_json=NULL WHERE provider='apple'")
    detailed, _ = _apple_reads(change, catalog)
    sparse = _track_metadata({"durationInMillis": 182000}, "i.primary", catalog, {})
    if order == "merged":
        shorter, _ = _apple_reads({"durationInMillis": 182000}, catalog)
        (first,) = _favorites([shorter], [detailed])
        last = shorter
    else:
        first, last = (sparse, detailed) if order == "sparse" else (detailed, sparse)
    source = RemoteTrack(provider="spotify", catalog_id=_catalog("spotify", 1), **SONG)

    def dump(provider, liked, songs, extra):
        playlist = RemotePlaylist(
            provider=provider,
            provider_playlist_id=provider + "mix",
            name="mix",
            is_owner=True,
            tracks=songs,
        )
        return ProviderDump(
            provider=provider,
            liked_tracks=[liked],
            extra_library_tracks=extra,
            playlists=[playlist],
        )

    apply_dumps(
        db,
        {
            "spotify": dump("spotify", source, [source], []),
            "apple": dump("apple", first, [], [last]),
        },
    )
    with db.connect() as conn:
        raw = conn.execute(
            "SELECT raw_json FROM track_provider_map WHERE canonical_id='1' AND provider='apple'"
        ).fetchone()[0]
        assert "_copy_duration_bounds" not in raw
        assert bool(json.loads(raw).get("copy_conflict")) == held


def test_more_detailed_favorite_cannot_change_the_rating_handle():
    song, sparse = _apple_reads({})
    rated = sparse.model_copy(
        update={
            "library_item_id": "i.rated",
            "raw_metadata": {**sparse.raw_metadata, "library_id": "i.rated"},
        }
    )
    (favorite,) = _favorites([rated], [song])
    assert favorite.album == song.album
    assert favorite.library_item_id == favorite.raw_metadata["library_id"] == "i.rated"
    assert song.library_item_id == song.raw_metadata["library_id"] == "i.alias"
    assert not rated.album


def test_repeated_favorites_carry_a_conflict_without_changing_membership():
    reverse = True
    normal, _ = _apple_reads({})
    live, _ = _apple_reads({"name": "Song (Live)"})
    first, second = (normal, live) if reverse else (live, normal)
    (favorite,) = _favorites([first], [second, normal])
    assert favorite.catalog_id == APPLE
    assert favorite.raw_metadata["copy_conflict"] is True
    assert "copy_conflict" not in first.raw_metadata and "copy_conflict" not in second.raw_metadata


def test_two_partial_rows_do_not_create_a_new_positive_match():
    reverse = True
    track, _ = _apple_reads({})
    label = track.model_copy(update={"album": "", "raw_metadata": {"media": "audio"}})
    release = track.model_copy(update={"title": "", "raw_metadata": {"is_playable": True}})
    first, second = (release, label) if reverse else (label, release)
    (favorite,) = _favorites([first], [second])
    assert not (favorite.title and favorite.album)
    assert not (favorite.raw_metadata.get("media") and favorite.raw_metadata.get("is_playable"))
    assert favorite.raw_metadata["copy_conflict"] is True


def test_sparse_negative_survives_even_when_the_rating_has_only_a_historical_handle():
    _, sparse = _apple_reads({})
    prior = sparse.model_copy(update={"raw_metadata": {"rating_only": True}})
    unavailable = sparse.model_copy(update={"raw_metadata": {"is_playable": False}})
    (favorite,) = resolve_favorites(
        SongCollection(favorite_handles={"i.alias": APPLE}),
        [prior],
        Ratings(loved={"i.alias"}),
        Ratings(),
        [unavailable],
    )
    assert favorite.library_item_id == "i.alias"
    assert favorite.raw_metadata["is_playable"] is False
    assert "rating_only" not in favorite.raw_metadata


def test_one_handle_naming_different_catalog_songs_still_invalidates_the_read():
    track, sparse = _apple_reads({})
    other = track.model_copy(update={"catalog_id": "99999"})
    assert _favorites([sparse], [other]) is None
