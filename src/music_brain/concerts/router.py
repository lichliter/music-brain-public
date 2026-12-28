"""Concert configuration, cached discovery and background refresh endpoints."""

import asyncio
import json
import sqlite3
from contextlib import contextmanager
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from music_brain.constants import CONCERT_PROVIDERS
from music_brain.db import utcnow
from music_brain.matching.normalize import normalize_text

from . import places, service
from .dedup import normalize_venue
from .sources.feeds import Feed
from .sources.jambase import usage

router = APIRouter(prefix="/api/concerts", tags=["concerts"])
Scope = Literal["all_active", "liked_only"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Preferences(Body):
    track_scope: Scope
    refresh_cadence: Literal["manual", "weekly", "monthly"]
    lookahead_days: int = Field(ge=1, le=180)
    jambase_monthly_budget: int = Field(ge=0, le=999)


class CityInput(Body):
    name: str = Field(min_length=1, max_length=150)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class CityArea(Body):
    radius_miles: int = Field(ge=1, le=500)


class FeedInput(Body):
    city_id: int | None = None
    name: str = Field(min_length=1, max_length=150)
    url: str = Field(pattern=r"^https?://", max_length=2048)
    format: Literal["auto", "jsonld", "ical", "rss", "wp_tribe"] = "auto"
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def public_url(cls, value: str) -> str:
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("Invalid feed URL") from None
        if not url.host or url.userinfo:
            raise ValueError("Use a public feed URL without credentials")
        return value


class JamKey(Body):
    api_key: SecretStr = Field(min_length=1)


class SeatKey(Body):
    client_id: SecretStr = Field(min_length=1)
    client_secret: SecretStr | None = None


class Ignore(Body):
    norm_artist: str = Field(min_length=1)
    source: str
    source_artist_key: str


class Refresh(Body):
    mode: Literal["incremental", "full"] = "incremental"
    city_id: int | None = None


@contextmanager
def edit(db):
    with db.transaction(immediate=True) as conn:
        if conn.execute(
            "SELECT 1 FROM concert_runs WHERE status='running' "
            "AND julianday(started_at)>=julianday('now','-2 hours')"
        ).fetchone():
            raise HTTPException(409, "Wait for concert refresh to finish.")
        yield conn


def get_city(db, city_id):
    """Check a city before using it. None means the first one."""
    try:
        return service.settings(db, city_id)
    except LookupError:
        raise HTTPException(404, "City not found") from None


@router.get("")
def concerts(
    request: Request,
    city: int | None = None,
    scope: Scope | None = None,
    sort: Literal["tracks", "date", "distance"] = "tracks",
    min_tracks: int | None = Query(None, ge=0),
    favorite_venues_only: bool = False,
    venue_id: int | None = None,
    days: int | None = Query(None, ge=1, le=180),
    source: str | None = None,
    q: str = "",
    include_unmatched: bool = False,
    include_tributes: bool = False,
    include_outside_radius: bool = False,
):
    get_city(request.app.state.db, city)
    return service.list_concerts(
        request.app.state.db,
        scope,
        sort,
        min_tracks,
        days,
        source,
        q,
        include_unmatched,
        include_tributes,
        include_outside_radius,
        favorite_venues_only,
        venue_id,
        city,
    )


CITY = "city_id,name,latitude,longitude,radius_miles,last_refresh_at"


@router.get("/cities")
def cities(request: Request):
    with request.app.state.db.connect() as conn:
        return [
            dict(r) for r in conn.execute(f"SELECT {CITY} FROM concert_cities ORDER BY city_id")
        ]


@router.get("/cities/search")
async def search_cities(q: str = Query(min_length=2, max_length=100)):
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(), timeout=10, trust_env=False
        ) as client:
            return await places.search(client, q)
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(502, "City search is unavailable. Try again shortly.") from None


@router.post("/cities")
def add_city(request: Request, body: CityInput, tasks: BackgroundTasks):
    with request.app.state.db.transaction(immediate=True) as conn:
        added = conn.execute(
            "INSERT OR IGNORE INTO concert_cities(name,latitude,longitude) VALUES(?,?,?)",
            (body.name, body.latitude, body.longitude),
        ).rowcount
        city = dict(
            conn.execute(f"SELECT {CITY} FROM concert_cities WHERE name=?", (body.name,)).fetchone()
        )
    if added:
        try:
            start_refresh(request.app.state, tasks, "incremental", city["city_id"])
        except sqlite3.IntegrityError:
            pass  # The refresh already running picks up new cities before it ends.
    return city


@router.put("/cities/{city_id}")
def resize_city(request: Request, city_id: int, body: CityArea, tasks: BackgroundTasks):
    state = request.app.state
    old = get_city(state.db, city_id)["radius_miles"]
    if body.radius_miles != old:
        with edit(state.db) as conn:
            # A metro has fixed borders, so a chosen distance searches by coordinates.
            conn.execute(
                """UPDATE concert_cities SET radius_miles=?,jambase_metro_id='',
                jambase_since=NULL WHERE city_id=?""",
                (body.radius_miles, city_id),
            )
    if body.radius_miles > old:
        # A smaller area only hides cached shows. A larger one needs new listings.
        try:
            start_refresh(state, tasks, "incremental", city_id)
        except sqlite3.IntegrityError:
            pass
    return cities(request)


@router.delete("/cities/{city_id}")
def delete_city(request: Request, city_id: int):
    with request.app.state.db.transaction(immediate=True) as conn:
        known = [row[0] for row in conn.execute("SELECT city_id FROM concert_cities")]
        if city_id not in known:
            raise HTTPException(404, "City not found")
        if len(known) == 1:
            raise HTTPException(409, "Keep at least one city.")
        conn.execute("DELETE FROM concert_cities WHERE city_id=?", (city_id,))
    return {"deleted": True}


class VenueInput(Body):
    name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    city: str = ""
    calendar_url: str | None = Field(None, max_length=2048)
    feed_id: int | None = None
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        if not normalize_venue(value):
            raise ValueError("Enter a venue name")
        return value

    @field_validator("calendar_url")
    @classmethod
    def calendar(cls, value):
        if not value:
            return None
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("Invalid calendar URL") from None
        if url.scheme not in ("http", "https") or not url.host or url.userinfo:
            raise ValueError("Use an HTTP or HTTPS calendar URL without credentials")
        return value


@router.get("/venues")
def venues(request: Request):
    return service.list_venues(request.app.state.db)


def save_venue(conn, data, venue_id=None):
    if data.feed_id is not None:
        get_feed(conn, data.feed_id)
    values = (
        data.name,
        normalize_venue(data.name),
        json.dumps(data.aliases),
        data.city,
        normalize_text(data.city),
        data.calendar_url,
        data.feed_id,
        int(data.enabled),
    )
    try:
        if venue_id is None:
            venue_id = conn.execute(
                """INSERT INTO concert_favorite_venues
                (name,norm_name,aliases_json,city,norm_city,calendar_url,feed_id,enabled)
                VALUES(?,?,?,?,?,?,?,?)""",
                values,
            ).lastrowid
        else:
            conn.execute(
                """UPDATE concert_favorite_venues SET name=?,norm_name=?,aliases_json=?,
                city=?,norm_city=?,calendar_url=?,feed_id=?,enabled=? WHERE venue_id=?""",
                (*values, venue_id),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Venue already starred") from None
    return dict(data.model_dump(), venue_id=venue_id)


@router.post("/venues")
def add_venue(request: Request, body: VenueInput):
    with request.app.state.db.transaction(immediate=True) as conn:
        return save_venue(conn, body)


@router.put("/venues/{venue_id}")
def update_venue(request: Request, venue_id: int, body: dict):
    with request.app.state.db.transaction(immediate=True) as conn:
        row = conn.execute(
            """SELECT name,aliases_json,city,calendar_url,feed_id,enabled
            FROM concert_favorite_venues WHERE venue_id=?""",
            (venue_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Venue not found")
        data = VenueInput.model_validate({**service.venue_record(row), **body})
        return save_venue(conn, data, venue_id)


@router.delete("/venues/{venue_id}")
def delete_venue(request: Request, venue_id: int):
    with request.app.state.db.transaction(immediate=True) as conn:
        if not conn.execute(
            "DELETE FROM concert_favorite_venues WHERE venue_id=?", (venue_id,)
        ).rowcount:
            raise HTTPException(404, "Venue not found")
    return {"deleted": True}


@router.get("/artists")
def artists(
    request: Request,
    scope: Scope | None = None,
    q: str = "",
    limit: int = Query(100, ge=1, le=5000),
    only_with_concerts: bool = False,
):
    return service.list_concert_artists(request.app.state.db, scope, q, limit, only_with_concerts)


@router.get("/artists/{norm_artist}/tracks")
def artist_tracks_endpoint(
    request: Request,
    norm_artist: str,
    scope: Scope | None = None,
):
    return service.list_artist_tracks(request.app.state.db, norm_artist, scope)


def preferences(conn):
    fields = ",".join(Preferences.model_fields)
    return dict(conn.execute(f"SELECT {fields} FROM concert_settings").fetchone())


@router.get("/settings")
def get_settings(request: Request):
    with request.app.state.db.connect() as conn:
        return preferences(conn)


@router.put("/settings")
def save_settings(request: Request, body: dict):
    with edit(request.app.state.db) as conn:
        old = preferences(conn)
        values = Preferences.model_validate({**old, **body}).model_dump()
        if old["lookahead_days"] != values["lookahead_days"]:
            conn.execute("UPDATE concert_cities SET jambase_since=NULL")
        fields = ",".join(k + "=?" for k in values)
        conn.execute(f"UPDATE concert_settings SET {fields}", tuple(values.values()))
        return values


@router.get("/sources")
def sources(request: Request):
    state = request.app.state
    result = {k: state.secrets.get_masked_summary(k) for k in CONCERT_PROVIDERS}
    with state.db.connect() as conn:
        result["jambase"]["cached"] = bool(
            conn.execute("SELECT 1 FROM concert_events WHERE source='jambase' LIMIT 1").fetchone()
        )
    result["jambase"]["usage"] = usage(state.db)
    return result


def save_key(request, provider, body):
    state = request.app.state
    data = {k: v.get_secret_value().strip() for k, v in body if v}
    if not data.get("api_key" if provider == "jambase" else "client_id"):
        raise HTTPException(422, "Enter credentials.")
    with edit(state.db):
        state.secrets.write(provider, dict(data, saved_at=utcnow()))
    return sources(request)


@router.post("/sources/jambase")
def jambase(request: Request, body: JamKey):
    return save_key(request, "jambase", body)


@router.post("/sources/seatgeek")
def seatgeek(request: Request, body: SeatKey):
    return save_key(request, "seatgeek", body)


@router.delete("/sources/{provider}")
def disconnect(request: Request, provider: Literal["jambase", "seatgeek"]):
    state = request.app.state
    with edit(state.db) as conn:
        state.secrets.delete(provider)
        conn.execute("DELETE FROM concert_events WHERE source=?", (provider,))
        if provider == "jambase":
            conn.execute("UPDATE concert_cities SET jambase_since=NULL")
    return sources(request)


@router.get("/feeds")
def feeds(request: Request):
    return service.feeds(request.app.state.db)


@router.post("/feeds")
def add_feed(request: Request, body: FeedInput):
    db = request.app.state.db
    body.city_id = get_city(db, body.city_id)["city_id"]
    with edit(db) as conn:
        feed_id = conn.execute(
            "INSERT INTO concert_feeds(name,url,format,enabled,city_id) VALUES(?,?,?,?,?)",
            (body.name, body.url, body.format, body.enabled, body.city_id),
        ).lastrowid
    return dict(body.model_dump(), feed_id=feed_id)


def get_feed(conn, feed_id):
    row = conn.execute("SELECT * FROM concert_feeds WHERE feed_id=?", (feed_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Feed not found")
    return dict(row)


@router.put("/feeds/{feed_id}")
def update_feed(request: Request, feed_id: int, body: dict):
    with edit(request.app.state.db) as conn:
        old = get_feed(conn, feed_id)
        data = FeedInput.model_validate({**{k: old[k] for k in FeedInput.model_fields}, **body})
        if (data.url, data.format) != (old["url"], old["format"]):
            conn.execute("DELETE FROM concert_events WHERE feed_id=?", (feed_id,))
            conn.execute(
                """UPDATE concert_feeds SET etag=NULL,last_modified=NULL,
                last_success_at=NULL WHERE feed_id=?""",
                (feed_id,),
            )
        conn.execute(
            "UPDATE concert_feeds SET name=?,url=?,format=?,enabled=? WHERE feed_id=?",
            (data.name, data.url, data.format, data.enabled, feed_id),
        )
        return get_feed(conn, feed_id)


@router.delete("/feeds/{feed_id}")
def delete_feed(request: Request, feed_id: int):
    with edit(request.app.state.db) as conn:
        get_feed(conn, feed_id)
        conn.execute("DELETE FROM concert_feeds WHERE feed_id=?", (feed_id,))
    return {"deleted": True}


@router.post("/feeds/{feed_id}/test")
async def test_feed(request: Request, feed_id: int):
    with request.app.state.db.connect() as conn:
        feed = get_feed(conn, feed_id)
    try:
        async with httpx.AsyncHTTPTransport() as transport:
            config = service.settings(request.app.state.db, feed["city_id"])
            start, end = service.window(config["lookahead_days"])
            batch = await Feed(transport, feed).fetch(config, start, end, True)
            return {"events": len(batch.events)}
    except Exception:
        raise HTTPException(422, "Could not read events from this public feed.") from None


def background(db, store, mode, run_id, city_ids):
    asyncio.run(service.run_concert_refresh(db, store, mode, run_id=run_id, city_ids=city_ids))


def start_refresh(state, tasks, mode, city_id=None):
    run_id = service.begin(state.db, mode)
    city_ids = [city_id] if city_id else None
    tasks.add_task(background, state.db, state.secrets, mode, run_id, city_ids)
    return run_id


@router.post("/refresh", status_code=202)
def refresh(request: Request, body: Refresh, tasks: BackgroundTasks):
    state = request.app.state
    get_city(state.db, body.city_id)
    try:
        run_id = start_refresh(state, tasks, body.mode, body.city_id)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Concert refresh already running.") from None
    return {"run_id": run_id, "status": "running"}


@router.get("/refresh/status")
def refresh_status(request: Request):
    return service.status(request.app.state.db)


@router.get("/ignores")
def ignores(request: Request):
    with request.app.state.db.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM concert_artist_ignores")]


@router.post("/ignores")
def ignore(request: Request, body: Ignore | list[Ignore]):
    with request.app.state.db.transaction() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO concert_artist_ignores VALUES(?,?,?)",
            [
                (v.norm_artist, v.source, v.source_artist_key)
                for v in (body if isinstance(body, list) else [body])
            ],
        )
    return ignores(request)


@router.delete("/ignores")
def restore(request: Request, body: Ignore):
    with request.app.state.db.transaction() as conn:
        conn.execute(
            """DELETE FROM concert_artist_ignores WHERE norm_artist=?
            AND source=? AND source_artist_key=?""",
            (body.norm_artist, body.source, body.source_artist_key),
        )
    return ignores(request)
