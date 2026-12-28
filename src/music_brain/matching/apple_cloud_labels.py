"""Optional display evidence for Apple primary copies on the Library page only."""

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from pathlib import Path
from stat import S_IMODE, S_ISREG

from music_brain.matching.uploads import APPLE_UPLOAD_STATUSES
from music_brain.matching.ytm_upload_inventory import _load as _load_unique_json

_FORMAT = "apple-cloud-labels-v1"
_FILE = "apple-cloud-labels.json"
_LIMIT = 2 * 1024 * 1024


def _read(db_path: Path) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(db_path.parent / "metadata", flags | os.O_DIRECTORY)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or S_IMODE(parent.st_mode) != 0o700:
            return b""
        info = os.stat(_FILE, dir_fd=directory, follow_symlinks=False)
        if not S_ISREG(info.st_mode):
            return b""
        with os.fdopen(os.open(_FILE, flags, dir_fd=directory), "rb") as stream:
            actual = os.fstat(stream.fileno())
            if (
                not os.path.samestat(info, actual)
                or actual.st_uid != parent.st_uid
                or actual.st_nlink != 1
                or S_IMODE(actual.st_mode) != 0o600
                or not 0 < actual.st_size <= _LIMIT
            ):
                return b""
            data = stream.read(_LIMIT + 1)
            return data if len(data) == actual.st_size else b""
    finally:
        os.close(directory)


def load_labels(db_path: Path) -> dict[str, str]:
    """Ignore absent, unsafe or damaged indexes without disrupting Library reads."""
    try:
        data = _read(db_path)
        if not data:
            return {}
        doc = _load_unique_json(data.decode("ascii"))
        if not isinstance(doc, dict) or doc.keys() != {"format", "labels", "checksum"}:
            return {}
        entries = doc["labels"]
        if (
            doc["format"] != _FORMAT
            or not isinstance(entries, dict)
            or any(
                not re.fullmatch("[0-9a-f]{64}", key) or value not in APPLE_UPLOAD_STATUSES
                for key, value in entries.items()
            )
        ):
            return {}
        checksum = doc.pop("checksum")
        payload = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        if checksum == hashlib.sha256(payload.encode("ascii")).hexdigest():
            return entries
    except (OSError, ValueError, RecursionError):
        pass
    return {}


_OWNER = {"canonicalid", "bindingcanonicalid", "logicalcanonicalid"}
_LIBRARY = {
    "libraryid",
    "libraryitemid",
    "librarysongid",
    "applelibraryid",
    "applelibraryitemid",
    "historicallibraryitemid",
}
_CATALOG = {"id", "catalogid", "physicalcatalogid", "applecatalogid"}


def _identity_fields(payload):
    """Mirror the tool's song containers. Preserve even duplicate keys as possible vetoes."""
    if not isinstance(payload, str):
        return
    try:
        # Objects become tuples of pairs, distinct from JSON arrays (lists).
        raw = json.loads(payload, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return
    pending = [("song", raw)]
    while pending:
        context, obj = pending.pop()
        if not isinstance(obj, tuple):
            yield None, None
            continue
        if context == "entry":
            ids = [v for k, v in obj if k == "id"]
            for value in ids or [None]:
                yield "catalogid", value
            continue
        for field, value in obj:
            key = field.replace("_", "").lower()
            if context == "relationships":
                if key == "catalog":
                    pending.append(("catalog", value))
            elif context == "catalog":
                if key == "data":
                    items = value if isinstance(value, list) else [value]
                    pending.extend(("entry", item) for item in items)
            elif value is None and key != "verified":
                continue
            elif key in ("rawmetadata", "attributes", "playparams"):
                pending.append(("song", value))
            elif key == "likeclaims":
                pending.extend(("song", v) for v in (value if isinstance(value, list) else [value]))
            elif key == "relationships":
                pending.append(("relationships", value))
            else:
                yield key, value


def _has_conflict(raw: dict, *, sparse: bool) -> bool:
    """Mirror the generator's conflict flags and stronger checks on sparse rows."""
    forbidden = {
        "status",
        "applecloudstatus",
        "cloudstatus",
        "sourcetype",
        "sourcekind",
        "applelibraryonly",
    }
    pending = [raw]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for field, value in item.items():
                key = field.replace("_", "").lower()
                if sparse and key in forbidden:
                    return True
                if (
                    key in ("copyconflict", "identityconflict")
                    and value is not None
                    and value is not False
                ):
                    return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _eligible(row: sqlite3.Row, raw: dict) -> bool:
    catalog, library = row["catalog_id"], row["library_item_id"]
    if (
        "apple_cloud_status" in raw
        or raw.get("catalog_id") != catalog
        or _has_conflict(raw, sparse=row["source_type"] == "catalog")
    ):
        return False
    if row["source_type"] == "upload":
        return (
            catalog == library
            and raw.get("library_id") == library
            and raw.get("apple_library_only") is True
            and raw.get("source_kind") in ("upload", "purchase")
            and raw.get("source_type") in (None, "upload", "purchase")
        )
    duration, title = raw.get("duration_ms"), raw.get("title")
    artist, album = raw.get("artist"), raw.get("album")
    return (
        row["source_type"] == "catalog"
        and re.fullmatch(r"[1-9][0-9]*", catalog) is not None
        and raw.get("provider") == "apple"
        and raw.get("canonical_id") == row["canonical_id"]
        and raw.get("library_item_id") == library
        and isinstance(title, str)
        and bool(title.strip())
        and type(duration) is int
        and duration > 0
        and all(v is None or isinstance(v, str) for v in (artist, album))
        and (not (artist or "").strip() or not (album or "").strip())
    )


def _primary_label(row: sqlite3.Row, labels: dict[str, str]) -> str | None:
    """Mirror the standalone tool's key, including the exact original JSON spelling."""
    library = row["library_item_id"]
    if (
        not isinstance(library, str)
        or not re.fullmatch(r"i\.[A-Za-z0-9_-]+", library)
        or not isinstance(row["canonical_id"], str)
        or not row["canonical_id"].strip()
        or not isinstance(row["catalog_id"], str)
        or not isinstance(row["raw_json"], str)
    ):
        return None
    data = [_FORMAT, row["id"], row["canonical_id"], row["catalog_id"], library, row["raw_json"]]
    key = hashlib.sha256(json.dumps(data, ensure_ascii=False).encode("utf-8")).hexdigest()
    if not (status := labels.get(key)):
        return None
    try:
        raw = _load_unique_json(row["raw_json"])
    except (ValueError, RecursionError):
        return None
    return status if isinstance(raw, dict) and _eligible(row, raw) else None


def _column_claims(row: sqlite3.Row) -> set[tuple[str, str]]:
    return {
        ("owner", row["canonical_id"]),
        ("copy", row["library_item_id"]),
        ("copy", row["catalog_id"]),
    }


def _title_key(title: str) -> tuple[str, str]:
    return ("title", unicodedata.normalize("NFC", " ".join(title.split())).casefold())


def _claims(row: sqlite3.Row, check_titles: bool) -> tuple[set[tuple[str, str]], bool]:
    """An inconsistent binding still vetoes every other copy it claims."""
    claims = _column_claims(row)
    conflict = False
    for key, value in _identity_fields(row["raw_json"]):
        if key in _OWNER:
            if isinstance(value, str):
                claims.add(("owner", value))
            conflict |= value != row["canonical_id"]
        elif key in _LIBRARY or key in _CATALOG:
            if isinstance(value, str):
                claims.add(("copy", value))
            handle = key in _LIBRARY or (
                key == "id" and isinstance(value, str) and value.startswith("i.")
            )
            conflict |= value != row["library_item_id" if handle else "catalog_id"]
        elif check_titles and key == "title" and isinstance(value, str):
            claims.add(_title_key(value))
        elif (
            key in (None, "applecloudstatus", "cloudstatus")
            or (key == "provider" and value != "apple")
            or (key == "representation" and value != "exact")
            or (key == "verified" and value is not True)
            or (key in ("identityconflict", "copyconflict") and value is not False)
        ):
            conflict = True
    return claims, conflict


def primary_labels(
    conn: sqlite3.Connection, primaries: list[sqlite3.Row], labels: dict[str, str]
) -> dict[int, str]:
    """Recheck hits against all active Apple claims in the Library read transaction."""
    hits = {}
    wanted = set()
    claims_by_id = {}
    sparse_ids = set()
    for row in primaries:
        if labels and (status := _primary_label(row, labels)):
            hits[row["id"]] = status
            claims = _column_claims(row)
            if row["source_type"] == "catalog":
                # Sparse labels also depend on title uniqueness after generation.
                claims.add(_title_key(_load_unique_json(row["raw_json"])["title"]))
                sparse_ids.add(row["id"])
            claims_by_id[row["id"]] = claims
            wanted.update(claims)
    if not hits:
        return {}

    # Count each binding once per identity, retaining only this page's claims.
    seen, disputed = set(), set()
    for row in conn.execute(
        """
        SELECT id, canonical_id, catalog_id, library_item_id, raw_json,
               CASE WHEN ? AND raw_json IS NOT NULL AND trim(raw_json)!=''
                    THEN NOT json_valid(raw_json) END AS unreadable
        FROM track_provider_bindings WHERE provider='apple' AND status='active'
        """,
        (bool(sparse_ids),),
    ):
        if row["unreadable"]:
            # We cannot rule out a competing title in a damaged Apple document.
            for row_id in sparse_ids:
                hits.pop(row_id, None)
            sparse_ids.clear()
        claims, conflict = _claims(row, bool(sparse_ids))
        if conflict:
            hits.pop(row["id"], None)
        relevant = claims & wanted
        disputed.update(seen & relevant)
        seen.update(relevant)
    return {
        row_id: status
        for row_id, status in hits.items()
        if disputed.isdisjoint(claims_by_id[row_id])
    }
