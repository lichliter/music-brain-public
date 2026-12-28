import asyncio
from datetime import UTC, datetime, time
from email.utils import parsedate_to_datetime

import httpx

from .base import PT, Batch, SourceError, event, link, number


class CredentialsTransport(httpx.AsyncBaseTransport):
    """Inject query credentials below HTTPX's request logger."""

    def __init__(self, credentials, transport):
        self.credentials = credentials
        self.transport = transport

    async def handle_async_request(self, request):
        url = request.url.copy_merge_params(self.credentials)
        return await self.transport.handle_async_request(
            httpx.Request("GET", url, headers=request.headers, extensions=request.extensions)
        )


def parse(row):
    venue = row.get("venue") or {}
    geo = venue.get("location") or {}
    stats = row.get("stats") or {}
    artists = row.get("performers") or []
    return event(
        row.get("title") or row.get("short_title"),
        row["datetime_local"],
        venue.get("name"),
        identifier=row["id"],
        url=row.get("url"),
        city=venue.get("city"),
        region=venue.get("state"),
        country=venue.get("country"),
        timezone=venue.get("timezone"),
        lat=geo.get("lat"),
        lon=geo.get("lon"),
        artists=artists,
        status=row.get("status"),
        datetime_utc=row.get("datetime_utc"),
        image=next((link(a["image"]) for a in artists if a.get("image")), None),
        price_min=number(stats.get("lowest_price")),
        price_max=number(stats.get("highest_price")),
        price_average=number(stats.get("average_price")),
    )


def boundary(day, clock):
    local = datetime.combine(datetime.fromisoformat(day), clock, PT)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def retry_seconds(value):
    try:
        return float(value)
    except ValueError:
        return (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()


class SeatGeek:
    name = "seatgeek"

    def __init__(self, transport, client_id, client_secret=None):
        credentials = {"client_id": client_id}
        if client_secret:
            credentials["client_secret"] = client_secret
        self.transport = CredentialsTransport(credentials, transport)

    async def fetch(self, settings, start, end, full):
        params = {
            "taxonomies.name": "concert",
            "lat": settings["latitude"],
            "lon": settings["longitude"],
            "range": f"{settings['radius_miles']}mi",
            "datetime_utc.gte": boundary(start, time.min),
            "datetime_utc.lte": boundary(end, time.max),
            "per_page": 100,
        }
        events = []
        async with httpx.AsyncClient(transport=self.transport, timeout=20) as client:
            for page in range(1, 501):
                if page > 1:
                    await asyncio.sleep(0.65)
                for attempt in range(3):
                    response = await client.get(
                        "https://api.seatgeek.com/2/events", params=dict(params, page=page)
                    )
                    if response.status_code != 429:
                        break
                    delay = retry_seconds(response.headers.get("Retry-After", "60"))
                    if delay > 120 or attempt == 2:
                        raise SourceError("SeatGeek rate limited")
                    await asyncio.sleep(max(0.65, delay))
                response.raise_for_status()
                data = response.json()
                rows = data["events"]
                if not isinstance(rows, list):
                    raise SourceError("Invalid SeatGeek response")
                events.extend(parse(row) for row in rows)
                total = data.get("meta", {}).get("total")
                complete = len(events) >= total if total is not None else len(rows) < 100
                if complete:
                    return Batch(events)
                if not rows:
                    break
        raise SourceError("Incomplete SeatGeek results")
