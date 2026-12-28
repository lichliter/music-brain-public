"""Offline Spotify request attribution, including nested and concurrent runs."""

import asyncio

import httpx
import pytest

from music_brain.app import create_app
from music_brain.auth import spotify
from music_brain.spotify_jobs import JOBS, current_job, spotify_job


async def test_only_fixed_plain_string_labels():
    assert current_job() == "other"
    assert set(JOBS) == {"routine", "live", "audit", "backfill", "album", "review", "auth", "other"}
    for name in JOBS:
        async with spotify_job(name):
            assert current_job() == name
        assert current_job() == "other"

    class Derived(str):
        pass

    async with spotify_job("routine"):
        for invalid in ("", "LIVE", "live ", "arbitrary-id", Derived("live"), [], None):
            with pytest.raises(ValueError, match="^Unknown Spotify job$"):
                async with spotify_job(invalid):
                    pytest.fail("invalid nested job accepted")
            assert current_job() == "routine"


async def test_concurrent_jobs_inherit_into_child_tasks_and_threads():
    barrier = asyncio.Barrier(3)

    @spotify_job("auth")
    async def refresh():
        await barrier.wait()
        return current_job(), await asyncio.to_thread(current_job)

    async def run(name):
        async with spotify_job(name):
            result = await asyncio.create_task(refresh())
            assert current_job() == name
        assert current_job() == "other"
        return result

    assert await asyncio.gather(run("audit"), run("album"), refresh()) == [
        ("audit", "audit"),
        ("album", "album"),
        ("auth", "auth"),
    ]
    assert current_job() == "other"


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_job_reset_on_failure_or_cancellation(error):
    @spotify_job("backfill")
    async def fail():
        assert current_job() == "backfill"
        raise error

    with pytest.raises(error):
        await fail()
    assert current_job() == "other"


async def test_direct_spotify_setup_routes(settings, monkeypatch):
    app = create_app(settings)
    app.state.db = app.state.secrets = None
    seen = []

    async def callback(**kwargs):
        seen.append(current_job())
        return "/"

    async def connection(store, db):
        seen.append(current_job())
        return {"ok": True, "auth_status": "connected"}

    monkeypatch.setattr(spotify, "finish_callback", callback)
    monkeypatch.setattr(spotify, "test_connection", connection)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=settings.public_url
    ) as client:
        assert (await client.get("/auth/spotify/callback")).status_code == 302
        assert (await client.post("/api/setup/spotify/test")).status_code == 200
    assert seen == ["auth", "auth"]
    assert current_job() == "other"
