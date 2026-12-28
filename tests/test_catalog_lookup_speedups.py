"""Album-batch lookups keep the strict matcher."""

import json
from contextlib import AsyncExitStack

import httpx
import pytest

from music_brain.auth import spotify
from music_brain.db import init_db, read_catalog_cooldowns, update_provider_account
from music_brain.ingest.http import ProviderAuthExpired
from music_brain.ingest.models import RemoteTrack
from music_brain.secrets_store import SecretsStore
from music_brain.sync import catalog_lookup as lookup
from tests.http_mock import install_mock


@pytest.fixture(autouse=True)
def no_search_delay(settings, monkeypatch):
    monkeypatch.setattr(settings, "catalog_search_delay_seconds", 0)


def setup_catalog(settings, *providers):
    db = init_db(settings.db_path)
    store = SecretsStore(settings.secrets_dir)
    records = {
        "spotify": {"access_token": "fake-a", "refresh_token": "fake-r"},
        "apple": {},
    }
    for provider in providers:
        store.write(provider, {**records[provider], "generation": "original"})
        with db.transaction() as conn:
            update_provider_account(conn, provider, auth_status="connected", storefront="us")
    return db, store


def seed(db, rows):
    with db.transaction() as conn:
        for row in rows:
            conn.execute(
                """
                INSERT INTO tracks (
                    canonical_id, display_title, display_artist, display_album, duration_ms, isrc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    row["canonical_id"],
                    row["title"],
                    row.get("artist", "Ada"),
                    row.get("album", "Blue"),
                    row.get("duration_ms", 180000),
                    row.get("isrc"),
                ),
            )
            conn.execute("INSERT INTO likes (canonical_id) VALUES (?)", (row["canonical_id"],))


def full_track(
    title,
    catalog_id,
    *,
    album_id="alb1",
    album="Blue",
    album_type="album",
    total_tracks=2,
    isrc=None,
    explicit=False,
    duration_ms=180000,
):
    item = {
        "id": catalog_id,
        "name": title,
        "artists": [{"name": "Ada"}],
        "album": {
            "name": album,
            "id": album_id,
            "album_type": album_type,
            "total_tracks": total_tracks,
        },
        "duration_ms": duration_ms,
        "explicit": explicit,
    }
    if isrc:
        item["external_ids"] = {"isrc": isrc}
    return item


def album_item(title, catalog_id, *, explicit=False, duration_ms=180000):
    return {
        "id": catalog_id,
        "name": title,
        "type": "track",
        "artists": [{"name": "Ada"}],
        "duration_ms": duration_ms,
        "explicit": explicit,
    }


def search_body(*items):
    return httpx.Response(200, json={"tracks": {"items": list(items)}})


def album_body(items, *, offset=0, total=None):
    total = len(items) if total is None else total
    end = offset + len(items)
    nxt = f"https://api.spotify.com/v1/albums/alb1/tracks?offset={end}&limit=50"
    return httpx.Response(
        200,
        json={
            "items": items,
            "offset": offset,
            "limit": 50,
            "next": nxt if end < total else None,
            "total": total,
        },
    )


def anchored_album(*siblings, anchor_id="anchor"):
    return album_body([album_item("Anchor", anchor_id), *siblings])


def album_page(offset, total):
    items = [album_item("Moon", f"t{i}") for i in range(offset, min(offset + 50, total))]
    return album_body(items, offset=offset, total=total)


def spotify_maps(db):
    with db.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                """
                SELECT canonical_id, catalog_id, match_tier, status
                FROM track_provider_map WHERE provider = 'spotify'
                ORDER BY canonical_id
                """
            )
        ]


def apple_song(catalog_id, title, *, isrc=None, rating=None):
    attributes = {
        "name": title,
        "artistName": "Ada",
        "albumName": "Blue",
        "durationInMillis": 180000,
    }
    if isrc:
        attributes["isrc"] = isrc
    if rating:
        attributes["contentRating"] = rating
    return {"id": str(catalog_id), "type": "songs", "attributes": attributes}


@pytest.mark.parametrize("budget", [None, 2])
async def test_spotify_album_batch_resolves_five_tracks_in_two_calls(settings, monkeypatch, budget):
    db, store = setup_catalog(settings, "spotify")
    titles = ["One", "Two", "Three", "Four", "Five"]
    seed(
        db,
        [
            {
                "canonical_id": f"t{index}",
                "title": title,
                "isrc": "USABC1234567" if index == 0 else None,
            }
            for index, title in enumerate(titles)
        ],
    )
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/search"):
            assert request.url.params["q"] == "isrc:USABC1234567"
            return search_body(full_track("One", "one", isrc="USABC1234567", total_tracks=5))
        assert request.url.path == "/v1/albums/alb1/tracks"
        return album_body([album_item(title, title.lower()) for title in titles])

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(
        settings, db, store, request_budget=budget
    )
    assert calls == ["/v1/search", "/v1/albums/alb1/tracks"]
    assert result["resolved"] == 5 and result["unavailable"] == 0 and result["reviewed"] == 0
    assert spotify_maps(db) == [
        ("t0", "one", "isrc", "active"),
        ("t1", "two", "strict_meta", "active"),
        ("t2", "three", "strict_meta", "active"),
        ("t3", "four", "strict_meta", "active"),
        ("t4", "five", "strict_meta", "active"),
    ]


async def test_album_batch_searches_unmatched_personal_ambiguous_and_live(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-personal", "title": "Personal Upload"},
            {"canonical_id": "c-song", "title": "Song"},
            {"canonical_id": "d-twin", "title": "Twin"},
        ],
    )
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if "/albums/" in request.url.path:
            return album_body(
                [
                    album_item("Anchor", "anchor"),
                    album_item("Song (Live)", "live-song"),
                    album_item("Twin", "twin-a"),
                    album_item("Twin", "twin-b"),
                ]
            )
        query = request.url.params["q"]
        if query.startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567", total_tracks=4))
        if "Personal Upload" in query:
            return search_body(full_track("Personal Upload", "personal-hit"))
        if query.endswith("Song"):
            return search_body(full_track("Song", "studio-song"))
        if "Twin" in query:
            return search_body(full_track("Twin", "twin-search"))
        return search_body()

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert result["resolved"] == 4
    assert calls.count("/v1/albums/alb1/tracks") == 1
    assert calls.count("/v1/search") == 4
    assert spotify_maps(db) == [
        ("a-anchor", "anchor", "isrc", "active"),
        ("b-personal", "personal-hit", "strict_meta", "active"),
        ("c-song", "studio-song", "strict_meta", "active"),
        ("d-twin", "twin-search", "strict_meta", "active"),
    ]


async def test_clean_source_does_not_bind_explicit_album_sibling(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-moon", "title": "Moon"},
        ],
    )
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO track_provider_map
                (canonical_id, provider, catalog_id, status, raw_json)
            VALUES ('b-moon', 'apple', 'apple-moon', 'active', ?)
            """,
            (json.dumps({"content_rating": "clean", "explicit": False}),),
        )
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if "/albums/" in request.url.path:
            return anchored_album(album_item("Moon", "explicit-moon", explicit=True))
        query = request.url.params["q"]
        if query.startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return search_body(full_track("Moon", "clean-moon", explicit=False))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert result["resolved"] == 2
    assert "/v1/search" in calls[2:]
    assert spotify_maps(db) == [
        ("a-anchor", "anchor", "isrc", "active"),
        ("b-moon", "clean-moon", "strict_meta", "active"),
    ]


async def test_album_pagination_binds_the_later_page(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    titles = ["One", "Two", "Three", "Four", "Five"]
    seed(
        db,
        [
            {
                "canonical_id": f"t{index}",
                "title": title,
                "isrc": "USABC1234567" if index == 0 else None,
            }
            for index, title in enumerate(titles)
        ],
    )
    pages = []

    def handler(request):
        if request.url.path.endswith("/search"):
            assert request.url.params["q"].startswith("isrc:")
            return search_body(full_track("One", "one", isrc="USABC1234567", total_tracks=53))
        pages.append(request.url.params.get("offset", "0"))
        if request.url.params.get("offset") is None:
            filler = [album_item("Interlude", f"extra{i}") for i in range(48)]
            return album_body(
                [album_item("One", "one"), album_item("Two", "two"), *filler], total=53
            )
        return album_body(
            [album_item(title, title.lower()) for title in titles[2:]], offset=50, total=53
        )

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert pages == ["0", "50"]
    assert result["resolved"] == 5
    assert {row[0]: row[1] for row in spotify_maps(db)}["t4"] == "five"


async def test_album_page_cap_caches_empty_when_still_paginated(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    pages = []

    def handler(request):
        offset = int(request.url.params.get("offset", "0"))
        pages.append(offset)
        return album_page(offset, 201)

    install_mock(monkeypatch, spotify, handler)
    async with AsyncExitStack() as clients:
        queries = await lookup.CatalogQueries.open("spotify", clients, db, store, 0)
        first = await queries.spotify_album_tracks("alb1", "Blue", None)
        cached_requests = queries.requests_made
        second = await queries.spotify_album_tracks("alb1", "Blue", None)
        assert queries.requests_made == cached_requests
    assert pages == [0, 50, 100, 150]
    assert first == []
    assert second == []


async def test_album_four_pages_return_tracks_when_the_last_page_ends(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    pages = []

    def handler(request):
        offset = int(request.url.params.get("offset", "0"))
        pages.append(offset)
        return album_page(offset, 200)

    install_mock(monkeypatch, spotify, handler)
    async with AsyncExitStack() as clients:
        queries = await lookup.CatalogQueries.open("spotify", clients, db, store, 0)
        tracks = await queries.spotify_album_tracks("alb1", "Blue", None)
    assert pages == [0, 50, 100, 150]
    assert [track.catalog_id for track in tracks] == [f"t{i}" for i in range(200)]


@pytest.mark.parametrize(("budget", "resolved"), [(0, 0), (1, 1)])
async def test_request_budget_stops_without_losing_checkpoints(
    settings, monkeypatch, budget, resolved
):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-two", "title": "Two"},
            {"canonical_id": "c-three", "title": "Three"},
        ],
    )

    def handler(request):
        if "/albums/" in request.url.path:
            return anchored_album(album_item("Two", "two"), album_item("Three", "three"))
        return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(
        settings, db, store, request_budget=budget
    )
    assert result["resolved"] == resolved
    assert result["unavailable"] == 0
    assert "budget" in result["warnings"][0]
    maps = spotify_maps(db)
    if resolved == 0:
        assert maps == []
    else:
        assert maps == [("a-anchor", "anchor", "isrc", "active")]


async def test_album_server_error_falls_back_to_per_track_search(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-two", "title": "Two"},
        ],
    )

    def handler(request):
        if "/albums/" in request.url.path:
            return httpx.Response(500, json={"error": "nope"})
        query = request.url.params["q"]
        if query.startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return search_body(full_track("Two", "two"))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert result["resolved"] == 2 and result["warnings"] == []
    assert spotify_maps(db) == [
        ("a-anchor", "anchor", "isrc", "active"),
        ("b-two", "two", "strict_meta", "active"),
    ]
    with db.connect() as conn:
        assert read_catalog_cooldowns(conn)["spotify"] is None


def _anchor_pair(db):
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-two", "title": "Two"},
        ],
    )


async def observe_lookups(db, store):
    events = []
    rows = lookup._missing_work(db, ["spotify"], "likes_only", False)["spotify"]
    async with AsyncExitStack() as clients:
        queries = await lookup.CatalogQueries.open("spotify", clients, db, store, 0)
        queries.spotify_album_observer = lambda chosen, tracks: events.append((chosen, tracks))
        progress = lookup.LookupProgress("likes_only", len(rows))
        await lookup._resolve_rows(queries, rows, db, progress, None, None)
    return events, queries


async def test_observer_receives_active_search_then_complete_page(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)

    def handler(request):
        if request.url.path.endswith("/search"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return anchored_album(album_item("Two", "album-two"))

    install_mock(monkeypatch, spotify, handler)
    events, queries = await observe_lookups(db, store)
    (chosen, first), (anchor, page) = events
    assert first is None and chosen.catalog_id == "anchor"
    assert chosen.raw_metadata["album_id"] == "alb1"
    assert chosen.raw_metadata["album_type"] == "album"
    assert chosen.raw_metadata["total_tracks"] == 2
    assert anchor == chosen
    assert [track.catalog_id for track in page] == ["anchor", "album-two"]
    assert queries.requests_made == 2
    assert spotify_maps(db)[1] == ("b-two", "album-two", "strict_meta", "active")


async def test_observer_skips_match_that_lost_its_slot(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)

    def handler(request):
        assert request.url.path.endswith("/search")
        if request.url.params["q"].startswith("isrc:"):
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO track_provider_map "
                    "(canonical_id, provider, catalog_id, match_tier, status) "
                    "VALUES ('a-anchor', 'spotify', 'manual', 'manual', 'active')"
                )
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return search_body(full_track("Two", "one"), full_track("Two", "two"))

    install_mock(monkeypatch, spotify, handler)
    events, queries = await observe_lookups(db, store)
    assert not events
    assert queries.requests_made == 2
    assert spotify_maps(db)[0] == ("a-anchor", "manual", "manual", "active")


async def test_unusable_release_skips_album_get(settings, monkeypatch):
    metadata = {"album": "Another Release"}
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)

    def handler(request):
        assert request.url.path.endswith("/search")
        if request.url.params["q"].startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567", **metadata))
        return search_body(full_track("Two", "searched-two"))

    install_mock(monkeypatch, spotify, handler)
    events, queries = await observe_lookups(db, store)
    expected = [("searched-two", None)]
    if "album" in metadata:
        # Another album with the same ISRC is a review, never an active anchor.
        assert spotify_maps(db)[0][-1] == "needs_review"
    else:
        expected.insert(0, ("anchor", None))
    assert [(track.catalog_id, page) for track, page in events] == expected
    assert queries.requests_made == 2


@pytest.mark.parametrize(
    ("corrupt", "total"),
    [
        pytest.param(lambda p: p["items"][2].update(id="anchor"), 3, id="duplicate-id"),
        pytest.param(lambda p: p.update(total=4), 4, id="truncated"),
    ],
)
async def test_invalid_page_cannot_bind_or_reach_observer(settings, monkeypatch, corrupt, total):
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)
    body = anchored_album(album_item("Two", "album-two"), album_item("Other", "extra")).json()
    corrupt(body)

    def handler(request):
        if request.url.path == "/v1/albums/alb1/tracks":
            return httpx.Response(200, json=body)
        assert request.url.path.endswith("/search")
        if request.url.params["q"].startswith("isrc:"):
            return search_body(
                full_track("Anchor", "anchor", isrc="USABC1234567", total_tracks=total)
            )
        return search_body(full_track("Two", "searched-two"))

    install_mock(monkeypatch, spotify, handler)
    events, queries = await observe_lookups(db, store)
    assert queries.requests_made == 3
    assert not queries.album_cache
    assert [(track.catalog_id, page) for track, page in events] == [
        ("anchor", None),
        ("searched-two", None),
    ]
    assert spotify_maps(db)[1] == ("b-two", "searched-two", "strict_meta", "active")


async def test_interrupted_album_fetch_never_caches_first_page(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    install_mock(monkeypatch, spotify, lambda _: album_page(0, 51))
    async with AsyncExitStack() as clients:
        queries = await lookup.CatalogQueries.open(
            "spotify", clients, db, store, 0, request_budget=1
        )
        with pytest.raises(lookup.BudgetExhausted):
            await queries.spotify_album_tracks("alb1", "Blue", None)
        assert queries.requests_made == 1
        assert not queries.album_cache


async def test_observer_supplied_cache_still_must_match_release(settings, monkeypatch):
    metadata = {"album": "Blue (Deluxe Edition)"}
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)
    events = []

    def handler(request):
        assert request.url.path.endswith("/search")
        if request.url.params["q"].startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return search_body(full_track("Two", "searched-two"))

    def observe(chosen, tracks):
        events.append((chosen.catalog_id, tracks))
        if chosen.catalog_id == "anchor":
            queries.album_cache["alb1"] = [
                chosen,
                lookup._spotify_track(full_track("Two", "other-two", **metadata)),
            ]

    install_mock(monkeypatch, spotify, handler)
    rows = lookup._missing_work(db, ["spotify"], "likes_only", False)["spotify"]
    async with AsyncExitStack() as clients:
        queries = await lookup.CatalogQueries.open("spotify", clients, db, store, 0)
        queries.spotify_album_observer = observe
        progress = lookup.LookupProgress("likes_only", len(rows))
        await lookup._resolve_rows(queries, rows, db, progress, None, None)
        assert not queries.album_cache
    assert events == [("anchor", None), ("searched-two", None)]
    assert spotify_maps(db)[1] == ("b-two", "searched-two", "strict_meta", "active")


async def test_album_rate_limit_stops_after_the_checkpoint(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)

    def limited(request):
        if "/albums/" in request.url.path:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))

    install_mock(monkeypatch, spotify, limited)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert result["resolved"] == 1
    assert "rate limited" in result["warnings"][0]
    assert spotify_maps(db) == [("a-anchor", "anchor", "isrc", "active")]
    with db.connect() as conn:
        assert read_catalog_cooldowns(conn)["spotify"] is not None


async def test_album_auth_error_propagates_after_the_checkpoint(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    _anchor_pair(db)

    def unauthorized(request):
        if "/albums/" in request.url.path:
            return httpx.Response(401, json={"error": "expired"})
        return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))

    install_mock(monkeypatch, spotify, unauthorized)
    with pytest.raises(ProviderAuthExpired):
        await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert spotify_maps(db) == [("a-anchor", "anchor", "isrc", "active")]


def test_source_rating_reads_apple_raw_json(settings):
    db, _store = setup_catalog(settings, "apple", "spotify")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                canonical_id, display_title, display_artist, display_album, duration_ms
            ) VALUES ('song', 'Moon', 'Ada', 'Blue', 180000)
            """
        )
        conn.execute(
            """
            INSERT INTO track_provider_map
                (canonical_id, provider, catalog_id, status, raw_json)
            VALUES ('song', 'apple', 'apple-song', 'active', ?)
            """,
            (json.dumps({"attributes": {"contentRating": "explicit"}}),),
        )
    explicit = RemoteTrack(
        provider="spotify",
        catalog_id="explicit",
        artist="Ada",
        title="Moon",
        album="Blue",
        duration_ms=180000,
        explicit=True,
        content_rating="explicit",
    )
    unmarked = explicit.model_copy(
        update={"catalog_id": "plain", "explicit": False, "content_rating": None}
    )
    clean = explicit.model_copy(
        update={"catalog_id": "clean", "explicit": False, "content_rating": "clean"}
    )
    assert lookup._source_rating(db, {"canonical_id": "song"}) == "explicit"
    assert lookup._is_explicit_compatible("explicit", explicit)
    assert not lookup._is_explicit_compatible("explicit", unmarked)
    assert not lookup._is_explicit_compatible("clean", explicit)
    assert lookup._is_explicit_compatible("clean", clean)
    assert lookup._is_explicit_compatible("unmarked", unmarked)
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO track_provider_map
                (canonical_id, provider, catalog_id, status, raw_json)
            VALUES ('song', 'spotify', 'sp-song', 'active', ?)
            """,
            (json.dumps({"explicit": False}),),
        )
    assert lookup._source_rating(db, {"canonical_id": "song"}) == "conflict"
    assert not lookup._is_explicit_compatible("conflict", explicit)


def _queries(handler):
    found = []

    def wrapped(request):
        if request.url.path.endswith("/search"):
            found.append(request.url.params["q"])
        return handler(request)

    return found, wrapped


async def test_isrc_sibling_binds_from_album_within_duration_window(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-moon", "title": "Moon", "isrc": "USIB00000001"},
        ],
    )
    queries, wrapped = _queries(
        lambda request: (
            search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
            if request.url.path.endswith("/search")
            else anchored_album(album_item("Moon", "album-moon", duration_ms=181500))
        )
    )

    def handler(request):
        return wrapped(request)

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert queries == ["isrc:USABC1234567"]
    assert result["resolved"] == 2 and result["unavailable"] == 0
    assert spotify_maps(db) == [
        ("a-anchor", "anchor", "isrc", "active"),
        ("b-moon", "album-moon", "strict_meta", "active"),
    ]


async def test_isrc_sibling_skips_album_cache_unless_anchor_is_exact_isrc(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor"},
            {"canonical_id": "b-moon", "title": "Moon", "isrc": "USIB00000001"},
        ],
    )
    queries = []

    def handler(request):
        if request.url.path.endswith("/search"):
            queries.append(request.url.params["q"])
            if request.url.params["q"].startswith("isrc:"):
                return search_body(full_track("Moon", "from-isrc", isrc="USIB00000001"))
            return search_body(full_track("Anchor", "anchor-search"))
        pytest.fail("No eligible album sibling, use per-track search")

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert "isrc:USIB00000001" in queries
    assert result["resolved"] == 2
    assert spotify_maps(db) == [
        ("a-anchor", "anchor-search", "strict_meta", "active"),
        ("b-moon", "from-isrc", "isrc", "active"),
    ]


async def test_isrc_sibling_skips_album_cache_when_edition_differs(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-moon", "title": "Moon", "isrc": "USIB00000001"},
        ],
    )
    queries = []

    def handler(request):
        if request.url.path.endswith("/search"):
            queries.append(request.url.params["q"])
            if request.url.params["q"].startswith("isrc:USIB"):
                return search_body(full_track("Moon", "from-isrc", isrc="USIB00000001"))
            return search_body(
                full_track("Anchor", "anchor", album="Blue (Deluxe Edition)", isrc="USABC1234567")
            )
        pytest.fail("No eligible album sibling, use per-track search")

    install_mock(monkeypatch, spotify, handler)
    await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert "isrc:USIB00000001" in queries
    assert {row[0]: row[1] for row in spotify_maps(db)}["b-moon"] == "from-isrc"


async def test_isrc_sibling_skips_album_cache_when_duration_disagrees(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {
                "canonical_id": "b-moon",
                "title": "Moon",
                "isrc": "USIB00000001",
                "duration_ms": 180000,
            },
        ],
    )
    queries = []

    def handler(request):
        if request.url.path.endswith("/search"):
            queries.append(request.url.params["q"])
            if request.url.params["q"].startswith("isrc:USIB"):
                return search_body(full_track("Moon", "from-isrc", isrc="USIB00000001"))
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return anchored_album(album_item("Moon", "album-moon", duration_ms=182000))

    install_mock(monkeypatch, spotify, handler)
    await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert "isrc:USIB00000001" in queries
    assert {row[0]: row[1] for row in spotify_maps(db)}["b-moon"] == "from-isrc"


async def test_isrc_sibling_with_unknown_duration_uses_per_track_isrc(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {
                "canonical_id": "b-moon",
                "title": "Moon",
                "isrc": "USIB00000001",
                "duration_ms": None,
            },
        ],
    )
    queries = []

    def handler(request):
        if request.url.path.endswith("/search"):
            queries.append(request.url.params["q"])
            if request.url.params["q"].startswith("isrc:USIB"):
                return search_body(full_track("Moon", "from-isrc", isrc="USIB00000001"))
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        pytest.fail("No eligible album sibling, use per-track search")

    install_mock(monkeypatch, spotify, handler)
    await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert "isrc:USIB00000001" in queries
    assert {row[0]: row[1] for row in spotify_maps(db)}["b-moon"] == "from-isrc"


def test_isrc_album_duration_guard_bounds():
    sibling = {"isrc": "USIB00000001", "duration_ms": 180000}
    track = RemoteTrack(
        provider="spotify",
        catalog_id="moon",
        artist="Ada",
        title="Moon",
        album="Blue",
        duration_ms=181500,
    )
    assert lookup._isrc_album_duration_ok(sibling, track)
    assert not lookup._isrc_album_duration_ok(
        sibling, track.model_copy(update={"duration_ms": 181501})
    )
    assert not lookup._isrc_album_duration_ok({**sibling, "duration_ms": None}, track)
    unknown_duration = track.model_copy(update={"duration_ms": None})
    assert not lookup._isrc_album_duration_ok(sibling, unknown_duration)
    assert lookup._isrc_album_duration_ok({"isrc": None, "duration_ms": None}, track)


def test_remaster_year_must_match_for_album_reuse():
    old = "Blue (2009 Remastered)"
    assert lookup.editions_compatible(old, old)
    assert not lookup.editions_compatible(old, "Blue (2017 Remastered)")
    assert not lookup.editions_compatible(old, "Blue (Remastered)")


async def test_non_isrc_sibling_still_binds_from_strict_meta_anchor(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor"},
            {"canonical_id": "b-two", "title": "Two"},
        ],
    )
    queries = []

    def handler(request):
        if request.url.path.endswith("/search"):
            queries.append(request.url.params["q"])
            return search_body(full_track("Anchor", "anchor-search"))
        return anchored_album(album_item("Two", "album-two"), anchor_id="anchor-search")

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert queries == ["Ada Anchor"]
    assert result["resolved"] == 2 and result["unavailable"] == 0
    assert spotify_maps(db) == [
        ("a-anchor", "anchor-search", "strict_meta", "active"),
        ("b-two", "album-two", "strict_meta", "active"),
    ]


async def test_truncated_album_does_not_bind_hidden_duplicates(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-two", "title": "Two"},
        ],
    )
    pages = []
    queries = []

    def handler(request):
        if "/albums/" in request.url.path:
            offset = int(request.url.params.get("offset", "0"))
            pages.append(offset)
            if offset:
                return album_page(offset, 201)
            filler = [album_item("Interlude", f"extra{i}") for i in range(48)]
            return album_body(
                [album_item("Anchor", "anchor"), album_item("Two", "album-two"), *filler],
                total=201,
            )
        queries.append(request.url.params["q"])
        if request.url.params["q"].startswith("isrc:"):
            return search_body(
                full_track("Anchor", "anchor", isrc="USABC1234567", total_tracks=None)
            )
        return search_body(full_track("Two", "searched-two"))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert pages == [0, 50, 100, 150]
    assert "Ada Two" in queries
    assert result["resolved"] == 2
    assert {row[0]: row[1] for row in spotify_maps(db)}["b-two"] == "searched-two"


async def test_album_siblings_sharing_a_catalog_id_fall_back_to_search(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-twin", "title": "Twin"},
            {"canonical_id": "c-twin", "title": "Twin"},
        ],
    )
    searches = {"n": 0}

    def handler(request):
        if "/albums/" in request.url.path:
            return anchored_album(album_item("Twin", "shared-twin"))
        query = request.url.params["q"]
        if query.startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        searches["n"] += 1
        return search_body(full_track("Twin", f"twin-{searches['n']}"))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    # Both twins share one search term, so the second read is served from the search cache.
    assert searches["n"] == 1
    assert result["resolved"] == 2 and result["unavailable"] == 1
    maps = {row[0]: row for row in spotify_maps(db)}
    assert maps["a-anchor"] == ("a-anchor", "anchor", "isrc", "active")
    assert maps["b-twin"] == ("b-twin", "twin-1", "strict_meta", "active")
    assert maps["c-twin"] == ("c-twin", None, "unmatched", "unavailable")
    assert all(row[1] != "shared-twin" for row in maps.values())


async def test_owned_album_sibling_is_not_negative_cached(settings, monkeypatch):
    db, store = setup_catalog(settings, "spotify")
    seed(
        db,
        [
            {"canonical_id": "a-anchor", "title": "Anchor", "isrc": "USABC1234567"},
            {"canonical_id": "b-moon", "title": "Moon"},
        ],
    )
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                canonical_id, display_title, display_artist, display_album, duration_ms
            ) VALUES ('other', 'Moon', 'Ada', 'Blue', 180000)
            """
        )
        conn.execute(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id, status)
            VALUES ('other', 'spotify', 'shared-moon', 'active')
            """
        )
    queries = []

    def handler(request):
        if "/albums/" in request.url.path:
            return anchored_album(album_item("Moon", "shared-moon"))
        queries.append(request.url.params["q"])
        if request.url.params["q"].startswith("isrc:"):
            return search_body(full_track("Anchor", "anchor", isrc="USABC1234567"))
        return search_body(full_track("Moon", "searched-moon"))

    install_mock(monkeypatch, spotify, handler)
    result = await lookup.resolve_missing_catalog_mappings(settings, db, store)
    assert "Ada Moon" in queries
    assert result["unavailable"] == 0 and result["resolved"] == 2
    maps = {row[0]: row for row in spotify_maps(db)}
    assert maps["b-moon"] == ("b-moon", "searched-moon", "strict_meta", "active")
    assert maps["other"] == ("other", "shared-moon", "unmatched", "active")


async def test_itunes_client_does_not_follow_redirects():
    async with lookup._itunes_client() as client:
        assert client.follow_redirects is False
