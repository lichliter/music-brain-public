"""Explicit, bounded, read-only provider requests for the local album cache."""

import asyncio
import json
import re
from collections import Counter, defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Literal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict

from music_brain import spotify_budget
from music_brain.auth import ytm
from music_brain.auth.guard import CredentialsChanged
from music_brain.db import read_catalog_cooldowns, utcnow
from music_brain.ingest.album_context import (
    album_fields,
    positive,
    spotify_album_fields,
    ytm_album_id,
)
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProviderAuthExpired,
    ProviderRequestError,
    UnsafeUrlError,
    require_origin,
)
from music_brain.ingest.ytm import _duration_ms
from music_brain.matching.artwork_similarity import compare_artwork_urls, load_cached_fingerprints
from music_brain.matching.audit import _mark_expired, connected_providers
from music_brain.matching.normalize import normalize_isrc, normalize_text
from music_brain.matching.split_release import _split_candidates
from music_brain.matching.tracklist_similarity import AlbumTrackEntry, apple_storefront, private
from music_brain.spotify_jobs import spotify_job
from music_brain.sync import catalog_lookup as lookup

SPOTIFY_PASS_UNITS = 20
_SPOTIFY_RETRY_DELAY = timedelta(hours=24)
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}")


class AlbumTracklistsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["reviews", "all"] = "reviews"
    providers: list[Literal["spotify", "apple", "ytm"]] | None = None
    limit: int = 100
    stale_hours: int = 168


def _json(raw, fallback):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _valid(provider, value):
    if not isinstance(value, str):
        return False
    return re.fullmatch(r"[0-9]+" if provider == "apple" else r"[A-Za-z0-9_-]+", value)


def collect_targets(db, scope):
    """Prefer pending reviews, then all bindings of their owners and split candidates."""
    targets = defaultdict(dict)
    blocked = set()
    ids = set()

    def add(item, provider=None, catalog=None):
        if not isinstance(item, dict):
            return
        p = provider or item.get("provider")
        key = catalog or item.get("catalog_id")
        if p not in ("apple", "spotify", "ytm") or not _valid(p, key):
            return
        if private(item):
            blocked.add((p, key))
        if isinstance(cid := item.get("canonical_id"), str):
            ids.add(cid)
        target = targets[p].setdefault(key, {})
        target.update(album_fields(item))
        if isinstance(item.get("album"), str):
            target["album"] = item["album"]

    with db.connect() as conn:
        for row in conn.execute(
            "SELECT * FROM review_queue WHERE status='pending' ORDER BY created_at"
        ):
            ids.add(row["canonical_id"])
            add(_json(row["source_track_json"], {}), row["source_provider"])
            for candidate in _json(row["candidates_json"], []):
                if isinstance(candidate, dict):
                    add(candidate, candidate.get("provider") or row["target_provider"])
            add(_json(row["research_json"], {}).get("candidate"), row["target_provider"])
        if scope == "reviews":
            ids.update(
                item["canonical_id"]
                for item in _split_candidates(conn, classification="all", source="all")
            )
        rows = list(
            conn.execute("""
            SELECT b.canonical_id,b.provider,b.catalog_id,b.raw_json,t.source_type
            FROM track_provider_bindings b JOIN tracks t USING(canonical_id)
            WHERE b.status='active' AND b.catalog_id!='' ORDER BY b.canonical_id,b.id
        """)
        )
        for cid, p, key, _, kind in rows:
            if kind in ("upload", "local"):
                blocked.add((p, key))
            if key in targets[p]:
                ids.add(cid)
        for cid, p, key, raw, _ in rows:
            if scope == "all" or cid in ids:
                add(_json(raw, {}), p, key)
    for p, key in blocked:
        targets[p].pop(key, None)
    return targets


_MAX_ITUNES_BYTES = 2 * 1024 * 1024
_ITUNES_TIMEOUT = 15.0


async def _itunes(client, clock, country, ids, album=False):
    params = {"id": ",".join(ids), "country": country}
    if album:
        params.update(entity="song", limit="200")
    url = require_origin(f"https://itunes.apple.com/lookup?{urlencode(params)}", "itunes.apple.com")
    await clock.wait()
    chunks: list[bytes] = []
    size = 0
    try:
        async with asyncio.timeout(_ITUNES_TIMEOUT):
            async with client.stream(
                "GET", url, follow_redirects=False, timeout=_ITUNES_TIMEOUT
            ) as response:
                if response.status_code in (403, 429):
                    raise lookup._ItunesRateLimited(
                        "iTunes lookup rate limited.", status=response.status_code
                    )
                if response.status_code != 200:
                    raise ProviderRequestError(
                        f"iTunes lookup failed with HTTP {response.status_code}.",
                        status=response.status_code,
                    )
                content_length = response.headers.get("content-length")
                if (
                    content_length
                    and content_length.isdigit()
                    and int(content_length) > _MAX_ITUNES_BYTES
                ):
                    raise ProviderRequestError("iTunes lookup response too large.")
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_ITUNES_BYTES:
                        raise ProviderRequestError("iTunes lookup response too large.")
                    chunks.append(chunk)
    except TimeoutError as exc:
        raise ProviderRequestError("iTunes lookup timed out.") from exc
    try:
        payload = json.loads(b"".join(chunks))
    except ValueError as exc:
        raise ProviderRequestError("Invalid iTunes lookup.") from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not all(isinstance(t, dict) for t in results):
        raise ProviderRequestError("Invalid iTunes lookup.")
    count = payload.get("resultCount", len(results))
    if album and (type(count) is not int or count != len(results)):
        raise ProviderRequestError("Inconsistent iTunes album result count.")
    return results


async def _youtube(query, *, video=None, album=None):
    raise ConnectorNotIncluded()


async def _spotify_references(client, ids, *, strict_ids):
    """Return fields for exact slots, {} for confirmed nulls, and None for retries."""
    body = await client.get(
        f"{lookup.SPOTIFY_ORIGIN}/v1/tracks?" + urlencode({"ids": ",".join(ids)})
    )
    tracks = body.get("tracks")
    if not isinstance(tracks, list) or len(tracks) != len(ids):
        raise ProviderRequestError("Invalid Spotify tracks response.")

    # A relink may substitute another requested ID. Check uniqueness before saving
    # even an exact positional match, so neither slot of a duplicate is trusted.
    counts = Counter(
        t["id"] for t in tracks if isinstance(t, dict) and isinstance(t.get("id"), str)
    )
    refs = {}
    for key, track in zip(ids, tracks, strict=True):
        if track is None:
            continue
        if (
            not isinstance(track, dict)
            or track.get("id") != key
            or counts[key] != 1
            or track.get("linked_from") is not None
            or track.get("type", "track") != "track"
            or track.get("is_local") is True
            or not isinstance(track.get("album"), dict)
            or not _valid("spotify", track["album"].get("id"))
            or (strict_ids and not _SPOTIFY_ID.fullmatch(track["album"]["id"]))
        ):
            refs[key] = None
            continue
        refs[key] = spotify_album_fields(track, track["album"])
    # A mismatched response cannot establish a permanent negative either.
    ambiguous = None in refs.values()
    return {key: refs.get(key, None if ambiguous else {}) for key in ids}


async def _references(p, client, clock, country, ids):
    found = {}
    if p == "apple":
        for t in await _itunes(client, clock, country, ids):
            if t.get("wrapperType") == "track" and str(t.get("trackId")) in ids:
                # iTunes track rows report trackCount for the track's disc, not the full album.
                single_disc = positive(t.get("discCount")) == 1
                found[str(t["trackId"])] = album_fields(
                    dict(
                        album_id=str(t.get("collectionId") or ""),
                        track_number=t.get("trackNumber"),
                        disc_number=t.get("discNumber"),
                        total_tracks=t.get("trackCount") if single_disc else None,
                    )
                )
    elif p == "spotify":
        return await _spotify_references(client, ids, strict_ids=False)
    else:
        for video in ids:
            data = await _youtube(client, video=video)
            for t in _tracks(data):
                if isinstance(t, dict) and t.get("videoId") == video:
                    if aid := ytm_album_id(t.get("album")):
                        found[video] = {"album_id": aid}
                    break
    return found


def _tracks(data):
    return data["tracks"] if isinstance(data.get("tracks"), list) else []


def _entry(title, catalog, disc, number, duration, code=None):
    return AlbumTrackEntry(
        positive(disc),
        positive(number),
        title if isinstance(title, str) else "",
        normalize_text(title),
        positive(duration),
        str(catalog) if catalog else None,
        normalize_isrc(code),
    )


async def _album(p, client, clock, country, aid, ref):
    name = ref.get("album", "")
    expected = ref.get("total_tracks")
    if p == "apple":
        results = await _itunes(client, clock, country, [aid], album=True)
        collections = [
            t
            for t in results
            if t.get("wrapperType") == "collection" and str(t.get("collectionId")) == aid
        ]
        collection = collections[0] if len(collections) == 1 else {}
        name = collection.get("collectionName") or name
        items = [
            t
            for t in results
            if t.get("wrapperType") == "track" and str(t.get("collectionId")) == aid
        ]
        # entity=song can include music videos in the collection total. Validate
        # every row before filtering so a bad video cannot hide a missing song.
        complete = (
            positive(collection.get("trackCount")) == len(items) == len(results) - 1
            and all(
                t.get("kind", "song") in ("song", "music-video")
                and re.fullmatch(r"[1-9][0-9]*", str(t.get("trackId")))
                and isinstance(t.get("trackName"), str)
                and t["trackName"].strip()
                for t in items
            )
            and len({str(t["trackId"]) for t in items}) == len(items)
        )
        tracks = [
            _entry(
                t.get("trackName"),
                t.get("trackId"),
                t.get("discNumber"),
                t.get("trackNumber"),
                t.get("trackTimeMillis"),
                t.get("isrc"),
            )
            for t in items
            if t.get("kind") != "music-video"
        ]
        expected = len(tracks) if complete else 0
    elif p == "spotify":
        items = await client.spotify_album_tracks(aid, name, None)
        tracks = [
            _entry(
                t.title,
                t.catalog_id,
                t.raw_metadata.get("disc_number"),
                t.raw_metadata.get("track_number"),
                t.duration_ms,
                t.isrc,
            )
            for t in items
        ]
        expected = expected or len(tracks)
    else:
        data = await _youtube(client, album=aid)
        name = data.get("title") or name
        items = _tracks(data)
        tracks = [
            _entry(
                t.get("title"),
                t.get("videoId"),
                t.get("discNumber"),
                t.get("trackNumber") or idx,
                positive(t.get("duration_ms")) or _duration_ms(t),
            )
            for idx, t in enumerate(items, 1)
            if isinstance(t, dict)
        ]
        expected = positive(data.get("trackCount", len(items)))
    return name if isinstance(name, str) else "", expected or 0, tracks


def _save_refs(db, p, country, refs):
    with db.transaction() as conn:
        for key, ref in refs.items():
            if ref is None:
                status, ref = "error", {}
            else:
                status = "ok" if ref.get("album_id") else "not_found"
            conn.execute(
                """INSERT INTO track_album_refs VALUES (?,?,?,?,?,?,?,?,?,NULL,?)
                ON CONFLICT DO UPDATE SET
                    album_id=excluded.album_id, disc_number=excluded.disc_number,
                    track_number=excluded.track_number, total_tracks=excluded.total_tracks,
                    album_type=excluded.album_type, status=excluded.status,
                    error=excluded.error, fetched_at=excluded.fetched_at
                WHERE excluded.provider!='spotify' OR excluded.status='ok'
                    OR track_album_refs.status!='ok'""",
                (
                    p,
                    key,
                    country,
                    ref.get("album_id"),
                    ref.get("disc_number"),
                    ref.get("track_number"),
                    ref.get("total_tracks"),
                    ref.get("album_type"),
                    status,
                    utcnow(),
                ),
            )


async def _warm_album(db, p, client, clock, country, aid, ref, report):
    try:
        name, total, entries = await _album(p, client, clock, country, aid, ref)
        complete = (
            total == len(entries) > 0
            and all(t.title.strip() and t.catalog_id for t in entries)
            and len({t.catalog_id for t in entries}) == total
        )
        status = "ok" if complete else "incomplete"
    except ProviderRequestError as exc:
        if exc.status in (401, 403, 429) or isinstance(exc, ProviderAuthExpired):
            raise
        name, total, entries, status = "", 0, [], "error"
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO album_tracklists VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT DO UPDATE SET
                album_name=excluded.album_name, album_type=excluded.album_type,
                track_count=excluded.track_count, tracks_json=excluded.tracks_json,
                status=excluded.status, error=excluded.error, fetched_at=excluded.fetched_at
            WHERE excluded.provider!='spotify' OR excluded.status='ok'
                OR album_tracklists.status!='ok'""",
            (
                p,
                aid,
                country,
                name,
                ref.get("album_type"),
                total,
                json.dumps([asdict(t) for t in entries]),
                status,
                None if status == "ok" else "Album read failed or incomplete.",
                utcnow(),
            ),
        )
    report[status] += 1
    return status


@asynccontextmanager
async def _provider_result(db, store, p, report):
    try:
        yield
    except lookup.BudgetExhausted:
        report["status"] = "budget_exhausted"
    except lookup._ItunesRateLimited:
        report["status"] = "rate_limited"
    except ProviderAuthExpired as exc:
        await _mark_expired(store, db, p, exc.generation)
        report["status"] = "expired"
    except ProviderRequestError as exc:
        if exc.status == 429:
            if p != "apple":
                lookup._catalog_hold(db, p, exc, store)
            report["status"] = "rate_limited"
        else:
            report["status"] = "error"
    except (CredentialsChanged, ytm.YtmRedirectError, UnsafeUrlError, httpx.HTTPError):
        report["status"] = "error"


@asynccontextmanager
async def _spotify_client(db, store, delay, report):
    # Opening the client can itself refresh credentials. Check the shared gate first.
    budget = min(SPOTIFY_PASS_UNITS, spotify_budget.remaining(db, "album"))
    report["budget"] = budget
    if budget <= 0:
        raise lookup.BudgetExhausted()
    async with AsyncExitStack() as clients:
        client = await lookup.CatalogQueries.open(
            "spotify", clients, db, store, delay, request_budget=budget, quota_budget=budget
        )
        client.spotify_budget_job = "album"
        client.stop_on_limit_or_auth = True
        try:
            yield client
        finally:
            report.update(
                requests=client.requests_made,
                units=client.estimated_quota_units,
                retries=sum(op.retries for op in client.usage.values()),
            )


async def _warm_provider(db, store, p, targets, limit, stale_hours, delay, report):
    cutoff = datetime.now(UTC) - timedelta(hours=stale_hours)
    with db.connect() as conn:
        country = apple_storefront(conn) if p == "apple" else ""
        until = lookup._parse_cooldown_until(read_catalog_cooldowns(conn).get(p) or "")
        if p != "apple" and until and until > datetime.now(UTC):
            report["status"] = "cooldown"
            return
        refs = {
            r["catalog_id"]: dict(r)
            for r in conn.execute(
                """SELECT * FROM track_album_refs WHERE provider=? AND storefront=?
               AND julianday(fetched_at)>julianday(?)""",
                (p, country, cutoff.isoformat()),
            )
        }
        cached = {
            r[0]
            for r in conn.execute(
                """SELECT album_id FROM album_tracklists WHERE provider=? AND storefront=?
               AND julianday(fetched_at)>julianday(?)""",
                (p, country, cutoff.isoformat()),
            )
        }
    pending = {}
    captured = {}
    missing = []
    for key, raw in targets.items():
        ref = refs.get(key)
        raw_clean = dict(raw)
        if raw_clean.get("album_id") and (
            not _valid(p, raw_clean["album_id"])
            or (p == "ytm" and not ytm_album_id(raw_clean["album_id"]))
        ):
            raw_clean.pop("album_id", None)
        if ref and ref["status"] != "ok" and not raw_clean.get("album_id"):
            continue
        fields = {**album_fields(ref or {}), **raw_clean}
        aid = fields.get("album_id")
        if not _valid(p, aid) or (p == "ytm" and not ytm_album_id(aid)):
            missing.append(key)
        else:
            if not ref or ref["album_id"] != aid:
                captured[key] = fields
            if aid not in cached:
                pending.setdefault(aid, fields)
    if captured:
        _save_refs(db, p, country, captured)
    if not pending and not missing:
        return
    if p != "apple" and p not in connected_providers(db, store):
        report["status"] = "disconnected"
        return
    async with AsyncExitStack() as clients:
        clock = lookup._ItunesClock(3.1 if delay else 0.0)
        if p == "apple":
            client = await clients.enter_async_context(lookup._itunes_client())
        elif p == "spotify":
            client = await clients.enter_async_context(_spotify_client(db, store, delay, report))
        else:
            client = await lookup.CatalogQueries.open(p, clients, db, store, delay)
            client.stop_on_limit_or_auth = True
        # Budget unresolved song IDs too, especially one-request-per-video watch lookups.
        count = max(0, limit - len(pending))
        if p == "spotify":
            count = min(count, client.quota_remaining)
        for batch in batched(missing[:count], 1 if p == "ytm" else 50):
            found = await _references(p, client, clock, country, batch)
            resolved = {}
            for key in batch:
                fields = found.get(key, {})
                if fields is None:
                    resolved[key] = None
                    report["error"] += 1
                    continue
                aid = fields.get("album_id")
                if not _valid(p, aid):
                    resolved[key] = {}
                    continue
                resolved[key] = fields
                if aid not in cached:
                    pending.setdefault(aid, {**targets[key], **fields})
            _save_refs(db, p, country, resolved)
            report["resolved"] += (
                sum(bool(ref) for ref in found.values()) if p == "spotify" else len(found)
            )
        for aid, ref in list(pending.items())[:limit]:
            await _warm_album(db, p, client, clock, country, aid, ref, report)


@spotify_job("album")
async def warm_album_tracklists(db, store, request, delay):
    targets = await asyncio.to_thread(collect_targets, db, request.scope)
    results = {}
    providers = request.providers if request.providers is not None else ["apple", "ytm", "spotify"]
    for p in dict.fromkeys(providers):
        report = results[p] = dict(status="finished", resolved=0, ok=0, incomplete=0, error=0)
        if not targets[p]:
            continue
        async with _provider_result(db, store, p, report):
            await _warm_provider(
                db,
                store,
                p,
                targets[p],
                min(500, max(1, request.limit)),
                min(87600, max(0, request.stale_hours)),
                delay,
                report,
            )
    return {"providers": results}


def _same_cover_releases(conn, candidates):
    """Require a cached cover match on this canonical track or one of its recording aliases."""
    if not candidates:
        return {}
    covers = load_cached_fingerprints(conn)
    peers = defaultdict(list)
    for cid, raw in conn.execute(
        """WITH owners(cid) AS (SELECT value FROM json_each(?)),
        peers(cid, canonical_id) AS (
            SELECT cid,cid FROM owners
            UNION
            SELECT o.cid,m.canonical_id FROM owners o
            JOIN recording_group_members g ON g.canonical_id=o.cid
            JOIN recording_group_members m ON m.group_id=g.group_id
        )
        SELECT p.cid,b.raw_json FROM peers p
        JOIN track_provider_bindings b USING(canonical_id)
        JOIN tracks t USING(canonical_id)
        WHERE b.provider!='spotify' AND b.status='active' AND trim(b.catalog_id)!=''
            AND coalesce(t.source_type,'catalog')='catalog'""",
        (json.dumps([cid for cid, _, _ in candidates]),),
    ):
        item = _json(raw, {})
        if not private(item):
            peers[cid].append(item.get("artwork_url"))
    eligible = {}
    for cid, url, fields in candidates:
        if compare_artwork_urls([url], peers[cid], covers)[0] == "same":
            eligible.setdefault(fields["album_id"], fields)
    return eligible


def _maintenance_work(db, album_ids, report):
    """Use only existing active catalog bindings. Reviews alone never queue a read."""
    cutoff = (datetime.now(UTC) - _SPOTIFY_RETRY_DELAY).isoformat()
    missing = {}
    captured = {}
    candidates = []
    requested = dict.fromkeys(album_ids)
    with db.connect() as conn:
        albums = {
            r["album_id"]: r
            for r in conn.execute(
                """SELECT album_id,status,julianday(fetched_at)>julianday(?) AS recent
                FROM album_tracklists WHERE provider='spotify'
                AND storefront='' AND album_id IN (SELECT value FROM json_each(?))
                ORDER BY julianday(fetched_at)""",
                (cutoff, json.dumps(list(requested))),
            )
        }
        cached = {aid for aid, row in albums.items() if row["status"] == "ok"}
        for row in conn.execute(
            """
            SELECT b.canonical_id,b.catalog_id,b.raw_json,r.status,r.album_id,
                   r.album_type,r.total_tracks,julianday(r.fetched_at)>julianday(?) AS recent
            FROM track_provider_bindings b JOIN tracks t USING(canonical_id)
            LEFT JOIN track_album_refs r ON r.provider=b.provider AND r.catalog_id=b.catalog_id
                AND r.storefront=''
            WHERE b.provider='spotify' AND b.status='active' AND b.catalog_id!=''
                AND coalesce(t.source_type,'catalog')='catalog'
            ORDER BY julianday(r.fetched_at), b.catalog_id
        """,
            (cutoff,),
        ):
            key = row["catalog_id"]
            raw = _json(row["raw_json"], {})
            if not _SPOTIFY_ID.fullmatch(key) or private(raw):
                continue
            fields = album_fields(raw)
            if row["status"] in (None, "error"):
                if not _SPOTIFY_ID.fullmatch(fields.get("album_id", "")):
                    missing[key] = row["recent"]
                    continue
                captured[key] = fields
            elif (
                row["status"] != "ok" or fields.get("album_id", row["album_id"]) != row["album_id"]
            ):
                continue
            else:
                fields.update(album_fields(dict(row)))
            aid = fields.get("album_id")
            if aid in requested and aid not in cached and _SPOTIFY_ID.fullmatch(aid):
                if isinstance(raw.get("album"), str):
                    fields["album"] = raw["album"]
                candidates.append((row["canonical_id"], raw.get("artwork_url"), fields))

        eligible = _same_cover_releases(conn, candidates)
    if captured:
        _save_refs(db, "spotify", "", captured)
    for key in captured:
        missing.pop(key, None)
    ready = [key for key, recent in missing.items() if not recent]
    # Keep new work first, then oldest retries, even if passes are days apart.
    pending = {aid: eligible[aid] for aid in requested if aid in eligible and aid not in albums}
    for aid, row in albums.items():
        if aid in eligible and not row["recent"]:
            pending[aid] = eligible[aid]
    report.update(
        captured=len(captured),
        refs_remaining=len(missing),
        refs_deferred=len(missing) - len(ready),
        albums_remaining=len(eligible),
        albums_deferred=len(eligible) - len(pending),
        albums_cached=len(cached),
        albums_ineligible=len(requested) - len(cached) - len(eligible),
    )
    return ready, pending


@spotify_job("album")
async def maintain_spotify_albums(db, store, delay, album_ids=()):
    """One scheduled pass under the caller's job lock. The caches are the checkpoint."""
    report = dict(
        status="finished",
        requests=0,
        units=0,
        retries=0,
        resolved=0,
        not_found=0,
        ok=0,
        incomplete=0,
        error=0,
    )
    missing, pending = _maintenance_work(db, album_ids, report)
    if not missing and not pending:
        if report["refs_deferred"] or report["albums_deferred"]:
            report["status"] = "deferred"
        return report
    with db.connect() as conn:
        until = lookup._parse_cooldown_until(read_catalog_cooldowns(conn).get("spotify") or "")
    if until and until > datetime.now(UTC):
        report["status"] = "cooldown"
        return report
    if "spotify" not in connected_providers(db, store):
        report["status"] = "disconnected"
        return report

    async with _provider_result(db, store, "spotify", report):
        async with _spotify_client(db, store, delay, report) as client:
            # Give explicit targets first turn. Switch to references at half budget,
            # then use any leftover units for more albums.
            albums = deque(pending.items())
            while client.quota_remaining and (albums or missing):
                if albums and (
                    not missing or client.estimated_quota_units * 2 < client.quota_budget
                ):
                    aid, ref = albums.popleft()
                    status = await _warm_album(db, "spotify", client, None, "", aid, ref, report)
                    if status == "ok":
                        report["albums_remaining"] -= 1
                    else:
                        report["albums_deferred"] += 1
                    continue

                batch = missing[: client.quota_remaining]
                refs = await _spotify_references(client, batch, strict_ids=True)
                _save_refs(db, "spotify", "", refs)
                report["resolved"] += sum(bool(ref) for ref in refs.values())
                report["not_found"] += sum(ref == {} for ref in refs.values())
                report["refs_deferred"] += sum(ref is None for ref in refs.values())
                del missing[: len(batch)]
                report["refs_remaining"] = len(missing) + report["refs_deferred"]
            if missing or albums:
                report["status"] = "budget_exhausted"
            elif report["refs_deferred"] or report["albums_deferred"]:
                report["status"] = "deferred"
    return report
