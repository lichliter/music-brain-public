"""Attribute Spotify requests to the job that initiated them."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

JOBS = ("routine", "live", "audit", "backfill", "album", "review", "auth", "other")
_job = ContextVar("spotify_job", default="other")


def current_job() -> str:
    return _job.get()


@asynccontextmanager
async def spotify_job(name: str) -> AsyncIterator[None]:
    """Keep the outer job when a routine invokes live sync or refreshes auth."""
    if type(name) is not str or name not in JOBS:
        raise ValueError("Unknown Spotify job")
    if current_job() != "other":
        yield
        return
    token = _job.set(name)
    try:
        yield
    finally:
        _job.reset(token)
