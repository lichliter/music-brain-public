"""Common cache representation. Sources return complete batches or raise."""

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from music_brain.matching.normalize import normalize_text

PT = ZoneInfo("America/Los_Angeles")


@dataclass
class Batch:
    events: list[dict]
    replace: bool = True
    etag: str | None = None
    last_modified: str | None = None
    deleted_ids: list[str] = field(default_factory=list)


class ConcertSource(Protocol):
    name: str

    async def fetch(self, settings: dict, start: str, end: str, full: bool) -> Batch: ...


class SourceError(Exception):
    """Only fixed public messages, never URLs or provider response text."""


def items(value):
    return value if isinstance(value, list) else [value] if value else []


def number(value):
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def link(value, base=""):
    if isinstance(value, dict):
        value = value.get("url")
    url = urljoin(base, str(value).strip()) if value else ""
    parts = urlsplit(url)
    return (
        url if parts.scheme in {"http", "https"} and parts.hostname and not parts.username else ""
    )


def event(
    title,
    start,
    venue="",
    *,
    identifier=None,
    artists=None,
    url="",
    offers=None,
    base="",
    city="",
    region="",
    country="",
    timezone="",
    lat=None,
    lon=None,
    status="",
    **extra,
):
    if not title or not start:
        raise SourceError("Missing title or date")
    dt = datetime.fromisoformat(start)
    if dt.tzinfo and timezone:
        dt = dt.astimezone(ZoneInfo(timezone))
    performers = []
    for a in items(artists):
        if isinstance(a, str):
            a = {"name": a}
        if not a.get("name"):
            continue
        if not isinstance(a["name"], str):
            raise SourceError("Invalid performer name")
        key = a.get("identifier") or a.get("id") or normalize_text(a["name"])
        performers.append(
            dict(
                name=a["name"],
                key=str(key),
                headliner=bool(a.get("x-isHeadliner", a.get("primary"))),
                external_ids=a.get("x-externalIdentifiers"),
                slug=a.get("slug"),
                type=a.get("@type") or a.get("type"),
                image=link(a.get("image")),
            )
        )
    if not performers:
        # Text feeds often have only "Artist at Venue" as their summary.
        # Collapse whitespace before splitting to avoid quadratic regex scans.
        credit = re.split(r" (?:at|@) ", " ".join(title.split()), maxsplit=1, flags=re.I)[0]
        for name in re.split(r"\s+(?:[-–—]|with|w/)\s+|, |: ", credit, flags=re.I):
            performers.append(dict(name=name, key=normalize_text(name)))
    links = []
    for offer in items(offers):
        href = link(offer.get("url"), base)
        if href:
            links.append(
                dict(
                    url=href,
                    primary=offer.get("category") == "ticketingLinkPrimary",
                    name=str(
                        offer.get("name") or (offer.get("seller") or {}).get("name") or "Tickets"
                    ),
                )
            )
    if href := link(url, base):
        links.append(dict(url=href, primary=False, name="Event details"))
    prices = [n for offer in items(offers) if (n := number(offer.get("price"))) is not None]
    if prices:
        extra.update(price_min=min(prices), price_max=max(prices))
    uid = identifier or hashlib.sha256(f"{title}|{start}|{venue}".encode()).hexdigest()
    return dict(
        source_event_id=str(uid),
        title=title,
        start_date=dt.date().isoformat(),
        start=start,
        venue=venue,
        city=city,
        region=region,
        country=country,
        timezone=timezone,
        latitude=number(lat),
        longitude=number(lon),
        performers=performers,
        status=status or "",
        ticket_links=links,
        **extra,
    )


def schema_event(data, base=""):
    place = next(iter(items(data.get("location"))), {})
    if isinstance(place, str):
        place = {"name": place}
    address = place.get("address") or {}
    if isinstance(address, str):
        address = {"addressLocality": address}
    city = address.get("addressLocality")
    if not str(city or "").strip():
        parts = str(address.get("streetAddress") or "").rsplit(",", 2)
        if len(parts) == 3 and re.match(r"[A-Z]{2}\b", parts[-1].strip()):
            city = parts[-2].strip()
    region = address.get("addressRegion")
    country = address.get("addressCountry")
    geo = place.get("geo") or {}
    return event(
        data.get("name"),
        data.get("startDate"),
        place.get("name", ""),
        identifier=data.get("identifier") or data.get("@id"),
        artists=data.get("performer"),
        url=data.get("url"),
        base=base,
        offers=data.get("offers"),
        city=city,
        region=region.get("alternateName") or region.get("name")
        if isinstance(region, dict)
        else region,
        country=country.get("identifier") if isinstance(country, dict) else country,
        timezone=place.get("x-timezone") or address.get("x-timezone"),
        lat=geo.get("latitude"),
        lon=geo.get("longitude"),
        status=data.get("eventStatus"),
        image=link(next(iter(items(data.get("image"))), None), base),
        kind=data.get("@type"),
        end=data.get("endDate"),
        modified=data.get("dateModified"),
    )
