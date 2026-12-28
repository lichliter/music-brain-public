"""Tiered matching, playlist duplicates, and idempotent audit rebuilds."""

import json
import sqlite3

import httpx
import pytest

from music_brain.config import Settings
from music_brain.db import Database, init_db
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps


def test_tier1_reused_isrc_with_incompatible_recordings_needs_review(settings: Settings) -> None:
    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [_track("spotify", "s1", "Tivra", "Tides", "63", "US-ABC-12-34567", 180000)],
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a1", "Other", "Different", "X", "USABC1234567", 240000, "i.1")],
            ),
        },
    )
    rows = _maps(database)
    assert len(rows) == 2
    assert len({row["canonical_id"] for row in rows}) == 2
    assert {row["match_tier"] for row in rows} == {"unmatched"}
    assert [row["reason"] for row in _pending(database)] == ["version_mismatch"]


@pytest.mark.parametrize(
    "left,right,reverse",
    [
        ({"title": "Song"}, {"title": "Song (Live)"}, False),
        ({"title": "Work: II. Intro"}, {"title": "Work: III. Intro"}, True),
        ({"duration_ms": 180000}, {"duration_ms": 240000}, False),
    ],
)
def test_reused_isrc_routes_credible_conflicts_to_review(settings, left, right, reverse):
    if reverse:
        left, right = right, left
    db = _replay(
        settings,
        _track("spotify", "s", "A", "Song", "Album", "US-ABC-12-34567", 180000).model_copy(
            update=left
        ),
        _track("apple", "a", "A", "Song", "Album", "USABC1234567", 180000).model_copy(update=right),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [row["reason"] for row in _pending(db)] == ["version_mismatch"]


@pytest.mark.parametrize("isrc,reverse", [(None, True), ('USABC1234567', False)])
def test_explicitness_conflict_blocks_both_tiers(settings, isrc, reverse):
    explicit, clean = {"explicit": True}, {"content_rating": "clean"}
    if reverse:
        explicit, clean = clean, explicit
    db = _replay(
        settings,
        _track("spotify", "s", "A", "Song", "Album", isrc, 180000).model_copy(update=explicit),
        _track("apple", "a", "A", "Song", "Album", isrc, 180000).model_copy(update=clean),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [row["reason"] for row in _pending(db)] == ["explicitness"]


def test_rating_known_only_to_nonrepresentative_member_blocks_third_service(settings):
    isrc = "USABC1234567"
    db = _replay(
        settings,
        _track("spotify", "s", "A", "Song", "Album", isrc, 180000),
        _track("apple", "a", "A", "Song", "Album", isrc, 180000).model_copy(
            update={"content_rating": "explicit"}
        ),
        _track("ytm", "y", "A", "Song", "Album", isrc, 180000).model_copy(
            update={"explicit": False}
        ),
    )
    ids = {m["catalog_id"]: m["canonical_id"] for m in _maps(db)}
    assert ids["s"] == ids["a"] != ids["y"]
    assert [row["reason"] for row in _pending(db)] == ["explicitness"]


def test_known_rating_selects_compatible_edition(settings):
    isrc = None
    db = _replay(
        settings,
        _track("spotify", "s1", "A", "Song", "Album", isrc, 180000).model_copy(
            update={"explicit": False}
        ),
        _track("spotify", "s2", "A", "Song", "Album", isrc, 180000).model_copy(
            update={"explicit": True}
        ),
        _track("apple", "a", "A", "Song", "Album", isrc, 180000).model_copy(
            update={"content_rating": "explicit"}
        ),
    )
    ids = {m["catalog_id"]: m["canonical_id"] for m in _maps(db)}
    assert ids["s2"] == ids["a"] != ids["s1"]
    assert _pending(db) == []


def test_isrc_accepts_localization_and_packaging(settings):
    left, right, album = ("Work: II. Intro", "Work: Intro", "Release")
    db = _replay(
        settings,
        _track("spotify", "s", "A", left, "Release", "USABC1234567", 180000),
        _track("apple", "a", "A", right, album, "US-ABC-12-34567", 186580),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 1
    assert {row["match_tier"] for row in _maps(db)} == {"isrc"}
    assert _pending(db) == []


def test_tier2_strict_metadata_within_three_seconds(settings: Settings) -> None:
    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify", [_track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)]
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a1", "Tivra", "Tides", "63", None, 182000, "i.1")],
            ),
            "ytm": _dump(
                "ytm", [_track("ytm", "v1", "Tivra", "Tides", "63", None, 181500, "set-1")]
            ),
        },
    )
    rows = _maps(database)
    assert len({row["canonical_id"] for row in rows}) == 1
    assert {row["match_tier"] for row in rows} == {"strict_meta"}


def test_tier3_version_duration_and_multiple_candidates(settings: Settings) -> None:
    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [_track("spotify", "s-live", "Tivra", "Tides (Live)", "63", None, 180000)],
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a-studio", "Tivra", "Tides", "63", None, 180000, "i.live")],
            ),
        },
    )
    assert _count(database, "SELECT COUNT(*) FROM tracks") == 2
    reasons = [row["reason"] for row in _pending(database)]
    assert reasons == ["version_mismatch"]

    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify", [_track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)]
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a1", "Tivra", "Tides", "63", None, 190000, "i.1")],
            ),
        },
    )
    assert _count(database, "SELECT COUNT(*) FROM tracks") == 2
    assert [row["reason"] for row in _pending(database)] == ["duration_mismatch"]

    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [
                    _track("spotify", "s-blue", "Tivra", "Tides", "Blue", None, 180000),
                    _track("spotify", "s-red", "Tivra", "Tides", "Red", None, 180000),
                ],
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a-green", "Tivra", "Tides", "Green", None, 180000, "i.g")],
            ),
        },
    )
    assert _count(database, "SELECT COUNT(*) FROM tracks") == 3
    assert [row["reason"] for row in _pending(database)] == ["multiple_candidates"]

    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [
                    _track("spotify", "s-blue", "Tivra", "Tides", "Blue", None, 180000),
                    _track("spotify", "s-red", "Tivra", "Tides", "Red", None, 180000),
                ],
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a-blue", "Tivra", "Tides", "Blue", None, 180000, "i.b")],
            ),
        },
    )
    assert _count(database, "SELECT COUNT(*) FROM tracks") == 2
    assert _pending(database) == []
    blue = database
    with blue.connect() as conn:
        row = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'apple' AND catalog_id = 'a-blue'
            """
        ).fetchone()
        spotify_blue = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'spotify' AND catalog_id = 's-blue'
            """
        ).fetchone()
    assert row["canonical_id"] == spotify_blue["canonical_id"]


def test_remaster_merges_only_inside_three_seconds(settings: Settings) -> None:
    close = init_db(settings.db_path)
    apply_dumps(
        close,
        {
            "spotify": _dump(
                "spotify", [_track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)]
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a1", "Tivra", "Tides (Remastered)", "63", None, 182000, "i.1")],
            ),
        },
    )
    assert _count(close, "SELECT COUNT(*) FROM tracks") == 1
    assert _pending(close) == []

    far = init_db(settings.db_path)
    apply_dumps(
        far,
        {
            "spotify": _dump(
                "spotify", [_track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)]
            ),
            "apple": _dump(
                "apple",
                [_track("apple", "a1", "Tivra", "Tides (Remastered)", "63", None, 190000, "i.1")],
            ),
        },
    )
    assert _count(far, "SELECT COUNT(*) FROM tracks") == 2
    assert [row["reason"] for row in _pending(far)] == ["version_mismatch"]


def test_duplicate_playlist_tracks_and_idempotent_rerun(settings: Settings) -> None:
    database = init_db(settings.db_path)
    song = _track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)
    dumps = {
        "spotify": ProviderDump(
            provider="spotify",
            liked_tracks=[song],
            playlists=[
                RemotePlaylist(
                    provider="spotify",
                    provider_playlist_id="pl1",
                    name="Road",
                    is_owner=True,
                    tracks=[song, song],
                )
            ],
        )
    }
    apply_dumps(database, dumps)
    assert _count(database, "SELECT COUNT(*) FROM playlist_items WHERE deleted_at IS NULL") == 2
    assert _count(database, "SELECT COUNT(*) FROM playlist_item_provider_map") == 2
    with database.connect() as conn:
        canonical_ids = [
            row["canonical_id"]
            for row in conn.execute(
                "SELECT canonical_id FROM playlist_items WHERE deleted_at IS NULL"
            )
        ]
    assert canonical_ids[0] == canonical_ids[1]
    before = _table_counts(database)
    apply_dumps(database, dumps)
    assert _table_counts(database) == before
    assert _count(database, "SELECT COUNT(*) FROM playlist_items WHERE deleted_at IS NULL") == 2


def test_manual_resolution_survives_rerun(settings: Settings) -> None:
    database = init_db(settings.db_path)
    dumps = {
        "spotify": _dump(
            "spotify", [_track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)]
        ),
        "apple": _dump(
            "apple",
            [_track("apple", "a1", "Tivra", "Tides (Live)", "63", None, 180000, "i.1")],
        ),
    }
    apply_dumps(database, dumps)
    with database.transaction() as conn:
        review = conn.execute("SELECT review_id, canonical_id FROM review_queue").fetchone()
        conn.execute(
            """
            UPDATE review_queue
            SET status = 'resolved', resolved_at = '2024-01-01T00:00:00Z'
            WHERE review_id = ?
            """,
            (review["review_id"],),
        )
        conn.execute(
            """
            UPDATE track_provider_map
            SET match_tier = 'manual'
            WHERE provider = 'apple' AND catalog_id = 'a1'
            """
        )
        apple_canonical = conn.execute(
            "SELECT canonical_id FROM track_provider_map WHERE provider = 'apple'"
        ).fetchone()["canonical_id"]
    apply_dumps(database, dumps)
    with database.connect() as conn:
        kept = conn.execute(
            "SELECT canonical_id, match_tier FROM track_provider_map WHERE provider = 'apple'"
        ).fetchone()
        resolved = conn.execute(
            "SELECT status FROM review_queue WHERE review_id = ?",
            (review["review_id"],),
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) FROM review_queue WHERE status = 'pending' AND review_id = ?",
            (review["review_id"],),
        ).fetchone()[0]
    assert kept["match_tier"] == "manual"
    assert kept["canonical_id"] == apple_canonical
    assert resolved["status"] == "resolved"
    assert pending == 0


def test_owned_playlists_pair_and_collaborative_stay_separate(settings: Settings) -> None:
    database = init_db(settings.db_path)
    song = _track("spotify", "s1", "Tivra", "Tides", "63", None, 180000)
    other = _track("apple", "a1", "Tivra", "Tides", "63", None, 180000, "i.1")
    extra = _track("apple", "a2", "Tivra", "Sunpool", "Sky", None, 180000, "i.2")
    apply_dumps(
        database,
        {
            "spotify": ProviderDump(
                provider="spotify",
                playlists=[
                    RemotePlaylist(
                        provider="spotify",
                        provider_playlist_id="sp1",
                        name="Road",
                        is_owner=True,
                        tracks=[song],
                    )
                ],
            ),
            "apple": ProviderDump(
                provider="apple",
                playlists=[
                    RemotePlaylist(
                        provider="apple",
                        provider_playlist_id="ap1",
                        name="Road",
                        is_owner=True,
                        tracks=[other],
                    ),
                    RemotePlaylist(
                        provider="apple",
                        provider_playlist_id="ap2",
                        name="Road",
                        is_owner=True,
                        is_collaborative=True,
                        tracks=[extra],
                    ),
                ],
            ),
        },
    )
    with database.connect() as conn:
        playlists = list(
            conn.execute(
                "SELECT playlist_id, name, sync_mode FROM playlists WHERE deleted_at IS NULL"
            )
        )
        paired = [row for row in playlists if row["sync_mode"] == "two_way"]
    assert len(paired) == 1
    assert any(row["sync_mode"] == "ignored" for row in playlists)
    assert _count(database, "SELECT COUNT(*) FROM playlist_items WHERE deleted_at IS NULL") == 3


def test_matcher_does_not_touch_the_network(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("matcher opened a network client")

    monkeypatch.setattr(httpx, "AsyncClient", blocked)
    monkeypatch.setattr(httpx, "Client", blocked)

    def refuse_writes(settings_obj: Settings) -> None:
        raise AssertionError("matcher tried to enable remote writes")

    monkeypatch.setattr("music_brain.config.require_writes_enabled", refuse_writes)
    database = init_db(settings.db_path)
    apply_dumps(
        database, {"spotify": _dump("spotify", [_track("spotify", "s1", "A", "B", "C", None, 1)])}
    )
    assert _count(database, "SELECT COUNT(*) FROM tracks") == 1


def _dump(provider: str, tracks: list[RemoteTrack]) -> ProviderDump:
    return ProviderDump(provider=provider, liked_tracks=tracks)


def _track(
    provider: str,
    catalog_id: str,
    artist: str,
    title: str,
    album: str,
    isrc: str | None,
    duration_ms: int | None,
    library_item_id: str | None = None,
) -> RemoteTrack:
    return RemoteTrack(
        provider=provider,
        catalog_id=catalog_id,
        library_item_id=library_item_id,
        isrc=isrc,
        artist=artist,
        title=title,
        album=album,
        duration_ms=duration_ms,
    )


def _maps(database: Database) -> list[sqlite3.Row]:
    with database.connect() as conn:
        return list(conn.execute("SELECT * FROM track_provider_map ORDER BY provider, catalog_id"))


def _pending(database: Database) -> list[sqlite3.Row]:
    with database.connect() as conn:
        return list(
            conn.execute(
                "SELECT * FROM review_queue WHERE status = 'pending' ORDER BY reason, review_id"
            )
        )


def _count(database: Database, sql: str) -> int:
    with database.connect() as conn:
        return int(conn.execute(sql).fetchone()[0])


def _table_counts(database: Database) -> dict[str, int]:
    tables = [
        "tracks",
        "track_provider_map",
        "likes",
        "playlists",
        "playlist_provider_map",
        "playlist_items",
        "playlist_item_provider_map",
        "review_queue",
        "sync_snapshots",
    ]
    return {table: _count(database, f"SELECT COUNT(*) FROM {table}") for table in tables}


def test_apple_library_item_id_shared_across_playlists_and_repeated(tmp_path) -> None:
    database = init_db(tmp_path / "shared_apple.db")
    song = _track("apple", "111", "Tivra", "Tides", "63", "USABC1234567", 180000, "i.shared")
    dump = ProviderDump(
        provider="apple",
        extra_library_tracks=[song],
        playlists=[
            RemotePlaylist(
                provider="apple",
                provider_playlist_id="p.one",
                name="One",
                is_owner=True,
                tracks=[song, song],
            ),
            RemotePlaylist(
                provider="apple",
                provider_playlist_id="p.two",
                name="Two",
                is_owner=True,
                tracks=[song],
            ),
        ],
    )
    apply_dumps(database, {"apple": dump})
    assert _count(database, "SELECT COUNT(*) FROM playlist_items WHERE deleted_at IS NULL") == 3
    assert _count(database, "SELECT COUNT(*) FROM playlist_item_provider_map") == 3


def _replay(settings, *songs):
    db = init_db(settings.db_path)
    providers = {song.provider for song in songs}
    apply_dumps(db, {p: _dump(p, [s for s in songs if s.provider == p]) for p in providers})
    return db


def test_release_and_credits(settings):
    sp_artist, sp_title, other_artist, other_title = (
        "가수 (Singer), B, C, D, E, F, G",
        "Song",
        "Singer, B, C, D",
        "Song",
    )
    db = _replay(
        settings,
        _track("spotify", "s", sp_artist, sp_title, "Release", None, 180001),
        _track("ytm", "y", other_artist, other_title, "Release - EP", None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 1
    assert _pending(db) == []


@pytest.mark.parametrize(
    "artist,title,album,other_artist,other_title,other_album,delta",
    [
        ("A", "Song", "Release", "Cover Band", "Song", "Release", 0),
        ("A", "Song (En Vivo)", "Release", "A", "Song", "Release", 0),
        ("A", "Work (Op. 4: I. Allegro)", "Release", "A", "Work (Op. 4: II. Adagio)", "Release", 0),
        ("A, B", "Song (feat. C)", "Release", "A, B", "Song (feat. D)", "Release", 0),
        ("A", "Song", "Song - Single", "A", "Song", "Live in Concert", 0),
        ("A", "Song", "Song - Single", "A", "Song", "Tribute Collection", 0),
    ],
)
def test_recording_guards(
    settings, artist, title, album, other_artist, other_title, other_album, delta
):
    db = _replay(
        settings,
        _track("spotify", "s", artist, title, album, None, 180000),
        _track("ytm", "y", other_artist, other_title, other_album, None, 180000 + delta),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2


@pytest.mark.parametrize(
    "provider,album,delta,joined",
    [
        ("apple", "Song - Single", 1, False),
        ("apple", "COMPILATION!", 0, True),
        ("ytm", "Song - Single", 2001, False),
    ],
)
def test_cross_release_needs_packaging_and_precision(settings, provider, album, delta, joined):
    db = _replay(
        settings,
        _track("spotify", "s", "Singer", "Song", "Compilation", None, 180001),
        _track(provider, "b", "Singer", "Song", album, None, 180001 + delta),
    )
    assert (len({row["canonical_id"] for row in _maps(db)}) == 1) == joined


def test_repackage_counts_candidates_on_both_services(settings):
    duplicate = "apple"
    songs = [
        _track("spotify", "s1", "Artist", "Song", "Release", None, 180001),
        _track("apple", "a1", "Artist", "Song", "Song - Single", None, 180000),
        _track(duplicate, "z9", "Artist", "Song", "Another Release", None, 180001),
    ]
    db = _replay(settings, *songs)
    assert len({row["canonical_id"] for row in _maps(db)}) == 3
    assert "multiple_candidates" in {r["reason"] for r in _pending(db)}


def test_later_cross_release_isrc_needs_review_despite_priority(settings):
    db = _replay(
        settings,
        _track("spotify", "s", "A", "Song", "Release (Remastered)", "USABC1234567", 180001),
        _track("apple", "a", "A", "Song", "Release", "USDEF1234567", 180000),
        _track("apple", "z", "A", "Song", "Compilation", "USABC1234567", 180002),
    )
    by_id = {r["catalog_id"]: r["canonical_id"] for r in _maps(db)}
    assert len(set(by_id.values())) == 3
    assert "duplicate_recording" in {r["reason"] for r in _pending(db)}


def test_excluded_guest_credit_pair_cannot_join_through_third_service(settings):
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        insert_exclusion(conn, "apple", "a", "ytm", "y", "2025-01-01T00:00:00Z")
    db = _replay(
        settings,
        _track("spotify", "s", "A, B", "Song", "Release", "USABC1234567", 180001),
        _track("apple", "a", "A", "Song (feat. B)", "Release", "USABC1234567", 180000),
        _track("ytm", "y", "A", "Song (ft. B)", "Release - EP", None, 181000),
    )
    by_id = {r["provider"]: r["canonical_id"] for r in _maps(db)}
    assert by_id["apple"] == by_id["spotify"] != by_id["ytm"]


def test_remaster_packaging_and_display_text(settings):
    original = "Studio (Remastered / Rudy Van Gelder Edition)"
    db = _replay(
        settings,
        _track("spotify", "s", "Quartet", "Standard", original, None, 180000),
        _track("apple", "a", "Quartet", "Standard", "Studio", None, 183000),
    )
    with db.connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT norm_album, display_album FROM tracks")] == [
            ("studio", original)
        ]


@pytest.mark.parametrize(
    "apple_isrc,apple_clock,yt_clock,strong",
    [
        ("USABC1234567", 180002, 181000, True),
        (None, 180002, 181000, False),
        ("USABC1234567", 180010, 181000, False),
    ],
)
def test_untagged_title_single_clocks_support_review_only(
    settings, apple_isrc, apple_clock, yt_clock, strong
):
    db = _replay(
        settings,
        _track("spotify", "s", "Singer", "Song", "Collection", "USABC1234567", 180001),
        _track("apple", "a", "Singer", "Song", "Collection", apple_isrc, apple_clock),
        _track("ytm", "y", "Singer", "Song", "Song", None, yt_clock),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 2
    assert any(r["reason"] == "duplicate_recording" for r in _pending(db)) == strong


@pytest.mark.parametrize(
    "peer_artist,peer_isrc,joined",
    [("Lead, C, D, E", "USABC1234567", True), ("Lead, C, D, E", None, False)],
)
def test_disputed_fourth_credit_needs_third_service(settings, peer_artist, peer_isrc, joined):
    db = _replay(
        settings,
        _track(
            "spotify", "s", "Lead, B, C, D, E", "Song (Prod. P)", "Release", "USABC1234567", 180001
        ),
        _track("apple", "a", peer_artist, "Song", "Release", peer_isrc, 180002),
        _track("ytm", "y", "Lead, B, C, F", "Song (Prod. P)", "Release", None, 181000),
    )
    assert (len({r["canonical_id"] for r in _maps(db)}) == 1) == joined


def test_catalog_search_requires_unique_credit_match_and_reviews_repackages():
    from music_brain.sync.catalog_lookup import _classify

    row = dict(
        artist="A, B",
        title="Song",
        album="Song - Single",
        duration_ms=180001,
        identities=[("spotify", "s")],
    )
    track = _track("ytm", "y", "A", "Song (feat. B)", "Song", None, 181000)
    assert _classify(row, [track])[:2] == ("active", track)
    duplicate = track.model_copy(update={"catalog_id": "duplicate"})
    assert _classify(row, [track, duplicate])[-1] == "multiple_candidates"
    compilation = track.model_copy(update={"album": "Collection"})
    assert _classify(row, [compilation])[0] == "review"


def test_future_same_release_with_different_guest_blocks_truncation(settings):
    db = _replay(
        settings,
        _track("spotify", "s", "A, B, C, D, E", "Song", "Release", None, 180001),
        _track("ytm", "v1", "A, B, C, D", "Song", "Release", None, 181000),
        _track("ytm", "v2", "A, B, C, F", "Song", "Release", None, 181000),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 3
    assert "multiple_candidates" in {r["reason"] for r in _pending(db)}


def test_third_service_cannot_override_an_explicit_producer_conflict(settings):
    db = _replay(
        settings,
        _track(
            "spotify", "s", "Lead, B, C, D, E", "Song (Prod. P)", "Release", "USABC1234567", 180001
        ),
        _track("apple", "a", "Lead, C, D, E", "Song (Prod. Q)", "Release", "USABC1234567", 180002),
        _track("ytm", "y", "Lead, B, C, F", "Song (Prod. P)", "Release", None, 181000),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 2


def test_duplicate_isrc_needs_title_to_disambiguate(settings):
    db = _replay(
        settings,
        _track("spotify", "s1", "A", "", "First", "USABC1234567", 180000),
        _track("spotify", "s2", "A", "", "Second", "USABC1234567", 180000),
        _track("apple", "a", "A", "", "First", "USABC1234567", 180000),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 3
    assert "multiple_candidates" in {r["reason"] for r in _pending(db)}


def test_shared_title_keys_in_either_catalog_order(settings):
    left, right = ("夕暮れ (After Sunset)", "After Sunset 夕暮れ")
    for a, b in ((left, right), (right, left)):
        db = _replay(
            settings,
            _track("spotify", "s", "Artist", a, "Release - EP", None, 180004),
            _track("ytm", "y", "Artist", b, "Release", None, 182000),
        )
        assert len({row["canonical_id"] for row in _maps(db)}) == 1


@pytest.mark.parametrize(
    "other_artist,title,album,clock,reason",
    [
        ("Artist", "Bada", "Elsewhere", 180000, "album_mismatch"),
        ("Artist", "Bada", "Release (Deluxe Edition)", 180000, "version_mismatch"),
        ("Artist", "바타", "Release", 180000, None),
    ],
)
def test_romanization_never_overrides_recording_evidence(
    settings, other_artist, title, album, clock, reason
):
    db = _replay(
        settings,
        _track("spotify", "s", "Artist", "바다", "Release", None, 180000),
        _track("ytm", "y", other_artist, title, album, None, clock),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [r["reason"] for r in _pending(db)] == ([reason] if reason else [])


def test_ambiguous_short_or_homophonous_titles_stay_separate(settings):
    left, right = ("가치", "같이")
    db = _replay(
        settings,
        _track("spotify", "s", "Artist", left, "Collection", None, 180000),
        _track("ytm", "y", "Artist", right, "Collection", None, 180000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2


@pytest.mark.parametrize(
    "left_artist,right_artist,album,clock,expected",
    [
        ("Girl's Day", "걸스데이", "Release", 182000, True),
        ("Other", "걸스데이", "Release", 180000, False),
    ],
)
def test_localized_artist_identity_needs_release_and_clock(
    settings, left_artist, right_artist, album, clock, expected
):
    db = _replay(
        settings,
        _track("apple", "a", left_artist, "Song", "Release", None, 180000),
        _track("ytm", "y", right_artist, "Song", album, None, clock),
    )
    assert (len({row["canonical_id"] for row in _maps(db)}) == 1) == expected


@pytest.mark.parametrize(
    "artist,title,clock,joined",
    [("Group", "Song - Finale", 181000, True), ("Group", "Song - Finale", 181001, False)],
)
def test_inferred_credit_preserves_stored_display(settings, artist, title, clock, joined):
    db = _replay(
        settings,
        _track("apple", "a", "  ", "Group — Song - Finale", "", None, 180000),
        _track("ytm", "y", artist, title, "Collection", None, clock),
    )
    with db.connect() as conn:
        display = conn.execute(
            "SELECT display_artist, display_title FROM tracks "
            "WHERE norm_artist='group' AND display_title LIKE 'Group%'"
        ).fetchone()
    assert tuple(display) == ("  ", "Group — Song - Finale")
    assert (len({row["canonical_id"] for row in _maps(db)}) == 1) == joined


def test_secondary_keys_consider_future_provider_collisions(settings):
    left, right, artist, album, duplicate = ("바다", "Bada", "Artist", "Collection", "ytm")
    a = _track("spotify", "a", artist, left, album, None, 180123)
    b = _track("ytm", "b", "Artist", right, "Collection", None, 181000)
    c = (a if duplicate == "spotify" else b).model_copy(update={"catalog_id": "z"})
    db = _replay(settings, a, b, c)
    assert len({row["canonical_id"] for row in _maps(db)}) == 3
    assert "multiple_candidates" in {r["reason"] for r in _pending(db)}


@pytest.mark.parametrize(
    "precise,rounded,strong",
    [(200169, 201000, True), (200169, 200200, False), (200000, 201000, False)],
)
def test_cross_album_rounding_supports_review_only(settings, precise, rounded, strong):
    db = _replay(
        settings,
        _track("spotify", "s", "Lead, Guest", "Bright Lights", "Bright Lights", None, precise),
        _track("ytm", "y", "Lead", "Bright Lights (feat. Guest)", "Collection", None, rounded),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 2
    assert any(r["reason"] == "duplicate_recording" for r in _pending(db)) == strong


def test_rounded_clock_cannot_join_alternate_recordings(settings):
    qualifier = "Live"
    title = f"Night ({qualifier})"
    db = _replay(
        settings,
        _track("apple", "a", "Singer", title, "Night - Single", None, 180650),
        _track("ytm", "y", "Singer", title, "Album", None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2


def test_rounded_clock_requires_bilateral_uniqueness(settings):
    duplicate = "ytm"
    a = _track("spotify", "s", "Singer", "Bright Lights", "Bright Lights", None, 180002)
    b = _track("ytm", "y", "Singer", "Bright Lights", "Album", None, 181000)
    later = (a if duplicate == "spotify" else b).model_copy(
        update={"catalog_id": "z", "album": "Reissue"}
    )
    db = _replay(settings, a, b, later)
    assert len({row["canonical_id"] for row in _maps(db)}) == 3


def test_standard_in_other_performers_repertoire_blocks_rounded_single(settings):
    db = _replay(
        settings,
        _track("apple", "a", "Singer", "Autumn Keys", "Autumn Keys - Single", None, 180123),
        _track("ytm", "y", "Singer", "Autumn Keys", "Later Recordings", None, 181000),
        _track("spotify", "s", "Different Singer", "Autumn Keys", "Autumn Keys", None, 210123),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 3


def test_third_service_cannot_bridge_different_album_for_romanized_title(settings):
    db = _replay(
        settings,
        _track("spotify", "s", "Artist", "Bada", "Release", "USABC1234567", 180099),
        _track("apple", "a", "Artist", "Bada", "Different", "USABC1234567", 180098),
        _track("ytm", "y", "Artist", "바다", "Release", None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2


def test_partial_romanized_credit_goes_to_review(settings):
    db = _replay(
        settings,
        _track("apple", "a", "Lead, Guest, Extra", "Bada", "Release", None, 180001),
        _track("ytm", "y", "Lead, Guest", "바다", "Release", None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [row["reason"] for row in _pending(db)] == ["artist_mismatch"]


def test_romanized_catalog_hit_needs_library_uniqueness():
    from music_brain.sync.catalog_lookup import _classify

    source = dict(artist="Lead", title="Bada", album="Release", duration_ms=180001)
    candidate = _track("ytm", "y", "Lead", "바다", "Release", None, 181000)
    decision, chosen, candidates, _ = _classify(source, [candidate])
    assert (decision, chosen, candidates) == ("review", None, [candidate])


def test_title_single_cannot_bypass_romanized_group_album_guard(settings):
    db = _replay(
        settings,
        _track("spotify", "s", "Artist", "Bada", "Bada - Single", "USABC1234567", 180099),
        _track("apple", "a", "Artist", "바다", "Bada", "USABC1234567", 180098),
        _track("ytm", "y", "Artist", "Bada", "Release", None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [r["reason"] for r in _pending(db)] == ["album_mismatch"]


def test_album_comparison_preserves_display(settings):
    album, other_album = ("Paper Sky (With Bonus Tracks)", "Paper Sky (Bonus Track Version)")
    db = _replay(
        settings,
        _track("spotify", "s", "Lead", "Song", album, None, 180001),
        _track("apple", "a", "Lead", "Song", other_album, None, 180000),
    )
    with db.connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT display_album FROM tracks")] == [(album,)]
    assert _pending(db) == []


def test_guest_spelling_corroborates_all_three_recordings(settings):
    db = _replay(
        settings,
        _track(
            "spotify",
            "s",
            "Fenna, NO:EL, TOMI",
            "Rain Bells",
            "Rain Bells",
            "ZZABC0000001",
            210285,
        ),
        _track(
            "apple",
            "a",
            "Fenna",
            "Rain Bells (feat. Tomi & NOEL)",
            "Rain Bells - EP",
            "XYABC0000002",
            210286,
        ),
        _track(
            "ytm",
            "y",
            "Fenna",
            "Rain Bells(빗소리) (feat. NO:EL & Tomi)",
            "Rain Bells",
            None,
            211000,
        ),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 1
    assert _pending(db) == []


@pytest.mark.parametrize(
    "artist,guest,album,other_album,reason",
    [
        ("Lead, SHIN YONGJAE", "Shin Yong Jae", "Show EP4", "Show Episode 4", None),
        ("Lead, NO:EL", "NOEL", "Show", "Show", "artist_mismatch"),
        ("Lead, Guest", "Guest", "Show (feat. A)", "Show (feat. B)", "artist_mismatch"),
    ],
)
def test_collaborator_spelling_needs_full_matching_evidence(
    settings, artist, guest, album, other_album, reason
):
    db = _replay(
        settings,
        _track("spotify", "s", artist, "Song", album, None, 180000),
        _track("ytm", "y", "Lead", f"Song (feat. {guest})", other_album, None, 180000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == (2 if reason else 1)
    assert [row["reason"] for row in _pending(db)] == ([reason] if reason else [])


def test_collaborator_spelling_keeps_competing_copies_in_review(settings):
    a = _track("apple", "a", "Lead", "Song (feat. Shin Yong Jae)", "Show", None, 180000)
    b = _track("spotify", "s", "Lead, Shin Yongjae", "Song", "Show", None, 180000)
    db = _replay(settings, a, b, a.model_copy(update={"catalog_id": "later"}))
    assert len({row["canonical_id"] for row in _maps(db)}) == 3
    assert {row["reason"] for row in _pending(db)} == {"multiple_candidates"}


def test_conflicting_isrc_and_clock_keep_guest_spelling_in_review(settings):
    db = _replay(
        settings,
        _track("apple", "a", "Lead", "Song (feat. Shin Yong Jae)", "Show", "USABC1234567", 180002),
        _track("spotify", "s", "Lead, Shin Yongjae", "Song", "Show", "GBABC1234567", 180000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [row["reason"] for row in _pending(db)] == ["recording_mismatch"]


def test_packaging_never_proves_a_cross_album_recording(settings):
    title, album, other_album, reason = (
        "Song",
        "Song (feat. Guest)",
        "Compilation",
        "album_mismatch",
    )
    db = _replay(
        settings,
        _track("apple", "a", "Lead", title, album, None, 180001),
        _track("ytm", "y", "Lead", "Song", other_album, None, 181000),
    )
    assert len({row["canonical_id"] for row in _maps(db)}) == 2
    assert [row["reason"] for row in _pending(db)] == [reason]


def test_relabel_preserves_old_skipped_review_for_the_same_recordings(settings):
    left = _track("spotify", "s", "Lead", "Song (feat. First)", "Release", None, 180000)
    right = _track("apple", "a", "Lead", "Song (feat. Other)", "Release", None, 180000)
    db = _replay(settings, left, right)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET status='skipped', reason='version_mismatch', "
            "review_id='old-version-review'"
        )
    _replay(settings, left, right)
    assert _pending(db) == []
    replacement = right.model_copy(update={"catalog_id": "new"})
    _replay(settings, left, replacement)
    assert [r["reason"] for r in _pending(db)] == ["artist_mismatch"]


def test_album_guest_removal_cannot_pick_first_of_two_releases(settings):
    duplicate_provider = "spotify"
    other = "apple" if duplicate_provider == "spotify" else "spotify"
    db = _replay(
        settings,
        _track(duplicate_provider, "a", "Lead", "Song", "Show (feat. First)", None, 180000),
        _track(duplicate_provider, "z", "Lead", "Song", "Show (feat. Second)", None, 180000),
        _track(other, "peer", "Lead", "Song", "Show", None, 180000),
    )
    assert len({r["canonical_id"] for r in _maps(db)}) == 3
    assert {r["reason"] for r in _pending(db)} == {"multiple_candidates"}


def test_unresolved_guest_conflict_is_low_confidence_in_both_matchers(settings):
    from music_brain.matching.reviews import list_review_page
    from music_brain.sync.catalog_lookup import _classify

    left = _track("apple", "a", "Lead", "Song (feat. First)", "Release", None, 180000)
    right = _track("ytm", "y", "Lead", "Song (feat. Second)", "Release", None, 180000)
    review, = list_review_page(_replay(settings, left, right))["reviews"]
    assert (review["reason"], review["confidence_tier"]) == ("artist_mismatch", "low")
    assert _classify(left.model_dump(), [right]) == ("review", None, [right], "artist_mismatch")


def test_apple_single_is_not_queued_against_album_slot_taken_by_isrc(settings: Settings) -> None:
    """Wind Lamps — Wind Chime: the later exact ISRC owns the Apple slot."""
    database = init_db(settings.db_path)
    album_isrc = "ZZABC0000003"
    single_isrc = "ZZABC0000004"
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [
                    _track(
                        "spotify",
                        "s-album",
                        "Wind Lamps",
                        "Wind Chime",
                        "Wind Chime",
                        album_isrc,
                        180000,
                    )
                ],
            ),
            "apple": _dump(
                "apple",
                [
                    _track(
                        "apple",
                        "1111111111",
                        "Wind Lamps",
                        "Wind Chime",
                        "Wind Chime - Single",
                        single_isrc,
                        180000,
                        "i.single",
                    ),
                    _track(
                        "apple",
                        "2222222222",
                        "Wind Lamps",
                        "Wind Chime",
                        "Wind Chime",
                        album_isrc,
                        180000,
                        "i.album",
                    ),
                ],
            ),
        },
    )
    with database.connect() as conn:
        album = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'apple' AND catalog_id = '2222222222'
            """
        ).fetchone()["canonical_id"]
        single = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'apple' AND catalog_id = '1111111111'
            """
        ).fetchone()["canonical_id"]
        spotify = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'spotify' AND catalog_id = 's-album'
            """
        ).fetchone()["canonical_id"]
    assert album == spotify
    assert single != album
    for review in _pending(database):
        source = json.loads(review["source_track_json"])
        candidates = json.loads(review["candidates_json"])
        assert source["catalog_id"] != "1111111111"
        assert all(item.get("canonical_id") != album for item in candidates)
    assert _pending(database) == []


def test_isrc_hidden_sibling_does_not_offer_an_occupied_provider(settings: Settings) -> None:
    database = init_db(settings.db_path)
    apply_dumps(
        database,
        {
            "spotify": _dump(
                "spotify",
                [
                    _track(
                        "spotify", "sp-other", "Tivra", "潮汐", "63", "USABC1234567", 180000
                    )
                ],
            ),
            "apple": _dump(
                "apple",
                [
                    _track(
                        "apple",
                        "a-tides",
                        "Tivra",
                        "Tides",
                        "63",
                        "USABC1234567",
                        180000,
                        "i.tides",
                    ),
                    _track(
                        "apple",
                        "a-live",
                        "Tivra",
                        "Tides (Live)",
                        "63",
                        None,
                        200000,
                        "i.live",
                    ),
                ],
            ),
            "ytm": _dump(
                "ytm",
                [_track("ytm", "y-live", "Tivra", "Tides (Live)", "63", None, 180000)],
            ),
        },
    )
    with database.connect() as conn:
        joined = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'spotify' AND catalog_id = 'sp-other'
            """
        ).fetchone()["canonical_id"]
        apple_album = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'apple' AND catalog_id = 'a-tides'
            """
        ).fetchone()["canonical_id"]
        apple_live = conn.execute(
            """
            SELECT canonical_id FROM track_provider_map
            WHERE provider = 'apple' AND catalog_id = 'a-live'
            """
        ).fetchone()["canonical_id"]
    assert apple_album == joined
    assert apple_live != joined
    pending = _pending(database)
    ytm = [
        row
        for row in pending
        if json.loads(row["source_track_json"])["catalog_id"] == "y-live"
    ]
    assert [row["reason"] for row in ytm] == ["version_mismatch"]
    for review in pending:
        source = json.loads(review["source_track_json"])
        if source["catalog_id"] != "a-live":
            continue
        candidates = json.loads(review["candidates_json"])
        assert all(item.get("canonical_id") != joined for item in candidates)


def test_refresh_moves_catalog_owners_across_batches_and_preserves_manual_slot(settings):
    db = init_db(settings.db_path)
    tracks = [
        _track("apple", f"a{i:03}", "Artist", f"Track {i}", "Album", None, 180000, f"i.{i}")
        for i in range(302)
    ]
    dumps = {"apple": _dump("apple", tracks)}
    apply_dumps(db, dumps)
    original = {r["catalog_id"]: r["canonical_id"] for r in _maps(db)}
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET catalog_id = CASE catalog_id "
            "WHEN 'a000' THEN 'a301' ELSE 'a000' END WHERE catalog_id IN ('a000', 'a301')"
        )
        conn.execute(
            "UPDATE track_provider_map SET catalog_id = 'other', match_tier = 'manual' "
            "WHERE catalog_id = 'a001'"
        )

    apply_dumps(db, dumps)
    rows = _maps(db)
    expected = dict(original)
    expected["other"] = expected.pop("a001")
    assert len(rows) == len(expected)
    assert {r["catalog_id"]: r["canonical_id"] for r in rows} == expected
    manual = [r for r in rows if r["match_tier"] == "manual"]
    assert [(r["catalog_id"], r["library_item_id"]) for r in manual] == [("other", "i.1")]


def test_classical_optional_roman_numeral_and_swapped_co_artists():
    from music_brain.matching.matcher import metadata_relation
    from music_brain.sync.catalog_lookup import _classify

    # Exact same album + swapped Conductor & Ensemble + optional Roman numeral -> match.
    assert (
        metadata_relation(
            artist="Tobin Alder & Mistvale Wind Symphony",
            title="Coastal Lanterns: Reeds",
            album="Composer's Collection: Lina Frost",
            duration_ms=96_000,
            provider="ytm",
            other_provider="apple",
            other_artist="Mistvale Wind Symphony & Tobin Alder",
            other_title="Coastal Lanterns: III. Reeds",
            other_album="Composer's Collection: Lina Frost",
            other_duration_ms=95_587,
        )
        == "match"
    )

    # Different movement numerals must NEVER match.
    assert (
        metadata_relation(
            artist="Mistvale Wind Symphony & Tobin Alder",
            title="Coastal Lanterns: I. Allegro",
            album="Composer's Collection: Lina Frost",
            duration_ms=96_000,
            other_artist="Mistvale Wind Symphony & Tobin Alder",
            other_title="Coastal Lanterns: II. Allegro",
            other_album="Composer's Collection: Lina Frost",
            other_duration_ms=96_000,
        )
        == "far"
    )

    # Live version tag must still block auto-match.
    assert (
        metadata_relation(
            artist="Tobin Alder & Mistvale Wind Symphony",
            title="Coastal Lanterns: Reeds",
            album="Composer's Collection: Lina Frost",
            duration_ms=96_000,
            other_artist="Mistvale Wind Symphony & Tobin Alder",
            other_title="Coastal Lanterns: III. Reeds (Live)",
            other_album="Composer's Collection: Lina Frost",
            other_duration_ms=95_587,
        )
        == "version"
    )

    # Catalog lookup auto-selects the real studio album over a live Spring Festival candidate.
    row = {
        "canonical_id": "trk_test",
        "artist": "Tobin Alder & Mistvale Wind Symphony",
        "title": "Coastal Lanterns: Reeds",
        "album": "Composer's Collection: Lina Frost",
        "duration_ms": 96_000,
        "identities": [("ytm", "example0001")],
    }
    festival = _track(
        "apple",
        "333333333",
        "Tobin Alder & Mistvale Wind Symphony",
        "Coastal Lanterns: Reeds",
        "Spring Festival: The Mistvale Wind Symphony",
        "ZZABC0000005",
        90_667,
    )
    studio = _track(
        "apple",
        "4444444444",
        "Mistvale Wind Symphony & Tobin Alder",
        "Coastal Lanterns: III. Reeds",
        "Composer's Collection: Lina Frost",
        None,
        95_587,
    )
    status, chosen, candidates, reason = _classify(row, [festival, studio])
    assert status == "active"
    assert chosen is not None and chosen.catalog_id == "4444444444"
    assert candidates == [] and reason is None


def test_audit_matches_swapped_co_artists_and_movement_numeral(settings):
    db = init_db(settings.db_path)
    apply_dumps(
        db,
        {
            "ytm": _dump(
                "ytm",
                [
                    _track(
                        "ytm",
                        "example0001",
                        "Tobin Alder & Mistvale Wind Symphony",
                        "Coastal Lanterns: Reeds",
                        "Composer's Collection: Lina Frost",
                        None,
                        96_000,
                    )
                ],
            ),
            "apple": _dump(
                "apple",
                [
                    _track(
                        "apple",
                        "4444444444",
                        "Mistvale Wind Symphony & Tobin Alder",
                        "Coastal Lanterns: III. Reeds",
                        "Composer's Collection: Lina Frost",
                        None,
                        95_587,
                    )
                ],
            ),
        },
    )
    rows = _maps(db)
    assert len({r["canonical_id"] for r in rows}) == 1
    assert {r["provider"] for r in rows} == {"ytm", "apple"}


def test_live_history_does_not_resolve_an_unchanged_recording_review(settings):
    other_pinned = False
    from music_brain.db import utcnow
    from music_brain.ingest.snapshots import _write_snapshot

    a = _track("apple", "a", "Artist", "Title", "First", None, 180_111)
    b = _track("ytm", "b", "Artist", "Title", "Second", None, 182_000)
    db = _replay(settings, a, b)
    (pending,) = _pending(db)
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET research_json='{}'")
        _write_snapshot(conn, "ytm", "live:likes", [], utcnow())
        if not other_pinned:
            conn.execute("DELETE FROM likes WHERE canonical_id != ?", (pending["canonical_id"],))
    b.duration_ms = 182_100
    for _ in range(2):
        _replay(settings, a, b)
        (after,) = _pending(db)
        assert after["review_id"] == pending["review_id"]
        assert after["research_json"] == "{}"
        assert json.loads(after["source_track_json"])["duration_ms"] == 182_100
    with db.transaction() as conn:
        insert_exclusion(conn, "apple", "a", "ytm", "b", utcnow())
    _replay(settings, a, b)
    assert not _pending(db)
