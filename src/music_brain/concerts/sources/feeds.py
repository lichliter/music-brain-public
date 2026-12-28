"""Public venue feeds. Pin each connection to an approved address, including redirects."""

import asyncio
import html
import io
import ipaddress
import json
import re
import socket
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from xml.etree import ElementTree
from zoneinfo import ZoneInfoNotFoundError

import httpx

from .base import PT, Batch, SourceError, event, schema_event

MAX_EVENTS = 3000
MAX_TRIBE_PAGES = 10
TRIBE_PATH = "/wp-json/tribe/events/v1/events"
MAX_ELEMENTS = 50000
MAX_SCRIPTS = 500
MAX_DEPTH = 48
MAX_BODY = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024


async def pinned(url):
    parsed = httpx.URL(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.host
        or parsed.userinfo
        or "%" in parsed.host
    ):
        raise SourceError("Only public HTTP(S) feeds are supported")
    addresses = await asyncio.get_running_loop().getaddrinfo(
        parsed.raw_host.decode(), parsed.port or 443, type=socket.SOCK_STREAM
    )
    for *_, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (
            not ip.is_global
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or getattr(ip, "is_site_local", False)
        ):
            raise SourceError("Feed address is not public")
    return parsed.copy_with(host=addresses[0][-1][0])


def check_scope(scope, url):
    if (url.scheme, url.netloc, url.raw_path.split(b"?")[0].rstrip(b"/")) != (
        scope.scheme,
        scope.netloc,
        scope.raw_path.split(b"?")[0].rstrip(b"/"),
    ):
        raise SourceError("Invalid pagination URL")


async def read_page(transport, url, remaining, feed=None, scope=None):
    for _hop in range(6):
        if len(str(url)) > 4096:
            raise SourceError("Feed URL too long")
        if scope is not None:
            check_scope(scope, url)
        target = await pinned(url)
        headers = {
            "Host": url.netloc.decode(),
            "Accept-Encoding": "identity",
            "User-Agent": "MusicBrain/1.0",
            "Connection": "close",
        }
        if feed:
            if feed.get("etag"):
                headers["If-None-Match"] = feed["etag"]
            if feed.get("last_modified"):
                headers["If-Modified-Since"] = feed["last_modified"]
        # No environment proxies, implicit cookies, redirects, or second DNS lookup.
        request = httpx.Request(
            "GET",
            target,
            headers=headers,
            extensions={
                "sni_hostname": url.raw_host.decode(),
                "timeout": httpx.Timeout(10).as_dict(),
            },
        )
        response = await transport.handle_async_request(request)
        try:
            if response.has_redirect_location:
                url = url.join(response.headers["location"])
                continue
            if response.status_code == 304 and feed:
                return None
            if response.status_code != 200:
                raise SourceError("Feed request failed")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise SourceError("Unsupported feed encoding")
            body = bytearray()
            async for chunk in response.stream:
                if len(body) + len(chunk) > MAX_BODY:
                    raise SourceError("Feed exceeds 5 MiB")
                if len(body) + len(chunk) > remaining:
                    raise SourceError("Combined feed pages too large")
                body.extend(chunk)
            return url, body, response.headers
        finally:
            await response.aclose()
    raise SourceError("Too many redirects")


class LimitedHTML(HTMLParser):
    elements = 0

    def handle_starttag(self, tag, attrs):
        self.elements += 1
        if self.elements > MAX_ELEMENTS:
            raise SourceError("Too many HTML elements")


class Scripts(LimitedHTML):
    def __init__(self):
        super().__init__()
        self.active = False
        self.blocks = []
        self.scripts = 0
        self._buf = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        mime = (dict(attrs).get("type") or "").partition(";")[0].strip().lower()
        self.active = tag == "script" and mime == "application/ld+json"

        if self.active:
            self.scripts += 1
            if self.scripts > MAX_SCRIPTS:
                raise SourceError("Too many JSON-LD scripts")

    def handle_data(self, data):
        if self.active:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            self.blocks.append("".join(self._buf))
            self._buf.clear()
            self.active = False


def check_json_budget(obj, budget=None, depth=0):
    if budget is None:
        budget = [MAX_ELEMENTS]
    if depth > MAX_DEPTH:
        raise SourceError("JSON-LD nesting too deep")
    budget[0] -= 1
    if budget[0] < 0:
        raise SourceError("Too many JSON nodes")
    if isinstance(obj, list):
        for child in obj:
            check_json_budget(child, budget, depth + 1)
    elif isinstance(obj, dict):
        for child in obj.values():
            check_json_budget(child, budget, depth + 1)


def nodes(obj, depth=0, budget=None):
    if budget is None:
        budget = [MAX_ELEMENTS]
    if depth > MAX_DEPTH:
        raise SourceError("JSON-LD nesting too deep")
    budget[0] -= 1
    if budget[0] < 0:
        raise SourceError("Too many JSON nodes")
    if isinstance(obj, list):
        for child in obj:
            yield from nodes(child, depth + 1, budget)
    elif isinstance(obj, dict):
        types = obj.get("@type", [])
        if isinstance(types, str):
            types = [types]
        if isinstance(types, list) and any(
            t in ("MusicEvent", "Event", "Concert", "Festival") for t in types
        ):
            yield obj
        for child in obj.values():
            yield from nodes(child, depth + 1, budget)


def ical(text, base):
    row = None
    if text.count("\n") > MAX_ELEMENTS or text.count("\r") > MAX_ELEMENTS:
        raise SourceError("Too many calendar lines")
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        field, _, value = line.partition(":")
        key = field.split(";")[0].upper()
        if line == "BEGIN:VEVENT":
            row = {}
        elif line == "END:VEVENT" and row is not None:
            raw_start = row["DTSTART"].strip()
            start = datetime.fromisoformat(raw_start)
            start_text = start.isoformat() if "T" in raw_start.upper() else start.date().isoformat()
            yield event(
                row["SUMMARY"],
                start_text,
                row.get("LOCATION", ""),
                identifier=row.get("UID"),
                base=base,
                url=row.get("URL"),
                timezone=row.get("TZID", PT.key),
                description=row.get("DESCRIPTION"),
                status=row.get("STATUS"),
            )
            row = None
        elif row is not None:
            if key == "DTSTART" and "TZID=" in field:
                row["TZID"] = field.split("TZID=")[1].split(";")[0].strip('"')
            row[key] = re.sub(
                r"\\([nN,;\\])", lambda m: "\n" if m[1].lower() == "n" else m[1], value
            )


def tag(node):
    return node.tag.split("}")[-1].lower()


def rss(text, base):
    if "<!DOCTYPE" in text.upper():
        raise SourceError("Unsupported XML declaration")
    parser = ElementTree.iterparse(io.StringIO(text), events=("start",))
    for count, _ in enumerate(parser, 1):
        if count > MAX_ELEMENTS:
            raise SourceError("Too many XML elements")
    root = parser.root
    if tag(root) not in {"rss", "feed", "rdf"}:
        raise SourceError("Invalid RSS or Atom feed")
    for node in root.iter():
        if tag(node) not in {"entry", "item"}:
            continue
        row = {tag(x): x.attrib.get("href") or (x.text or "").strip() for x in node}
        start = next(
            (row[k] for k in ("startdate", "start", "dtstart", "eventdate") if row.get(k)),
            None,
        )
        if not start:
            continue
        try:
            dt = datetime.fromisoformat(start)
            has_clock = "T" in start.upper() or ":" in start
        except ValueError:
            dt = parsedate_to_datetime(start)
            has_clock = ":" in start
        title = row["title"]
        venue = re.split(r" (?:at|@) ", " ".join(title.split()), flags=re.I)
        yield event(
            title,
            dt.isoformat() if has_clock else dt.date().isoformat(),
            row.get("location") or row.get("venue") or (venue[-1] if len(venue) > 1 else ""),
            timezone=PT.key,
            base=base,
            url=row.get("link"),
            identifier=row.get("guid") or row.get("id"),
            artists=row.get("performer") or row.get("artist"),
        )


def bounded(rows):
    events = []
    for row in rows:
        if len(events) >= MAX_EVENTS:
            raise SourceError("Too many feed events")
        events.append(row)
    return events


@dataclass
class Page:
    rows: list[dict] = field(default_factory=list)
    weeks: dict[int, str] = field(default_factory=dict)
    first_day: date | None = None
    last_day: date | None = None
    tribe: dict | None = None
    discover_tribe: bool = False


CLOCK = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])m\b", re.I)


def show_start(day, text, doors=False):
    clock = CLOCK.search(text)
    if not clock:
        return day
    if doors:
        tail = text[clock.end() :].lstrip()
        if tail.startswith("/"):
            clock = CLOCK.match(tail[1:].lstrip()) or clock
    hour = int(clock[1]) % 12 + (12 if clock[3].lower() == "p" else 0)
    return f"{day}T{hour:02}:{clock[2] or '00'}:00"


_PRICE_EXPR = re.compile(
    r"\$\s*(\d{1,7}(?:\.\d{1,2})?)(?:\s*[-–—/]\s*\$?\s*(\d{1,7}(?:\.\d{1,2})?))?"
)


def prices(text):
    values = []
    for a, b in _PRICE_EXPR.findall(text):
        values.append(float(a))
        if b:
            values.append(float(b))
    if values:
        return dict(price_min=min(values), price_max=max(values))
    return {}


def tribe_event(row, base):
    place = row.get("venue") or {}
    extra = {}
    if isinstance(row.get("end_date"), str) and row["end_date"].strip():
        extra["end"] = row["end_date"].strip().replace(" ", "T", 1)
    return event(
        html.unescape(row["title"]),
        row["start_date"].replace(" ", "T", 1),
        html.unescape(place.get("venue") or ""),
        city=place.get("city"),
        region=place.get("state"),
        country=place.get("country"),
        lat=place.get("geo_lat"),
        lon=place.get("geo_lng"),
        timezone=row.get("timezone") or PT.key,
        identifier=row.get("id"),
        url=row.get("url"),
        base=base,
        **prices(html.unescape(row.get("cost") or "")),
        **extra,
    )


def structured(blocks, base):
    budget = [MAX_ELEMENTS]
    for block in blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for row in nodes(data, budget=budget):
            try:
                yield schema_event(row, base)
            except (
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
                SourceError,
                ZoneInfoNotFoundError,
            ):
                # A broken listing must not hide valid events in adjacent scripts.
                continue


def parse_page(text, fmt, base, today):
    try:
        return _parse_page(text, fmt, base, today)
    except RecursionError:
        raise SourceError("JSON-LD nesting too deep") from None


def _parse_page(text, fmt, base, today):
    raw_json = text.lstrip().startswith(("[", "{"))
    if fmt == "wp_tribe" and not raw_json:
        return Page(discover_tribe=True)
    if fmt == "auto" and not raw_json:
        if "BEGIN:VCALENDAR" in text or "BEGIN:VEVENT" in text:
            fmt = "ical"
        elif re.search(r"<(?:rss|feed|rdf:RDF)\b", text, re.I):
            fmt = "rss"
    if fmt == "ical":
        if (
            "END:VCALENDAR" not in text
            or "BEGIN:VCALENDAR" not in text
            or text.count("BEGIN:VEVENT") != text.count("END:VEVENT")
        ):
            raise SourceError("Incomplete calendar")
        return Page(bounded(ical(text, base)))
    if fmt == "rss":
        return Page(bounded(rss(text, base)))
    if raw_json:
        data = json.loads(text)
        check_json_budget(data)
        if (
            fmt in ("auto", "wp_tribe")
            and isinstance(data, dict)
            and isinstance(data.get("events"), list)
            and (
                fmt == "wp_tribe"
                or "rest_url" in data
                or "total_pages" in data
                or any(
                    isinstance(x, dict) and "start_date" in x and "venue" in x
                    for x in data["events"]
                )
            )
        ):
            return Page(bounded(tribe_event(row, base) for row in data["events"]), tribe=data)
        events = bounded(schema_event(row, base) for row in nodes(data))
    else:
        parser = Scripts()
        parser.feed(text)
        parser.close()
        events = bounded(structured(parser.blocks, base))
        if not events and fmt == "auto" and "wp-json" in text:
            return Page(discover_tribe=True)
    if not events:
        raise SourceError("No structured events found")
    return Page(events)


def tribe_url(url, start, end):
    params = {"per_page": 50}
    if start:
        params["start_date"] = start
    if end:
        params["end_date"] = end + " 23:59:59"
    return url.copy_merge_params(params)


async def download(transport, feed, full, start=None, end=None):
    today = date.fromisoformat(start) if start else datetime.now(PT).date()
    url = httpx.URL(feed["url"])
    fmt = feed.get("format", "auto")
    if url.path.rstrip("/").endswith(TRIBE_PATH):
        url = tribe_url(url, start, end)

    remaining = MAX_TOTAL_BYTES

    async def load(target, kind, scope=None, validators=None):
        nonlocal remaining
        result = await read_page(transport, target, remaining, validators, scope)
        if result is None:
            return None
        final, body, headers = result
        remaining -= len(body)
        page = await asyncio.to_thread(
            parse_page, body.decode("utf-8-sig"), kind, str(final), today
        )
        if scope and kind == "wp_tribe" and page.tribe is None:
            raise SourceError("Invalid WordPress events feed")
        return final, page, headers

    async with asyncio.timeout(35):
        first = await load(url, fmt, validators=None if full else feed)
        if first is None:
            return Batch([], False)
        url, page, headers = first
        if page.discover_tribe:
            url = tribe_url(url.join(TRIBE_PATH), start, end)
            url, page, _ = await load(url, "wp_tribe", scope=url)

        rows = page.rows
        paginated = page.tribe is not None
        if page.tribe is not None:
            current = url
            seen_pages = {str(current)}
            pages_read = 1
            while True:
                total_pages = int(page.tribe.get("total_pages") or 1)
                if nxt := page.tribe.get("next_rest_url"):
                    candidate = tribe_url(current.join(nxt), start, end)
                elif pages_read < total_pages:
                    candidate = url.copy_set_param("page", pages_read + 1)
                else:
                    break
                if pages_read >= MAX_TRIBE_PAGES:
                    raise SourceError("Too many feed pages")
                if str(candidate) in seen_pages:
                    raise SourceError("Cyclic pagination URL")
                seen_pages.add(str(candidate))
                current, page, _ = await load(candidate, "wp_tribe", scope=url)
                pages_read += 1
                rows.extend(page.rows)
                if len(rows) > MAX_EVENTS:
                    raise SourceError("Too many feed events")
        if paginated:
            # Index validators cannot establish freshness for linked pages or a moving window.
            headers = {}
            rows = [
                r
                for r in rows
                if (not start or r["start_date"] >= start) and (not end or r["start_date"] <= end)
            ]
        for row in rows:
            if not (row["venue"] or "").strip():
                row["venue"] = feed["name"]
        return Batch(rows, True, headers.get("etag"), headers.get("last-modified"))


class Feed:
    def __init__(self, transport, feed):
        self.feed, self.transport = feed, transport
        self.name = f"feed:{feed['feed_id']}"

    async def fetch(self, settings, start, end, full):
        return await download(self.transport, self.feed, full, start, end)
