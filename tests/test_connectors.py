"""Unavailable services must never supply an empty list or a write receipt."""

import time
from contextlib import AsyncExitStack

import httpx
import pytest

from music_brain.auth import apple, spotify, ytm
from music_brain.config import ReadOnlyModeError
from music_brain.ingest import fetch_apple_dump, fetch_spotify_dump, fetch_ytm_dump
from music_brain.ingest.http import ConnectorNotIncluded, ProviderIngestionError
from music_brain.playlist_sync import engine, likes, reads, vibes
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import LIKES, CopyState, Want
from music_brain.routine.fetch import list_libraries
from music_brain.sync.catalog_lookup import CatalogQueries
from music_brain.sync.writers import WRITERS
from tests.http_mock import install_mock


@pytest.mark.parametrize("provider", ["apple", "ytm"])
async def test_unavailable(client, provider):
    state = client.app.state
    settings, db, store = state.settings, state.db, state.secrets
    writer = WRITERS[provider](settings, db, store)
    auth, fetch = (apple, fetch_apple_dump) if provider == "apple" else (ytm, fetch_ytm_dump)
    with pytest.raises(ConnectorNotIncluded, match="This connector is not included"):
        await auth.test_connection(store, db)
    with pytest.raises(ConnectorNotIncluded):
        await fetch(store, db)
    with pytest.raises(ConnectorNotIncluded):
        await likes.read(provider, writer, settings.data_dir, [], [])
    with pytest.raises(ConnectorNotIncluded):
        if provider == "apple":
            await reads.AppleReader(writer, settings.data_dir).read("list")
        else:
            await reads.read_ytm(writer, "list")
    async with AsyncExitStack() as stack:
        with pytest.raises(ConnectorNotIncluded):
            await CatalogQueries.open(provider, stack, db, store, 0)
    for method, args in (
        (writer.add_like, (["song"],)),
        (writer.remove_like, (["song"],)),
        (writer.create_playlist, ("list", "")),
        (writer.add_playlist_items, ("list", ["song"])),
        (writer.remove_playlist_items, ("list", [{"catalog_id": "song"}])),
    ):
        with pytest.raises(ConnectorNotIncluded):
            await method(*args)
    libraries, errors = await list_libraries(settings, db, store, skip={"spotify": "skip"})
    assert provider not in libraries
    assert errors[provider]["error"] == "ConnectorNotIncluded"


async def test_spotify_writes_require_opt_in_and_confirm_snapshot(client, monkeypatch):
    state = client.app.state
    state.secrets.write("spotify", {
        "generation": "sample", "scope": " ".join(spotify.SPOTIFY_WRITE_SCOPES),
        "client_id": "fixture", "client_secret": "stub",
        "access_token": "stub", "expires_at": 4102444800,
    })
    writer = WRITERS["spotify"](state.settings, state.db, state.secrets)
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"snapshot_id": "next"})

    install_mock(monkeypatch, spotify, respond)
    with pytest.raises(ReadOnlyModeError):
        await writer.add_like(["sample"])
    assert not calls
    writer.settings = writer.settings.model_copy(
        update={"read_only": False, "catalog_search_delay_seconds": 0}
    )
    await writer.add_like(["sample"])
    await writer.remove_like(["sample"])
    await writer.add_playlist_items("list", ["sample"])
    assert writer.snapshot_id == "next"
    assert calls == [
        ("PUT", "/v1/me/library"), ("DELETE", "/v1/me/library"),
        ("POST", "/v1/playlists/list/items"),
    ]


def test_swipe_unlike_can_be_undone_before_sync(client):
    with client.app.state.db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES ('song')")
        ident = Identity(conn)
        vibes._save(conn, "song", "2000-01-01")
        target = engine.Target(LIKES, "Likes", False, {"song": Want(1, "spotify", "id")}, {},
                               {"spotify": CopyState(LIKES, [])})
        assert vibes.answer(conn, "song", [], unlike=True)
        assert engine._swipe_unlikes(conn, ident, [target])[1] == []
        assert vibes.answer(conn, "song", None)
        assert not conn.execute("SELECT 1 FROM swipe_unlikes").fetchall()
        assert vibes.answer(conn, "song", [], unlike=True)
        conn.execute("UPDATE swipe_unlikes SET requested_at='2000-01-01'")
        engine._swipe_unlikes(conn, ident, [target])
        assert not target.desired
        assert target.states["spotify"].owed == {"song": 0}
        assert not vibes.answer(conn, "song", None)


@pytest.mark.parametrize("first,last,complete", [(2, 2, True), (3, 3, False), (3, 2, False)])
async def test_spotify_scan_stops_when_a_list_is_not_complete(
    client, monkeypatch, first, last, complete
):
    def handler(request):
        path = request.url.path
        if path == "/v1/me":
            return httpx.Response(200, json={"id": "user"})
        if path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [], "total": 0, "next": None})
        if "offset" in request.url.params:
            return httpx.Response(200, json={"items": [None], "total": last, "next": None})
        nxt = f"https://api.spotify.com{path}?offset=1"
        return httpx.Response(200, json={"items": [None], "total": first, "next": nxt})

    install_mock(monkeypatch, spotify, handler)
    state = client.app.state
    state.secrets.write("spotify", {
        "client_id": "client", "client_secret": "secret", "access_token": "token",
        "refresh_token": "refresh", "expires_at": time.time() + 3600, "generation": "one",
    })
    if complete:
        assert await fetch_spotify_dump(state.secrets, state.db)
        return
    with pytest.raises(ProviderIngestionError):
        await fetch_spotify_dump(state.secrets, state.db)
