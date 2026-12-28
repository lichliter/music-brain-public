"""Best-effort per-attempt Spotify telemetry, independent of the optional budget."""

import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx

from music_brain.secrets_store import SecretsStore
from music_brain.spotify_jobs import JOBS, current_job

_log = logging.getLogger(__name__)
_BUSY_TIMEOUT = 0.05  # Allow short concurrent commits, never wait for a prolonged lock.
_RETENTION = 60 * 86400
_BATCHES = frozenset(
    {
        "/v1/tracks",
        "/v1/albums",
        "/v1/artists",
        "/v1/episodes",
        "/v1/shows",
        "/v1/audiobooks",
        "/v1/chapters",
        "/v1/audio-features",
    }
)
_ROUTES = _BATCHES | {
    "/v1/me",
    "/v1/me/tracks",
    "/v1/me/playlists",
    "/v1/me/library",
    "/v1/search",
}
_TEMPLATES = (
    "/v1/playlists/{id}/items",
    "/v1/playlists/{id}/tracks",
    "/v1/playlists/{id}",
    "/v1/albums/{id}/tracks",
    "/v1/albums/{id}",
    "/v1/tracks/{id}",
    "/v1/artists/{id}",
)


def _route(path: str) -> str:
    if path in _ROUTES:
        return path
    for template in _TEMPLATES:
        if re.fullmatch(template.replace("{id}", "[^/]+"), path):
            return template
    return "/v1/other"


def _prepare(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            raise ValueError("Invalid telemetry file") from None
        if path.stat().st_mode & 0o077:
            path.chmod(0o600)
    return sqlite3.connect(path, timeout=_BUSY_TIMEOUT)


def _schema(conn: sqlite3.Connection, now: float) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS spotify_requests(
            id INTEGER PRIMARY KEY, started_at REAL NOT NULL, job TEXT NOT NULL,
            method TEXT NOT NULL, endpoint TEXT NOT NULL, units INTEGER NOT NULL,
            status INTEGER, reason TEXT, retry_after REAL, reset_at REAL,
            outcome TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS spotify_requests_started ON spotify_requests(started_at)"
    )
    conn.execute("DELETE FROM spotify_requests WHERE started_at < ?", (now - _RETENTION,))


def init(path: Path) -> None:
    """Create or prune the private request database at the supplied file path."""
    with closing(_prepare(path)) as conn, conn:
        _schema(conn, time.time())


def _start(store: SecretsStore, method: str, url: str) -> tuple[Path, int, float] | None:
    target = httpx.URL(url)
    method = method.upper()
    if method not in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}:
        method = "OTHER"
    if target.host == "accounts.spotify.com" and target.path == "/api/token":
        endpoint, units = "/api/token", 0
    elif target.host == "api.spotify.com" and target.path.startswith("/v1/"):
        endpoint, units = _route(target.path), 1
        if method == "GET" and endpoint in _BATCHES:
            units = max(
                1,
                sum(bool(item) for ids in target.params.get_list("ids") for item in ids.split(",")),
            )
    else:
        return None

    # Rehearsal clones use the same credentials and must share the real request history.
    path = store.secrets_dir.parent / "spotify-requests.db"
    job = current_job()
    if type(job) is not str or job not in JOBS:
        job = "other"
    started = time.time()
    with closing(_prepare(path)) as conn, conn:
        _schema(conn, started)
        cursor = conn.execute(
            """INSERT INTO spotify_requests(started_at, job, method, endpoint, units, outcome)
               VALUES (?, ?, ?, ?, ?, 'pending')""",
            (started, job, method, endpoint, units),
        )
        return path, cursor.lastrowid, started


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except Exception:
        return "RATE_LIMIT"  # Ordinary Spotify 429s also arrive as plain text.
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or "reason" not in error:
        return "RATE_LIMIT"
    raw = error["reason"]
    if raw == "QUOTA_EXCEEDED":
        return "QUOTA_EXCEEDED"
    if raw in ("RATE_LIMIT", "RATE_LIMITED"):
        return "RATE_LIMIT"
    return "UNKNOWN"


def _finish(attempt: tuple[Path, int, float], response: httpx.Response | None) -> None:
    path, row_id, started = attempt
    status = reason = delay = reset = None
    outcome = "transport_error"
    if response is not None:
        outcome = "response"
        if type(response.status_code) is int and 100 <= response.status_code <= 599:
            status = response.status_code
        if status == 429:
            # Import lazily because ingest imports the Spotify auth module.
            from music_brain.ingest.http import optional_retry_after

            reason = _reason(response)
            headers = response.headers
            delay = optional_retry_after(headers.get("retry-after", headers.get("Retry-After")))
            if delay is not None:
                # A finite delay can still exceed the range of a calendar timestamp.
                proposed = time.time() + delay
                if proposed < 253402300800:  # year 10000
                    reset = proposed

    with closing(sqlite3.connect(path, timeout=_BUSY_TIMEOUT)) as conn, conn:
        result = conn.execute(
            """UPDATE spotify_requests SET status=?, reason=?, retry_after=?, reset_at=?,
               outcome=? WHERE id=? AND started_at=?""",
            (status, reason, delay, reset, outcome, row_id, started),
        )
        if result.rowcount != 1:
            raise ValueError("Missing pending Spotify request")


async def _record(
    store: SecretsStore, method: str, url: str, send: Callable[[], Awaitable[httpx.Response]]
) -> httpx.Response:
    # Keep the credential, quota and write checks immediately adjacent to dispatch.
    # There is no await between the caller's checks and the underlying HTTP call.
    try:
        attempt = _start(store, method, url)
    except Exception:
        _log.warning("Spotify request telemetry could not record an attempt.")
        attempt = None
    response = None
    try:
        response = await send()
        return response
    finally:
        if attempt is not None:
            try:
                _finish(attempt, response)
            except Exception:
                _log.warning("Spotify request telemetry could not record a result.")


class TrackedClient:
    """Observe one actual client call at a time, inside retries and after guards."""

    def __init__(self, client: httpx.AsyncClient, store: SecretsStore):
        self.client = client
        self.store = store

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await _record(self.store, "GET", url, lambda: self.client.get(url, **kwargs))

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await _record(self.store, "POST", url, lambda: self.client.post(url, **kwargs))

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return await _record(
            self.store, method, url, lambda: self.client.request(method, url, **kwargs)
        )
