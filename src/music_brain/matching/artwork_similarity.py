"""Offline cover comparisons. Only the explicit cache warmer accesses the CDN."""

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from itertools import batched, product
from typing import Literal
from urllib.parse import urljoin

import httpx
from PIL import Image

from music_brain.db import Database, utcnow
from music_brain.ingest.artwork import sanitize_artwork_url

type Verdict = Literal["same", "different", "unknown"]
COVER_RANK = {"same": 0, "unknown": 1, "different": 2}
_MIN_DIMENSION = 32
_ZERO_HASH = "0" * 16


@dataclass(frozen=True)
class ArtworkFingerprint:
    url: str
    dhash: str
    vhash: str
    rgb4: str
    width: int
    height: int


@dataclass(frozen=True)
class ArtworkComparison:
    verdict: Verdict
    similarity: float
    struct_sim: float
    color_sim: float


def compute_fingerprint(image_bytes: bytes) -> ArtworkFingerprint:
    with Image.open(BytesIO(image_bytes)) as image:
        w, h = image.size
        if min(w, h) < _MIN_DIMENSION or w * h > 4096 * 4096:
            raise ValueError("Invalid artwork dimensions")
        if (
            "A" in image.getbands()
            or "a" in image.getbands()
            or "transparency" in image.info
        ):
            rgba = image.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = image.convert("RGB")
    side = min(w, h)
    if max(w, h) / side > 1.15:
        x, y = (w - side) // 2, (h - side) // 2
        rgb = rgb.crop((x, y, x + side, y + side))
    margin = round(side * 0.03)
    if side - 2 * margin >= 16:
        rgb = rgb.crop((margin, margin, rgb.width - margin, rgb.height - margin))
    gray = rgb.convert("L")
    gray_lo, gray_hi = gray.getextrema()
    channel_span = max(hi - lo for lo, hi in rgb.getextrema())
    if gray_hi - gray_lo < 12 and channel_span < 16:
        raise ValueError("Uninformative placeholder artwork")
    lanczos = Image.Resampling.LANCZOS

    def gradient(width: int, height: int, step: int) -> str:
        values = gray.resize((width, height), lanczos).tobytes()
        bits = 0
        for y in range(8):
            for x in range(8):
                i = y * width + x
                bits = (bits << 1) | (values[i] > values[i + step])
        return f"{bits:016x}"

    dhash, vhash = gradient(9, 8, 1), gradient(8, 9, 8)
    if dhash == _ZERO_HASH and vhash == _ZERO_HASH:
        raise ValueError("Uninformative placeholder artwork")
    return ArtworkFingerprint(
        "", dhash, vhash, rgb.resize((4, 4), lanczos).tobytes().hex(), w, h
    )


def _is_informative(fp: ArtworkFingerprint) -> bool:
    return min(fp.width, fp.height) >= _MIN_DIMENSION and not (
        fp.dhash == _ZERO_HASH and fp.vhash == _ZERO_HASH
    )


def compare_fingerprints(a: ArtworkFingerprint, b: ArtworkFingerprint) -> ArtworkComparison:
    if not _is_informative(a) or not _is_informative(b):
        return ArtworkComparison("unknown", 0.0, 0.0, 0.0)
    distance = (int(a.dhash, 16) ^ int(b.dhash, 16)).bit_count()
    distance += (int(a.vhash, 16) ^ int(b.vhash, 16)).bit_count()
    structure = 1 - distance / 128
    colors = zip(bytes.fromhex(a.rgb4), bytes.fromhex(b.rgb4), strict=True)
    color = 1 - sum(abs(x - y) for x, y in colors) / (48 * 255)
    verdict: Verdict = "unknown"
    if (structure >= 0.82 and color >= 0.82) or (structure >= 0.90 and color >= 0.75):
        verdict = "same"
    elif (structure <= 0.65 and color <= 0.72) or structure <= 0.58 or color <= 0.62:
        verdict = "different"
    return ArtworkComparison(verdict, round(0.6 * structure + 0.4 * color, 4), structure, color)


def _safe_urls(urls: Iterable[str | None]) -> set[str]:
    return {safe for url in urls if (safe := sanitize_artwork_url(url))}


def load_cached_fingerprints(
    conn: sqlite3.Connection, urls: Iterable[str | None] | None = None
) -> dict[str, ArtworkFingerprint]:
    """Load a URL set in one query, or the complete cache for streaming scans."""
    sql = "SELECT url,dhash,vhash,rgb4,width,height FROM artwork_fingerprints WHERE status='ok'"
    params = ()
    if urls is not None:
        if not (safe := _safe_urls(urls)):
            return {}
        sql += " AND url IN (SELECT value FROM json_each(?))"
        params = (json.dumps(list(safe)),)
    return {row[0]: ArtworkFingerprint(*row) for row in conn.execute(sql, params)}


def compare_artwork_urls(
    left_urls: Iterable[str | None],
    right_urls: Iterable[str | None],
    cache: dict[str, ArtworkFingerprint],
) -> tuple[Verdict, float | None]:
    left = {
        url for url in _safe_urls(left_urls) if (fp := cache.get(url)) and _is_informative(fp)
    }
    right = {
        url for url in _safe_urls(right_urls) if (fp := cache.get(url)) and _is_informative(fp)
    }
    pairs = [compare_fingerprints(cache[a], cache[b]) for a, b in product(left, right)]
    same = [pair.similarity for pair in pairs if pair.verdict == "same"]
    if same:
        return "same", max(same)
    if pairs and all(pair.verdict == "different" for pair in pairs):
        return "different", min(pair.similarity for pair in pairs)
    return "unknown", max((pair.similarity for pair in pairs), default=None)


def unique_cover_match[T](items: list[T], verdicts: list[Verdict]) -> T | None:
    if len(items) > 1 and verdicts.count("same") == 1 and "unknown" not in verdicts:
        return items[verdicts.index("same")]
    return None


def collect_library_artwork_urls(conn: sqlite3.Connection) -> set[str]:
    urls = set()

    def visit(value):
        if isinstance(value, dict):
            if url := sanitize_artwork_url(value.get("artwork_url")):
                urls.add(url)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for row in conn.execute("""
        SELECT raw_json FROM track_provider_map
        UNION ALL SELECT raw_json FROM track_provider_aliases
        UNION ALL SELECT source_track_json FROM review_queue WHERE status='pending'
        UNION ALL SELECT candidates_json FROM review_queue WHERE status='pending'
        UNION ALL SELECT research_json FROM review_queue WHERE status='pending'
    """):
        if row[0]:
            try:
                visit(json.loads(row[0]))
            except json.JSONDecodeError:
                continue
    return urls


async def _download(
    client: httpx.AsyncClient, url: str, limit: int, *, deadline_seconds: float = 15.0
) -> bytes:
    async with asyncio.timeout(deadline_seconds):
        for hop in range(3):
            async with client.stream(
                "GET",
                url,
                follow_redirects=False,
                timeout=min(5.0, deadline_seconds),
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    target = location and sanitize_artwork_url(urljoin(url, location))
                    if not target or hop == 2:
                        raise ValueError("Invalid artwork redirect")
                    url = target
                    continue
                response.raise_for_status()
                if not response.headers.get("content-type", "").lower().startswith("image/"):
                    raise ValueError("Expected image")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unexpected content encoding")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise ValueError("Artwork too large")
                    data.extend(chunk)
                return bytes(data)
    raise ValueError("Too many redirects")


async def warm_artwork_fingerprints(
    db: Database,
    urls: Iterable[str | None],
    *,
    client: httpx.AsyncClient | None = None,
    concurrency: int = 8,
    error_retry_hours: int = 24,
    max_bytes: int = 2 * 1024 * 1024,
    download_timeout: float = 15.0,
) -> dict[str, int]:
    pending = _safe_urls(urls)
    total = len(pending)
    cutoff = datetime.now(UTC) - timedelta(hours=error_retry_hours)
    with db.connect() as conn:
        for part in batched(sorted(pending), 900):
            placeholders = ",".join("?" for _ in part)
            for (url,) in conn.execute(
                f"SELECT url FROM artwork_fingerprints WHERE url IN ({placeholders}) "
                "AND (status='ok' OR julianday(fetched_at) > julianday(?))",
                (*part, cutoff.isoformat()),
            ):
                pending.remove(url)
    counts = dict(total=total, cached=total - len(pending), fetched=0, errors=0)
    if not pending:
        return counts
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def fetch(url):
        async with semaphore:
            try:
                data = await _download(http, url, max_bytes, deadline_seconds=download_timeout)
                fp = await asyncio.to_thread(compute_fingerprint, data)
            except Exception:
                # A malformed CDN response or decoder failure affects only this URL.
                counts["errors"] += 1
                return url, "error", None, None, None, None, None, utcnow()
            counts["fetched"] += 1
            return url, "ok", fp.dhash, fp.vhash, fp.rgb4, fp.width, fp.height, utcnow()

    async with nullcontext(client) if client else httpx.AsyncClient() as http:
        for batch in batched(sorted(pending), 128):
            rows = await asyncio.gather(*(fetch(url) for url in batch))
            with db.transaction() as conn:
                conn.executemany(
                    """
                    INSERT INTO artwork_fingerprints
                    (url,status,dhash,vhash,rgb4,width,height,fetched_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(url) DO UPDATE SET
                        status=excluded.status,dhash=excluded.dhash,vhash=excluded.vhash,
                        rgb4=excluded.rgb4,width=excluded.width,height=excluded.height,
                        fetched_at=excluded.fetched_at
                    WHERE artwork_fingerprints.status != 'ok'
                """,
                    rows,
                )
    return counts
