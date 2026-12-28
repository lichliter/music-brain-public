"""Short local transactions only. Each source commits its own complete sweep."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx

from music_brain.constants import CONCERT_PROVIDERS
from music_brain.db import utcnow
from music_brain.ingest.sanitize import scrub
from music_brain.matching.normalize import normalize_text

from .artists import artist_tracks, library_artists
from .matcher import match
from .sources.base import PT, ConcertSource, SourceError
from .sources.feeds import Feed
from .sources.jambase import JamBase
from .sources.seatgeek import SeatGeek


def cities(db):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM concert_cities ORDER BY city_id")]


def settings(db, city_id=None):
    """The shared preferences plus one city, the first when none is given."""
    with db.connect() as conn:
        row = conn.execute(
            """SELECT track_scope,refresh_cadence,lookahead_days,jambase_monthly_budget,c.*
            FROM concert_settings JOIN concert_cities c
            WHERE ? IS NULL OR city_id=? ORDER BY city_id LIMIT 1""",
            (city_id, city_id),
        ).fetchone()
    if not row:
        raise LookupError("City not found")
    return dict(row)


def feeds(db):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM concert_feeds ORDER BY feed_id")]


def venue_record(row):
    venue = dict(row)
    venue["aliases"] = json.loads(venue.pop("aliases_json"))
    venue["enabled"] = bool(venue.get("enabled", 1))
    return venue


def favorite_venues(conn, enabled_only=False):
    clause = "WHERE enabled=1" if enabled_only else ""
    return [
        venue_record(row)
        for row in conn.execute(
            f"""SELECT venue_id,name,norm_name,norm_city,aliases_json,city,
            calendar_url,feed_id,enabled
        FROM concert_favorite_venues {clause} ORDER BY name COLLATE NOCASE"""
        )
    ]


def list_venues(db):
    with db.connect() as conn:
        venues = favorite_venues(conn)
    if not venues:
        return []
    artists = library_artists(db, settings(db)["track_scope"])
    counts, library = Counter(), Counter()
    for city in cities(db):
        config = settings(db, city["city_id"])
        for row in upcoming(db, config, artists, include_unmatched=True, venues=venues):
            for key in row["_favorites"]:
                counts[key] += 1
                if row["matched_artists"]:
                    library[key] += 1
    for venue in venues:
        key = venue["venue_id"]
        del venue["norm_name"], venue["norm_city"]
        venue.update(upcoming_count=counts[key], library_match_count=library[key])
    return venues


def window(days):
    today = datetime.now(PT).date()
    return today.isoformat(), (today + timedelta(days=days)).isoformat()


def upcoming(
    db,
    config,
    artists,
    days=None,
    include_tributes=False,
    include_outside_radius=False,
    include_unmatched=False,
    venues=None,
):
    with db.connect() as conn:
        if venues is None:
            venues = favorite_venues(conn)
        ignored = {tuple(r) for r in conn.execute("SELECT * FROM concert_artist_ignores")}
        rows = conn.execute(
            """SELECT e.source,e.event_json,e.feed_id FROM concert_events e
            LEFT JOIN concert_feeds f USING(feed_id)
            WHERE e.city_id=? AND e.start_date BETWEEN ? AND ?
              AND (e.feed_id IS NULL OR f.enabled=1)
            ORDER BY e.start_date,e.source,e.source_event_id""",
            (config["city_id"], *window(days or config["lookahead_days"])),
        ).fetchall()
    events = [dict(json.loads(r[1]), source=r[0], feed_id=r[2]) for r in rows]
    return match(
        events,
        config,
        artists,
        ignored,
        include_tributes,
        include_outside_radius,
        include_unmatched,
        venues,
    )


def list_concerts(
    db,
    scope=None,
    sort="tracks",
    min_tracks=None,
    days=None,
    source=None,
    q="",
    include_unmatched=False,
    include_tributes=False,
    include_outside_radius=False,
    favorite_venues_only=False,
    venue_id=None,
    city_id=None,
):
    venue_view = favorite_venues_only or venue_id is not None
    include_unmatched = include_unmatched or venue_view
    if min_tracks is None:
        min_tracks = 0 if include_unmatched else 1
    config = settings(db, city_id)
    artists = library_artists(db, scope or config["track_scope"])
    results = []
    for row in upcoming(
        db, config, artists, days, include_tributes, include_outside_radius, include_unmatched
    ):
        if source and source not in row["sources"]:
            continue
        favorites = row.pop("_favorites")
        if venue_id is not None:
            favorite = favorites.get(venue_id)
        elif venue_view:
            favorite = next((v for v in favorites.values() if v.get("enabled", True)), None)
        else:
            favorite = next(iter(favorites.values()), None)
        if venue_view and not favorite:
            continue
        row["favorite_venue"] = (
            {k: favorite[k] for k in ("venue_id", "name", "calendar_url")} if favorite else None
        )
        if row["track_count"] < min_tracks:
            continue
        fields = [
            row["title"],
            row["venue"],
            row["city"],
            *(a["name"] for a in row["performers"]),
            *(a["display_name"] for a in row["matched_artists"]),
        ]
        if q and normalize_text(q) not in normalize_text(" ".join(filter(None, fields))):
            continue
        results.append(row)

    def order(row):
        dist = row["distance_miles"]
        return (
            -row["track_count"]
            if sort == "tracks"
            else (dist if dist is not None else float("inf"))
            if sort == "distance"
            else 0,
            row["start_date"],
            row["start"],
            row["title"],
        )

    return sorted(results, key=order)


def list_concert_artists(db, scope=None, q="", limit=100, only_with_concerts=False):
    config = settings(db)
    artists = library_artists(db, scope or config["track_scope"])
    counts = Counter(
        a["norm_artist"] for row in upcoming(db, config, artists) for a in row["matched_artists"]
    )
    return sorted(
        (
            dict(a, concert_count=counts[k])
            for k, a in artists.items()
            if normalize_text(q) in k and (not only_with_concerts or counts[k])
        ),
        key=lambda a: (-a["active_track_count"], a["norm_artist"]),
    )[:limit]


def list_artist_tracks(db, norm_artist: str, scope=None):
    config = settings(db)
    return artist_tracks(db, norm_artist, scope or config["track_scope"])


def begin(db, mode):
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """UPDATE concert_runs SET status='failed',finished_at=?
            WHERE status='running' AND julianday(started_at)<julianday('now','-2 hours')""",
            (utcnow(),),
        )
        return conn.execute(
            "INSERT INTO concert_runs(mode,started_at) VALUES (?,?)", (mode, utcnow())
        ).lastrowid


def status(db):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM concert_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if not row:
        return {"status": "idle", "results": {}}
    result = dict(row, results=json.loads(row["results"]))
    if row["status"] == "running" and datetime.fromisoformat(row["started_at"]) < (
        datetime.now(UTC) - timedelta(hours=2)
    ):
        result.update(status="failed", progress=None, results={"refresh": {"error": "Interrupted"}})
    return result


def save_batch(db, source, batch, stamp, end, city_id=None):
    city_id = city_id or settings(db)["city_id"]
    feed_id = source.feed["feed_id"] if isinstance(source, Feed) else None
    values = []
    for row in batch.events:
        # Malformed items invalidate a sweep before any pruning.
        if not all(isinstance(row[k] or "", str) for k in ("title", "venue", "city", "status")):
            raise SourceError("Invalid event metadata")
        cancelled = "cancel" in row["status"].lower()
        values.append(
            (
                city_id,
                source.name,
                row["source_event_id"],
                feed_id,
                row["start_date"],
                None if cancelled else json.dumps(row, allow_nan=False),
            )
        )
    with db.transaction(immediate=True) as conn:
        if batch.replace:
            conn.execute(
                "DELETE FROM concert_events WHERE city_id=? AND source=?", (city_id, source.name)
            )
        conn.executemany(
            """INSERT OR REPLACE INTO concert_events
            (city_id,source,source_event_id,feed_id,start_date,event_json)
            VALUES (?,?,?,?,?,?)""",
            (r for r in values if r[-1] is not None),
        )
        conn.executemany(
            "DELETE FROM concert_events WHERE city_id=? AND source=? AND source_event_id=?",
            [r[:3] for r in values if r[-1] is None]
            + [(city_id, source.name, key) for key in batch.deleted_ids],
        )
        if feed_id and batch.replace:
            conn.execute(
                """UPDATE concert_feeds SET etag=?,last_modified=?,last_success_at=?
                WHERE feed_id=?""",
                (batch.etag, batch.last_modified, stamp, feed_id),
            )
        if source.name == "jambase":
            conn.execute(
                """UPDATE concert_cities SET jambase_since=?,jambase_through=?,
                jambase_full_at=coalesce(?,jambase_full_at) WHERE city_id=?""",
                (stamp, end, stamp if batch.replace else None, city_id),
            )


async def refresh(db, store, mode, run_id, transport, results, city_ids):
    shared: list[ConcertSource] = []
    unreadable = {}
    credentials = []
    async with httpx.AsyncClient(transport=transport, timeout=20, trust_env=False) as client:
        for provider in CONCERT_PROVIDERS:
            try:
                key = store.read(provider)
                if not key:
                    continue
                credentials.extend(
                    v
                    for k, v in key.items()
                    if k in {"client_id", "client_secret", "api_key"}
                    and isinstance(v, str)
                    and len(v) >= 8
                )
                if provider == "jambase":
                    shared.append(JamBase(db, client, key["api_key"]))
                elif provider == "seatgeek":
                    shared.append(SeatGeek(transport, key["client_id"], key.get("client_secret")))
            except (KeyError, ValueError, OSError):
                unreadable[provider] = {"error": "Could not read credentials."}
        pending = list(city_ids)
        existing = {c["city_id"] for c in cities(db)}
        while pending:
            city_id = pending.pop(0)
            outcome = results[str(city_id)] = dict(unreadable)
            sources = shared + [
                Feed(transport, f) for f in feeds(db) if f["enabled"] and f["city_id"] == city_id
            ]
            await refresh_city(
                db, mode, run_id, city_id, sources, credentials, outcome, results
            )
            if not pending:
                # A city added during a run cannot start its own, so finish it here.
                pending = [
                    c["city_id"]
                    for c in cities(db)
                    if c["city_id"] not in existing and str(c["city_id"]) not in results
                ]
    with db.transaction() as conn:
        conn.execute("DELETE FROM concert_events WHERE start_date<?", (window(0)[0],))


async def refresh_city(db, mode, run_id, city_id, sources, credentials, outcome, results):
    for source in sources:
        try:
            # Read again for each source. The city can be removed at any point.
            config = settings(db, city_id)
        except LookupError:
            break
        start, end = window(config["lookahead_days"])
        with db.transaction() as conn:
            conn.execute(
                "UPDATE concert_runs SET city_id=?,progress=?,results=? WHERE run_id=?",
                (city_id, source.name, json.dumps(results), run_id),
            )
        try:
            stamp = utcnow()
            batch = await source.fetch(config, start, end, mode == "full")
            # Protect against provider echoes in metadata or ticket URLs.
            if credentials:
                batch.events = scrub(batch.events, credentials)
            save_batch(db, source, batch, stamp, end, city_id)
            outcome[source.name] = {"events": len(batch.events)}
        except SourceError as exc:
            outcome[source.name] = {"error": str(exc)}
        except Exception:
            outcome[source.name] = {"error": "Fetch failed. Check credentials and source data."}
    complete = bool(outcome) and not any("error" in result for result in outcome.values())
    with db.transaction() as conn:
        if not conn.execute(
            "UPDATE concert_cities SET last_refresh_at=iif(?,?,last_refresh_at) WHERE city_id=?",
            (complete, utcnow(), city_id),
        ).rowcount:
            outcome.clear()


async def run_concert_refresh(
    db, store, mode="incremental", *, run_id=None, transport=None, city_ids=None
):
    run_id = run_id or begin(db, mode)
    city_ids = city_ids or [c["city_id"] for c in cities(db)]
    results = {}
    state = "failed"
    try:
        async with asyncio.timeout(5400):
            await refresh(
                db, store, mode, run_id, transport or httpx.AsyncHTTPTransport(), results, city_ids
            )
        outcomes = [result for city in results.values() for result in city.values()]
        successes = sum("error" not in result for result in outcomes)
        if not outcomes:
            state = "skipped"
        elif successes:
            state = "succeeded" if successes == len(outcomes) else "partial"
    except Exception:
        results["refresh"] = {"error": "Refresh interrupted"}
    finally:
        with db.transaction() as conn:
            conn.execute(
                """UPDATE concert_runs SET status=?,results=?,finished_at=?,progress=NULL,
                city_id=NULL WHERE run_id=?""",
                (state, json.dumps(results), utcnow(), run_id),
            )
    return state


def due(config, latest=None):
    cadence = config["refresh_cadence"]
    if cadence == "manual":
        return False
    # Another city's failure says nothing about this one.
    outcome = latest["results"].get(str(config["city_id"]), {}) if latest else {}
    if any("error" in result for result in outcome.values()) and latest.get("finished_at"):
        # Suppress rapid scheduled retries, even when the last success is overdue.
        return datetime.now(UTC) - datetime.fromisoformat(latest["finished_at"]) >= timedelta(
            hours=6
        )
    last = config["last_refresh_at"]
    # Allow for the runtime of the previous Monday's job.
    return not last or datetime.now(UTC) - datetime.fromisoformat(last) >= timedelta(
        days=27.5 if cadence == "monthly" else 6.5
    )
