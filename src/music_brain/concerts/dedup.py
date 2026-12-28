import math
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from music_brain.matching.normalize import normalize_text


def distance(a, b):
    coords = [o.get(k) for o in (a, b) for k in ("latitude", "longitude")]
    if None in coords:
        return None
    lat, lon, x, y = map(math.radians, coords)
    h = math.sin((x - lat) / 2) ** 2 + math.cos(lat) * math.cos(x) * math.sin((y - lon) / 2) ** 2
    return 7917.6 * math.asin(math.sqrt(min(1, h)))


def normalize_venue(value):
    return normalize_text((value or "").replace("’", "").replace("'", "")).removeprefix("the ")


def similar(a, b):
    x, y = normalize_text(a).removeprefix("the "), normalize_text(b).removeprefix("the ")
    if not x or not y:
        return False
    if x == y:
        return True
    # Cheap upper bound on the ratio, before building a sequence matcher.
    if 2 * min(len(x), len(y)) < 0.86 * (len(x) + len(y)):
        return False
    return SequenceMatcher(None, x[:200], y[:200]).ratio() >= 0.86


def show_time(row):
    raw = str(row.get("start") or "").strip()
    if "T" not in raw and " " not in raw:
        return None
    start = datetime.fromisoformat(raw)
    if start.tzinfo and row.get("timezone"):
        start = start.astimezone(ZoneInfo(row["timezone"]))
    return start.hour * 3600 + start.minute * 60 + start.second


def _performer_keys(performers):
    keys = set()
    for item in performers:
        norm = normalize_text(item["name"])
        if not norm:
            continue
        keys.add(norm)
        squashed = norm.replace(" ", "")
        if len(squashed) >= 5:
            keys.add(squashed)
    return keys


def _venue_match(a_venue, b_venue):
    va, vb = normalize_venue(a_venue), normalize_venue(b_venue)
    if not va or not vb:
        return False
    if similar(va, vb):
        return True
    shorter, longer = (va, vb) if len(va) <= len(vb) else (vb, va)
    return len(shorter) >= 5 and f" {shorter} " in f" {longer} "


def same(a, b):
    # Check every member so a date-only listing cannot bridge two distinct sets.
    city, clock = a["_city"], a["_clock"]
    nearby = False
    for member in b["_members"]:
        if city and member["_city"] and city != member["_city"]:
            return False
        if (
            clock is not None
            and member["_clock"] is not None
            and abs(clock - member["_clock"]) > 3600
        ):
            return False
        miles = distance(a, member)
        if miles is not None:
            if miles > 0.5:
                return False
            nearby = True
    same_artist = bool(a["_names"] & b["_names"])
    if not same_artist and not similar(a["title"], b["title"]):
        return False
    if nearby or any(_venue_match(a["venue"], v) for v in b["_venues"]):
        return True
    # Same confirmed performer in the same confirmed city at a compatible show time
    # (without conflicting venue coordinates) handles nicknames like "The Old Mill"
    # vs "Orchard Glassworks".
    return same_artist and bool(city) and any(member["_city"] == city for member in b["_members"])


def merge(rows, include_unmatched=True):
    # Match first, then enrich those groups with other listings. The usual
    # library view never needs pairwise comparisons between unmatched shows.
    if not include_unmatched:
        rows.sort(key=lambda row: not row["matches"])
    days = defaultdict(list)
    for row in rows:
        row["_city"] = normalize_text(row["city"] or "")
        row["_clock"] = show_time(row)
        row["_names"] = _performer_keys(row["performers"])
        groups = days[row["start_date"]]
        for group in groups:
            if row["source"] not in group["sources"] and same(row, group):
                group["_members"].append(row)
                if row.get("feed_id") is not None:
                    group["feed_ids"].append(row["feed_id"])
                group["_venues"].add(normalize_venue(row["venue"]))
                group["sources"].append(row["source"])
                group["performers"].extend(
                    a for a in row["performers"] if normalize_text(a["name"]) not in group["_names"]
                )
                group["_names"].update(row["_names"])
                group["ticket_links"].extend(row["ticket_links"])
                group["matches"].extend(row["matches"])
                for k in ("city", "venue", "latitude", "longitude", "distance_miles", "image"):
                    if group.get(k) in (None, ""):
                        group[k] = row.get(k)
                for k, fn in (("price_min", min), ("price_max", max)):
                    group[k] = fn(
                        (r[k] for r in (group, row) if r.get(k) is not None), default=None
                    )
                break
        else:
            if not include_unmatched and not row["matches"]:
                continue
            row["feed_ids"] = [] if row.get("feed_id") is None else [row["feed_id"]]
            row["_venues"] = {normalize_venue(row["venue"])}
            row["sources"] = [row["source"]]
            row["_members"] = [
                {key: row.get(key) for key in ("_city", "_clock", "latitude", "longitude")}
            ]
            groups.append(row)
    for groups in days.values():
        for group in groups:
            del group["_names"], group["_members"], group["_clock"], group["_city"]
            links = {}
            for item in sorted(group["ticket_links"], key=lambda a: not a["primary"]):
                links.setdefault(item["url"], item)
            group["ticket_links"] = list(links.values())
            artists = {}
            for artist, key in group.pop("matches"):
                a = artists.setdefault(artist["norm_artist"], dict(artist, keys=[]))
                a["keys"].append(key)
            group["matched_artists"] = sorted(
                artists.values(), key=lambda a: -a["active_track_count"]
            )
            group["track_count"] = sum(a["active_track_count"] for a in artists.values())
            yield group
