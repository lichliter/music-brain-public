"""Live provider I/O. One mutation call acknowledges one checkpointable batch."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from music_brain.auth import spotify
from music_brain.auth.guard import CredentialsChanged
from music_brain.config import Settings, require_writes_enabled
from music_brain.db import Database
from music_brain.ingest.http import (
    MAX_PAGES,
    MAX_RETRIES,
    MAX_RETRY_WAIT_BUDGET,
    ConnectorNotIncluded,
    ProviderAuthExpired,
    ProviderIngestionError,
    ProviderRequestError,
    UnsafeUrlError,
    bounded_sleep,
    json_object,
    quota_exceeded,
    rate_limited,
    require_origin,
    resolve_next,
)
from music_brain.ingest.models import RemoteTrack
from music_brain.locks import provider_lock
from music_brain.secrets_store import SecretsStore, generation_of
from music_brain.spotify_telemetry import TrackedClient
from music_brain.sync.catalog_lookup import _parse_cooldown_until


class WriteSkipped(Exception):
    """A known unsupported mutation. Messages must be fixed public text."""


class PlaylistObservationInvalid(WriteSkipped):
    """Membership is unknown or changed. The remaining playlist plan is stale."""



class SpotifyScopeError(Exception):
    """The stored grant must be renewed with the required scopes."""


class SpotifyInventoryError(ProviderIngestionError):
    """Only closed labels and bounded counts can leave the inventory reader."""

    _reasons = frozenset(
        {
            "repeated_page",
            "page_limit",
            "malformed_body",
            "empty_page",
            "invalid_items",
            "invalid_total",
            "total_changed",
            "invalid_offset",
            "offset_mismatch",
            "missing_next",
            "invalid_next",
            "next_collection",
            "empty_continuation",
            "next_past_total",
            "next_offset",
            "terminal_count_mismatch",
            "invalid_playlist",
        }
    )

    def __init__(
        self, reason: str, page: int, received: int, declared: object, offset: object
    ) -> None:
        super().__init__("Incomplete Spotify playlist inventory.")
        self.reason = reason if reason in self._reasons else "invalid_page"
        self.counts = {
            key: value
            for key, value in (
                ("page", page),
                ("received", received),
                ("declared", declared),
                ("offset", offset),
            )
            if type(value) is int and 0 <= value <= 2**31 - 1
        }


def segment(value: str) -> str:
    if not value or value in {".", ".."}:
        raise ValueError("Invalid provider identifier.")
    return quote(value, safe="")


@dataclass
class _Transport:
    generation: str | None = field(repr=False)
    client: Any = field(default=None, repr=False)
    last_request: float = 0.0


@dataclass
class _Clients:
    stack: AsyncExitStack
    transports: dict[tuple[SecretsStore, str], _Transport] = field(default_factory=dict)

    def transport(self, writer: "Writer") -> _Transport:
        key = (writer.store, writer.provider)
        if key not in self.transports:
            self.transports[key] = _Transport(writer.generation)
        transport = self.transports[key]
        if transport.generation != writer.generation:
            raise CredentialsChanged()
        return transport


_clients: ContextVar[_Clients | None] = ContextVar("provider_clients", default=None)


@asynccontextmanager
async def provider_clients() -> AsyncIterator[_Clients]:
    """Share only transports and pacing across a run's clone and live database handles."""
    current = _clients.get()
    if current is not None:
        yield current
        return
    async with AsyncExitStack() as stack:
        clients = _Clients(stack)
        token = _clients.set(clients)
        try:
            yield clients
        finally:
            _clients.reset(token)


class Writer:
    provider: str
    host: str

    def __init__(self, settings: Settings, db: Database, store: SecretsStore):
        self.settings = settings
        self.db = db
        self.store = store
        self.generation = generation_of(store.read(self.provider))
        self.last_request = 0.0
        self.snapshot_id: str | None = None
        self.observed_likes: dict[str, list[RemoteTrack]] = {}
        self.membership_pages: list | None = None

    def guard(self) -> None:
        if not self.generation or generation_of(self.store.read(self.provider)) != self.generation:
            raise CredentialsChanged()
        if clients := _clients.get():
            clients.transport(self)

    async def pace(self) -> None:
        clients = _clients.get()
        transport = clients.transport(self) if clients else None
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT catalog_cooldown_until FROM provider_accounts WHERE provider=?",
                (self.provider,),
            ).fetchone()
        until = _parse_cooldown_until(row[0]) if row and row[0] else None
        if until and until > (now := datetime.now(UTC)):
            raise ProviderRequestError(
                "Provider is on cooldown.", status=429, retry_after=(until - now).total_seconds()
            )
        delay = self.settings.catalog_search_delay_seconds
        if delay:
            delay = max(delay, {"spotify": 1.5, "apple": 1.0, "ytm": 0.3}[self.provider])
            last = max(self.last_request, transport.last_request if transport else 0)
            await asyncio.sleep(max(0, last + delay - time.monotonic()))
        self.guard()
        self.last_request = time.monotonic()
        if transport:
            transport.last_request = self.last_request

    async def retry(self, attempt_request: Callable) -> Any:
        budget = MAX_RETRY_WAIT_BUDGET
        for attempt in range(MAX_RETRIES + 1):
            await self.pace()
            try:
                return await attempt_request()
            except ProviderRequestError as exc:
                if exc.status != 429 or exc.quota_exceeded:
                    raise
                delay = 1 if exc.retry_after is None else exc.retry_after
                if attempt == MAX_RETRIES or delay > budget:
                    raise
                budget -= delay
                await bounded_sleep(delay)

    def check_scopes(self, *required: str) -> None:
        if self.provider == "spotify" and not set(required) <= spotify.granted_scopes(self.store):
            raise SpotifyScopeError("Re-authorize Spotify in Setup with write scopes.")

    async def http(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        required: tuple[str, ...] = (),
        expected_status: int | None = None,
        retry_rate_limit: bool = True,
    ) -> dict:
        if self.provider != "spotify":
            raise ConnectorNotIncluded()  # This sends the Spotify token.
        self.check_scopes(*required)
        url = require_origin(f"https://{self.host}{path}", self.host)
        factory = spotify.client_factory
        refreshed = False
        force_refresh = False
        async with provider_clients() as clients:
            transport = clients.transport(self)
            if transport.client is None:
                transport.client = await clients.stack.enter_async_context(factory())
            client = TrackedClient(transport.client, self.store)

            async def send() -> dict:
                nonlocal refreshed, force_refresh
                while True:
                    self.guard()
                    self.check_scopes(*required)
                    try:
                        token = await spotify.ensure_access_token(
                            self.store, self.db, force=force_refresh
                        )
                        force_refresh = False
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/json",
                        }
                    except spotify.SpotifyAuthRateLimited as exc:
                        raise rate_limited(exc.retry_after) from exc
                    except spotify.SpotifyAuthExpired as exc:
                        raise ProviderAuthExpired(generation=self.generation) from exc
                    async with provider_lock(self.provider):
                        self.guard()
                        if method != "GET":
                            require_writes_enabled(self.settings)
                            self.check_scopes(*required)
                        response = await client.request(
                            method, url, headers=headers, json=body, follow_redirects=False
                        )
                    status = response.status_code
                    if status == 401 and self.provider == "spotify" and not refreshed:
                        refreshed = True
                        force_refresh = True
                        continue
                    if status in (401, 403):
                        raise ProviderAuthExpired(generation=self.generation, status=status)
                    if status == 429:
                        raise rate_limited(
                            response.headers.get("retry-after"),
                            exhausted=self.provider == "spotify" and quota_exceeded(response),
                        )
                    if not 200 <= status < 300:
                        raise ProviderRequestError("Provider request failed.", status=status)
                    if expected_status is not None and (
                        status != expected_status or (status == 204 and response.content)
                    ):
                        raise ProviderRequestError("Unexpected provider response.", status=status)
                    return json_object(response) if response.content.strip() else {}

            try:
                if retry_rate_limit:
                    return await self.retry(send)
                await self.pace()
                return await send()
            except (ProviderAuthExpired, CredentialsChanged):
                raise
            except Exception as exc:
                if refreshed:
                    self.guard()
                    raise ProviderAuthExpired.after_401(self.generation, exc) from exc
                raise

    @provider_clients()
    async def pages(
        self,
        path: str,
        field: str,
        *,
        retry_rate_limit: bool = True,
    ) -> list:
        rows = self.membership_pages if self.membership_pages is not None else []
        seen = set()
        origin = f"https://{self.host}"
        collection = path
        inventory = (
            self.provider == "spotify" and collection.partition("?")[0] == "/v1/me/playlists"
        )
        total = None

        def invalid(
            reason: str, message: str = "Spotify returned inconsistent page metadata."
        ) -> ProviderIngestionError:
            if inventory:
                return SpotifyInventoryError(reason, page, received, count, offset)
            return ProviderIngestionError(message)

        while path:
            page, received = len(seen) + 1, len(rows)
            count, offset = total, None
            if path in seen or len(seen) >= MAX_PAGES:
                raise invalid(
                    "repeated_page" if path in seen else "page_limit",
                    "Incomplete provider pagination.",
                )
            seen.add(path)
            try:
                body = await self.http(
                    "GET",
                    path,
                    expected_status=200,
                    retry_rate_limit=retry_rate_limit,
                )
            except ProviderRequestError as exc:
                if inventory and exc.status == 200:
                    raise invalid("malformed_body") from None
                raise
            if inventory and not body:
                raise invalid("empty_page")
            if self.provider == "spotify":
                count, offset = body.get("total"), body.get("offset")
            items = body.get(field)
            if not isinstance(items, list):
                raise invalid("invalid_items", "Provider returned an incomplete collection.")
            received += len(items)
            if self.provider == "spotify":
                if type(count) is not int or count < 0:
                    raise invalid("invalid_total")
                if total not in (None, count):
                    raise invalid("total_changed")
                if type(offset) is not int or offset < 0:
                    raise invalid("invalid_offset")
                if offset != len(rows):
                    raise invalid("offset_mismatch")
                if "next" not in body:
                    raise invalid("missing_next")
                if body["next"] == "":
                    raise invalid("invalid_next")
                total = count
            rows.extend(items)
            try:
                nxt = resolve_next(origin + path, body.get("next"), self.host)
            except (UnsafeUrlError, httpx.InvalidURL, ValueError):
                if inventory:
                    raise invalid("invalid_next") from None
                raise
            if self.provider == "spotify":
                if nxt:
                    link = urlsplit(nxt)
                    discontinuous = "Spotify returned a discontinuous page."
                    if link.path != urlsplit(collection).path:
                        raise invalid("next_collection", discontinuous)
                    if not items:
                        raise invalid("empty_continuation", discontinuous)
                    if received >= total:
                        raise invalid("next_past_total", discontinuous)
                    offsets = parse_qs(link.query, keep_blank_values=True).get("offset")
                    if offsets != [str(received)]:
                        raise invalid("next_offset", discontinuous)
                elif len(rows) != total:
                    raise invalid(
                        "terminal_count_mismatch",
                        "Spotify collection differs from its declared total.",
                    )
                if inventory and any(
                    not isinstance(row, dict) or not isinstance(row.get("owner") or {}, dict)
                    for row in items
                ):
                    raise invalid("invalid_playlist")
            path = nxt.removeprefix(origin) if nxt else ""
        return rows


class SpotifyWriter(Writer):
    provider = "spotify"
    host = "api.spotify.com"
    playlist_scopes = ("playlist-modify-private", "playlist-modify-public")

    use_legacy_tracks_endpoint = False

    async def _likes(self, method: str, ids: list[str]) -> None:
        required = ("user-library-modify",)
        if not self.use_legacy_tracks_endpoint:
            query = urlencode({"uris": ",".join(f"spotify:track:{i}" for i in ids)})
            try:
                await self.http(method, "/v1/me/library?" + query, required=required)
                return
            except ProviderRequestError as exc:
                if exc.status not in (404, 405):
                    raise
                self.use_legacy_tracks_endpoint = True
        await self.http(method, "/v1/me/tracks", body={"ids": ids}, required=required)

    async def add_like(self, ids: list[str], scope: str = "likes") -> None:
        require_writes_enabled(self.settings)
        await self._likes("PUT", ids)

    async def remove_like(self, ids: list[str], scope: str = "likes", **_: Any) -> None:
        require_writes_enabled(self.settings)
        await self._likes("DELETE", ids)

    async def create_playlist(self, name: str, description: str) -> str:
        require_writes_enabled(self.settings)
        result = await self.http(
            "POST",
            "/v1/me/playlists",
            body={"name": name, "description": description, "public": False},
            required=("playlist-modify-private",),
        )
        return playlist_id(result)

    async def add_playlist_items(self, pid: str, ids: list[str]) -> list[str | None]:
        require_writes_enabled(self.settings)
        result = await self.http(
            "POST",
            f"/v1/playlists/{segment(pid)}/items",
            body={"uris": [f"spotify:track:{i}" for i in ids]},
            required=self.playlist_scopes,
        )
        self.snapshot_id = result.get("snapshot_id")
        return [None] * len(ids)

    async def remove_playlist_items(self, pid: str, rows: list[dict]) -> None:
        require_writes_enabled(self.settings)
        body = {"items": [{"uri": f"spotify:track:{r['catalog_id']}"} for r in rows]}
        if self.snapshot_id:
            body["snapshot_id"] = self.snapshot_id
        result = await self.http(
            "DELETE",
            f"/v1/playlists/{segment(pid)}/items",
            body=body,
            required=self.playlist_scopes,
        )
        self.snapshot_id = result.get("snapshot_id")


def playlist_id(result: dict) -> str:
    pid = result.get("id")
    if not isinstance(pid, str) or not pid.strip():
        raise ProviderRequestError("Playlist creation did not return an identifier.")
    return pid


class MissingWriter(Writer):
    """Implement each operation in a service subclass. See SpotifyWriter."""

    async def http(self, method, path, **kwargs):
        raise ConnectorNotIncluded()

    async def pages(self, path, field, **kwargs):
        raise ConnectorNotIncluded()

    async def add_like(self, ids, scope="likes"):
        raise ConnectorNotIncluded()

    async def remove_like(self, ids, scope="likes", **kwargs):
        raise ConnectorNotIncluded()

    async def create_playlist(self, name, description):
        raise ConnectorNotIncluded()

    async def add_playlist_items(self, pid, ids):
        raise ConnectorNotIncluded()

    async def remove_playlist_items(self, pid, rows, **kwargs):
        raise ConnectorNotIncluded()


class AppleWriter(MissingWriter):
    provider = "apple"


class YtmWriter(MissingWriter):
    provider = "ytm"


WRITERS = {"spotify": SpotifyWriter, "apple": AppleWriter, "ytm": YtmWriter}
