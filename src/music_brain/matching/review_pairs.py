"""Read-only review of pinned upload pairs. The packet contains no executable actions."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path

from music_brain.ingest.artwork import provider_url
from music_brain.ingest.models import valid_library_song_id
from music_brain.matching.apple_cloud_labels import (
    _CATALOG,
    _LIBRARY,
    _has_conflict,
    _identity_fields,
)
from music_brain.matching.uploads import APPLE_UPLOAD_STATUSES
from music_brain.matching.ytm_upload_inventory import _load

_LIMIT = 2 * 1024 * 1024
_MAX_ITEMS = 1000
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_FIELDS = {
    "ytm_id",
    "apple_id",
    "optional",
    "context",
    "reference",
    "inventory",
    "covers",
}
_METADATA = {"title", "artist", "album", "duration_ms"}
_APPLE_IDS = _CATALOG | _LIBRARY
_YTM_IDS = {"id", "catalogid", "physicalcatalogid", "videoid"}
_PUBLIC_SONG = re.compile(
    r"https://music\.apple\.com/[a-z]{2}/"
    r"(?:song/(?:[\w-]+/)?[1-9][0-9]{0,31}|album/(?:[\w-]+/)?[1-9][0-9]{0,31}\?i=[1-9][0-9]{0,31})",
    re.ASCII,
)
_UNSAFE_TEXT = re.compile(
    r"\bi\.[a-z0-9_-]+\b|://|\bfile:|\\|(?:^|\s)(?:~/|/\w)|FEmusic_library_privately_owned_",
    re.I,
)


def _require(valid):
    if not valid:
        raise ValueError("Invalid or ambiguous review pair.")


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _read(data_dir):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        parent = None
        for part in (data_dir / "review-questions").parts:
            parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        before = os.stat("pairs.json", dir_fd=parent, follow_symlinks=False)
        directory = os.fstat(parent)
        _require(directory.st_uid == os.geteuid() and stat.S_IMODE(directory.st_mode) == 0o700)
        _require(stat.S_ISREG(before.st_mode))
        stream = stack.enter_context(os.fdopen(os.open("pairs.json", flags, dir_fd=parent), "rb"))
        info = os.fstat(stream.fileno())
        _require(
            os.path.samestat(info, before)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) in (0o400, 0o600)
            and 0 < info.st_size <= _LIMIT
        )
        data = stream.read(_LIMIT + 1)
        _require(len(data) == info.st_size)
    doc = _load(data.decode("utf-8"))
    _require(
        isinstance(doc, dict)
        and doc.keys() == {"version", "items"}
        and type(doc["version"]) is int
        and doc["version"] == 1
        and isinstance(doc["items"], list)
        and len(doc["items"]) <= _MAX_ITEMS
    )
    return doc["items"]


def _key(item):
    _require(isinstance(item, dict))
    ids = (item.get("ytm_id"), item.get("apple_id"))
    for key in ids:
        _require(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", key))
    return ids


def _text(value, video):
    _require(isinstance(value, str) and len(value) <= 1024)
    _require(all(c.isprintable() or c in "\u00a0\u202f" for c in value))
    _require(not _UNSAFE_TEXT.search(value) and (len(video) < 8 or video not in value))
    return value


def _metadata(data, video):
    result = {key: _text(data[key], video) for key in ("title", "artist", "album")}
    duration = data["duration_ms"]
    _require(result["title"].strip())
    _require(duration is None or (type(duration) is int and 0 < duration <= 86_400_000))
    return dict(result, duration_ms=duration)


def _reference(data, video):
    _require(isinstance(data, dict) and data.keys() == _METADATA | {"artwork_url", "url"})
    url = data["url"]
    _require(isinstance(url, str) and len(url) <= 1024 and _PUBLIC_SONG.fullmatch(url))
    _require(video not in url)
    _require(data["artwork_url"] is None)
    return dict(
        _metadata(data, video),
        provider="apple",
        label="Apple catalog reference",
        artwork_url=None,
        url=url,
    )


def _claims(row):
    # Historical raw ids can veto a copy, never establish one. Preserve duplicate keys.
    fields = _APPLE_IDS if row["provider"] == "apple" else _YTM_IDS
    ids = {row["catalog_id"], row["library_item_id"]}
    for key, value in _identity_fields(row["raw_json"]):
        if key in fields and isinstance(value, str):
            ids.add(value)
    return {value.strip() for value in ids if isinstance(value, str) and value.strip()}


class _Catalog:
    """Read each binding once for the entire packet, including inactive reservations."""

    def __init__(self, conn, keys):
        wanted = {("ytm", y) for y, _ in keys} | {("apple", a) for _, a in keys}
        self.rows = {}
        self.counts = Counter()
        self.slots = defaultdict(list)
        self.groups = {}
        self.members = defaultdict(list)
        self.fallbacks = defaultdict(list)
        # Share the caller's snapshot. Standalone reads also need the same snapshot
        # for physical copies, recording groups and fallback assignments.
        if conn.in_transaction:
            self._read(conn, wanted)
        else:
            conn.execute("BEGIN")
            try:
                self._read(conn, wanted)
            finally:
                conn.execute("ROLLBACK")

    def _read(self, conn, wanted):
        cur = conn.cursor()
        cur.row_factory = sqlite3.Row
        for row in cur.execute("""
            SELECT b.id, b.canonical_id, b.provider, b.catalog_id, b.library_item_id,
                   b.status, b.match_tier, b.raw_json, t.source_type, t.isrc,
                   t.canonical_id AS owner
            FROM track_provider_bindings b LEFT JOIN tracks t USING (canonical_id)
            ORDER BY b.id
        """):
            provider, catalog = row["provider"], row["catalog_id"]
            self.slots[row["canonical_id"]].append(row[:7])
            if provider == "spotify":
                continue
            ids = _claims(row)
            self.counts.update((provider, key) for key in ids)
            if (provider, catalog) in wanted:
                self.rows[provider, catalog] = (row, ids)
        for cid, group, rank, revision in cur.execute("""
            SELECT canonical_id, group_id, fallback_rank, revision
            FROM recording_group_members LEFT JOIN recording_groups USING (group_id)
            ORDER BY canonical_id
        """):
            self.groups[cid] = (group, revision)
            self.members[group].append((cid, rank))
        for cid, provider, via in cur.execute("""
            SELECT canonical_id, provider, via_canonical_id FROM track_provider_fallbacks
            ORDER BY canonical_id, provider
        """):
            self.fallbacks[cid].append((provider, via))

    def copy(self, provider, catalog, video):
        _require((provider, catalog) in self.rows)
        row, ids = self.rows[provider, catalog]
        cid, handle = row["owner"], row["library_item_id"]
        _require(cid and row["status"] == "active" and row["source_type"] != "local")
        _require(ids <= {catalog, handle} and self.counts[provider, catalog] == 1)
        if provider == "apple" and handle:
            _require(self.counts[provider, handle] == 1)
        raw = _load(row["raw_json"]) if row["raw_json"] is not None else {}
        _require(isinstance(raw, dict) and raw.get("provider", provider) == provider)
        _require(raw.get("catalog_id", catalog) == catalog)
        _require(raw.get("library_item_id") in (None, handle))
        _require(not raw.get("is_local") and not _has_conflict(raw, sparse=False))
        if provider == "ytm":
            _require(raw.get("source_type") == "upload")
            _require(raw.get("videoId", catalog) == raw.get("video_id", catalog) == catalog)
            label, url = "YouTube Music upload", None
        else:
            _require(not valid_library_song_id(catalog) or handle in (None, catalog))
            cloud = raw.get("apple_cloud_status")
            label = "Apple library"
            if cloud in APPLE_UPLOAD_STATUSES:
                label += f" · {cloud}"
            url = provider_url("apple", catalog)
        # Both copies must stand on their own, even if they already share one owner.
        data = {k: raw.get(k) for k in _METADATA}
        for key in ("artist", "album"):
            if data[key] is None:
                data[key] = ""
        track = dict(
            _metadata(data, video), provider=provider, label=label, url=url, artwork_url=None
        )
        group, revision = self.groups.get(cid, (None, None))
        facts = [
            row["id"],
            cid,
            row["source_type"],
            row["isrc"],
            self.slots[cid],
            group,
            revision,
            self.members[group],
            self.fallbacks[cid],
            {
                k: v
                for k, v in raw.items()
                if k not in {"added_at", "updated_at", "created_at", "liked_at", "last_seen_at"}
            },
        ]
        return track, facts


def _question_id(video, apple):
    return _digest(["review-pair", video, apple])


def _build(catalog, item):
    _require(item.keys() == _FIELDS and type(item["optional"]) is bool)
    video, apple = _key(item)
    if item["context"] is not None:
        _text(item["context"], video)
    upload, ytm_facts = catalog.copy("ytm", video, video)
    audit = item["inventory"]
    if audit is None:
        library, apple_facts = catalog.copy("apple", apple, video)
    else:
        _require(item["optional"] and valid_library_song_id(apple))
        _require(not catalog.counts["apple", apple])
        _require(isinstance(audit, dict) and audit.keys() == _METADATA | {"cloud"})
        _require(audit["cloud"] in APPLE_UPLOAD_STATUSES)
        library = dict(
            _metadata(audit, video),
            provider="apple",
            artwork_url=None,
            url=None,
            label=f"Apple library audit · {audit['cloud']}",
        )
        apple_facts = None
    tracks = [upload, library]
    if item["reference"] is not None:
        tracks.append(_reference(item["reference"], video))
    covers = item["covers"]
    if covers is not None:
        _require(isinstance(covers, list) and len(covers) == len(tracks))
        for track, digest in zip(tracks, covers, strict=True):
            if digest is not None:
                _require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest))
                track["artwork_url"] = f"/api/review-questions/covers/{digest}"
    return {
        "id": _question_id(video, apple),
        "_pin": _digest([1, item, tracks, ytm_facts, apple_facts]),
        "kind": "recording",
        "optional": item["optional"],
        "tracks": tracks,
        "context": item["context"],
    }


def make_items(conn, items: list[dict]) -> list[dict]:
    """Build private packet entries on a frozen database using make_item keyword dictionaries."""
    _require(len(items) <= _MAX_ITEMS)
    keys = {_key(item) for item in items}
    _require(len(keys) == len(items))
    catalog = _Catalog(conn, keys)
    result = []
    for spec in items:
        item = {"reference": None, "inventory": None, "covers": None, **spec}
        result.append(dict(item, pin=_build(catalog, item)["_pin"]))
    return result


def make_item(
    conn,
    *,
    ytm_id: str,
    apple_id: str,
    optional: bool,
    context: str | None,
    reference: dict | None = None,
    inventory: dict | None = None,
    covers: list[str | None] | None = None,
) -> dict:
    """Build one private packet entry. Only pairs() projects it for Review."""
    return make_items(
        conn,
        [
            dict(
                ytm_id=ytm_id,
                apple_id=apple_id,
                optional=optional,
                context=context,
                reference=reference,
                inventory=inventory,
                covers=covers,
            )
        ],
    )[0]


def _keyed(items):
    for item in items:
        try:
            key = _key(item)
        except ValueError:
            continue
        yield key, item


def _verified(catalog, item):
    pin = item.pop("pin", None)
    question = _build(catalog, item)
    _require(pin == question["_pin"])
    return question


def playback_url(conn, data_dir: Path, question_id: str) -> str | None:
    """Resolve only on click. Never put a private link in the question or its evidence."""
    if not re.fullmatch(r"[0-9a-f]{64}", question_id):
        return None
    try:
        # Count before pin checks, so even a stale duplicate vetoes playback.
        matches = [
            (key, item)
            for key, item in _keyed(_read(data_dir))
            if _question_id(*key) == question_id
        ]
        _require(len(matches) == 1)
        key, item = matches[0]
        video, _ = key
        _require(_VIDEO_ID.fullmatch(video))
        _verified(_Catalog(conn, [key]), item)
        return f"https://music.youtube.com/watch?v={video}"
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
        return None


def pairs(
    conn, data_dir: Path, library_only: set[str] | None = None
) -> tuple[list[dict], list[str]]:
    """Keep playback hints separate from pinned questions and their saved answers."""
    try:
        items = _read(data_dir)
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError, RecursionError):
        return [], ["The recording review file could not be verified."]
    if not items:
        return [], []
    keyed = list(_keyed(items))
    counts = Counter(key for key, _ in keyed)
    try:
        catalog = _Catalog(conn, counts)
    except (sqlite3.Error, ValueError, RecursionError):
        return [], ["The recording review copies could not be verified."]
    result = []
    for key, item in keyed:
        try:
            _require(counts[key] == 1)
            question = _verified(catalog, item)
            result.append(question)
            if library_only is not None and not _VIDEO_ID.fullmatch(key[0]):
                library_only.add(question["id"])
        except (ValueError, TypeError, RecursionError):
            continue
    warnings = []
    if len(result) != len(items):
        warnings.append(
            "Some recording questions were hidden because their evidence could not be verified."
        )
    return result, warnings
