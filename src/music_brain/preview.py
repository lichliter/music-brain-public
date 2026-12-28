"""On-demand Apple audio previews from the public, unauthenticated iTunes lookup and search."""

import asyncio
import json
import re
from collections import OrderedDict
from time import monotonic
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx

from music_brain.db import Database
from music_brain.ingest.artwork import apple_storefront, valid_apple_id
from music_brain.matching.normalize import (
    artist_relation,
    extract_version_tags,
    normalize_text,
    split_credits,
    title_aliases,
    versions_compatible,
    versions_differ,
)
from music_brain.models import ApplePreviewOut


class Song(NamedTuple):
    title: str
    artist: str
    album: str


def same(a: Song, b: Song) -> bool:
    """Whether two services can mean the same song: its name, its artist and its version."""
    if not set(normalize_text(a.title).split()) & set(normalize_text(b.title).split()):
        return False
    (title_a, artists_a), (title_b, artists_b) = (split_credits(s.artist, s.title) for s in (a, b))
    names_a, names_b = (
        title_aliases(extract_version_tags(title, "")[0] or title) for title in (title_a, title_b)
    )
    if not names_a & names_b or not artists_a.listed or not artists_b.listed:
        return False
    if not artists_a.listed[0] & artists_b.listed[0] and (
        artist_relation(artists_a, artists_b) not in ("exact", "spelling", "subset")
    ):
        return False
    if versions_differ(a.title, a.album, b.title, b.album):
        return False
    return not (a.album and b.album) or versions_compatible(
        extract_version_tags(a.title, a.album)[1], extract_version_tags(b.title, b.album)[1]
    )



_AUDIO_AUTHORITY = re.compile(
    r"(?:(?:audio[0-9]*-ssl|aod-ssl|mvod)\.itunes\.apple\.com|is[1-5]-ssl\.mzstatic\.com)(?::443)?",
    re.IGNORECASE | re.ASCII,
)
_CACHE_SIZE = 512
_AVAILABLE_TTL = 30 * 60
_UNAVAILABLE_TTL = 120
_ERROR_TTL = 30
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_URL_LENGTH = 2048
_LOOKUP_TIMEOUT = 10.0
_MAX_CONCURRENT_LOOKUPS = 4
_MAX_PENDING_LOOKUPS = 32
_SAME_LENGTH_MS = 3000


class Named(NamedTuple):
    """A song without a number in Apple's store, such as an upload."""

    title: str
    artist: str
    album: str
    duration_ms: int | None


type PreviewKey = tuple[str, str | Named]


def client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False)


def read_storefront(db: Database) -> str:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT storefront FROM provider_accounts WHERE provider = 'apple'"
        ).fetchone()
    return apple_storefront(row["storefront"] if row else None)


def _safe_audio_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_URL_LENGTH:
        return None
    if re.search(r"[\x00-\x20\x7f\\]", value):
        return None
    try:
        value.encode("utf-8", "strict")
        url = urlsplit(value)
    except (UnicodeEncodeError, ValueError):
        return None
    # Match the entire authority, excluding userinfo and any nonstandard port.
    if url.scheme != "https" or not _AUDIO_AUTHORITY.fullmatch(url.netloc):
        return None
    if not url.path.strip("/"):
        return None
    return value


def _is_song(item: object, wanted: str | Named) -> bool:
    if not isinstance(item, dict):
        return False
    if isinstance(wanted, str):
        return str(item.get("trackId")) == wanted
    labels = [item.get(key) for key in ("trackName", "artistName", "collectionName")]
    length = item.get("trackTimeMillis")
    return (
        all(isinstance(label, str) for label in labels)
        and valid_apple_id(str(item.get("trackId")))
        and isinstance(length, int) and wanted.duration_ms is not None
        and abs(length - wanted.duration_ms) <= _SAME_LENGTH_MS
        and same(Song(*wanted[:3]), Song(*labels))
    )


async def _lookup(storefront: str, wanted: str | Named) -> tuple[ApplePreviewOut, int]:
    if isinstance(wanted, str):
        catalog_id, path, asked = wanted, "lookup", {"id": wanted}
    else:
        catalog_id, path = "", "search"
        asked = {
            "term": f"{wanted.artist} {wanted.title}", "media": "music", "entity": "song",
            "limit": "25",
        }

    def unavailable(reason: str, ttl: int = _ERROR_TTL) -> tuple[ApplePreviewOut, int]:
        return ApplePreviewOut(catalog_id=catalog_id, available=False, reason=reason), ttl

    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT), client_factory() as client:
            async with client.stream(
                "GET",
                f"https://itunes.apple.com/{path}",
                params={**asked, "country": storefront},
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status_code == 429:
                    return unavailable("Apple preview service is temporarily rate-limited.")
                response.raise_for_status()
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if encoding not in ("", "identity"):
                    return unavailable("Apple preview service is temporarily unavailable.")
                declared = response.headers.get("content-length")
                if declared is not None:
                    try:
                        if int(declared) > _MAX_RESPONSE_BYTES:
                            return unavailable("Apple preview service is temporarily unavailable.")
                    except ValueError:
                        pass
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    body.extend(chunk)
                    if len(body) > _MAX_RESPONSE_BYTES:
                        return unavailable("Apple preview service is temporarily unavailable.")
        data = json.loads(body.decode("utf-8"))
    except (httpx.HTTPError, ValueError, UnicodeDecodeError, RecursionError, TimeoutError):
        return unavailable("Apple preview service is temporarily unavailable.")

    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return unavailable("Apple preview service is temporarily unavailable.")
    for item in results:
        if not _is_song(item, wanted):
            continue
        url = _safe_audio_url(item.get("previewUrl"))
        if url:
            preview = ApplePreviewOut(
                catalog_id=str(item["trackId"]), available=True, preview_url=url
            )
            return preview, _AVAILABLE_TTL
    return unavailable("No 30s preview available for this track.", _UNAVAILABLE_TTL)


class ApplePreviews:
    """One cache per app. A cancelled request must not cancel another listener's lookup."""

    def __init__(self) -> None:
        self._cache: OrderedDict[PreviewKey, tuple[float, ApplePreviewOut]] = OrderedDict()
        self._pending: dict[PreviewKey, asyncio.Task[ApplePreviewOut]] = {}
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENT_LOOKUPS)

    async def get(self, db: Database, wanted: str | Named) -> ApplePreviewOut:
        """The sample of a store number, or of the song that Apple's search has by this name."""
        catalog_id = wanted if isinstance(wanted, str) else ""
        storefront = await asyncio.to_thread(read_storefront, db)
        key = (storefront, wanted)
        cached = self._cache.get(key)
        if cached and cached[0] > monotonic():
            self._cache.move_to_end(key)
            return cached[1]

        if key not in self._pending:
            if len(self._pending) >= _MAX_PENDING_LOOKUPS:
                return ApplePreviewOut(
                    catalog_id=catalog_id,
                    available=False,
                    reason="Apple preview service is temporarily unavailable.",
                )
            self._pending[key] = asyncio.create_task(self._fetch(key))
        return await asyncio.shield(self._pending[key])

    async def _fetch(self, key: PreviewKey) -> ApplePreviewOut:
        try:
            try:
                async with asyncio.timeout(_LOOKUP_TIMEOUT):
                    async with self._semaphore:
                        preview, ttl = await _lookup(*key)
            except TimeoutError:
                return ApplePreviewOut(
                    catalog_id=key[1] if isinstance(key[1], str) else "",
                    available=False,
                    reason="Apple preview service is temporarily unavailable.",
                )
            self._cache[key] = (monotonic() + ttl, preview)
            self._cache.move_to_end(key)
            if len(self._cache) > _CACHE_SIZE:
                self._cache.popitem(last=False)
            return preview
        finally:
            self._pending.pop(key, None)

    async def close(self) -> None:
        for task in self._pending.values():
            task.cancel()
        await asyncio.gather(*self._pending.values(), return_exceptions=True)
