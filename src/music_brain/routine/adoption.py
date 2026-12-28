"""Group new playlists for the per-song sync."""

import hashlib
import json
from collections import Counter
from collections.abc import Sequence

from music_brain.constants import PROVIDERS
from music_brain.ingest.apple import (
    coverage_library_entry,
    saved_library_coverage,
)
from music_brain.ingest.models import RemoteTrack, valid_library_song_id
from music_brain.matching.normalize import (
    normalize_text,
)
from music_brain.routine.inventory import RemoteEntry
from music_brain.sync.apple_uploads import (
    conflicts_with_upload,
    upload_metadata_matches,
)

_PROVIDER_ORDER = {provider: index for index, provider in enumerate(PROVIDERS)}


class CatalogConflict(Exception):
    """A provider catalog ID is disputed or reserved for review."""


def playlist_id_for(provider: str, remote_id: str) -> str:
    digest = hashlib.sha256(f"{provider}\n{remote_id}".encode()).hexdigest()[:20]
    return "pl_" + digest


def group_playlist_id(keys: Sequence[tuple[str, str]]) -> str:
    """Stable id for one owned playlist and its same-name copies."""
    rows = list(keys)
    if len(rows) == 1:
        return playlist_id_for(rows[0][0], rows[0][1])
    ordered = sorted(rows, key=lambda row: (_PROVIDER_ORDER.get(row[0], 9), row[1]))
    raw = "\n".join(f"{provider}\n{remote_id}" for provider, remote_id in ordered)
    return "pl_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def pair_new_playlists(
    entries: tuple[RemoteEntry, ...] | list[RemoteEntry],
) -> tuple[tuple[RemoteEntry, ...], ...]:
    """Group candidates by normalized title for the per-song membership check."""
    buckets: dict[str, list[RemoteEntry]] = {}
    order: list[str] = []
    for entry in entries:
        key = normalize_text(entry.name)
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(entry)
    groups = []
    for key in order:
        rows = sorted(
            buckets[key],
            key=lambda row: (_PROVIDER_ORDER.get(row.provider, 9), row.remote_id),
        )
        groups.append(tuple(rows))
    return tuple(groups)


def _retained_apple_catalog(track: object) -> bool:
    return (
        isinstance(track, RemoteTrack) and track.provider == "apple"
        and (
            getattr(track, "_apple_catalog_append", None) is not None
            or bool(track.raw_metadata.get("retained_append"))
            or (
                bool(track.raw_metadata.get("retained_coverage"))
                and not valid_library_song_id(track.catalog_id)
            )
        )
    )


def _blank_document(raw_json: object) -> bool:
    """True when decoded map metadata has no title, credit, album, or ISRC."""
    if raw_json is None:
        return True
    if not isinstance(raw_json, str):
        return False
    try:
        raw = json.loads(raw_json) if raw_json else None
    except json.JSONDecodeError:
        return False
    if not isinstance(raw, dict):
        return False
    for key in ("artist", "title", "name", "album", "isrc"):
        value = raw.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return False
    return raw.get("duration_ms") in (None, 0)


def blank_spotify_membership(conn) -> dict[str, str]:
    """Liked Spotify ids stored blank, and named by both complete checkpoints.

    ``catalog_id`` maps to its one canonical owner. A title on either side, a
    foreign id, or a checkpoint that does not agree is not this case.
    """
    rows = conn.execute(
        """
        SELECT m.catalog_id, m.canonical_id, m.raw_json,
               (
                 SELECT COUNT(*) FROM track_provider_bindings x
                 WHERE x.provider='spotify' AND x.catalog_id=m.catalog_id
               ) AS copies
        FROM track_provider_bindings m
        JOIN tracks t USING (canonical_id)
        JOIN likes l USING (canonical_id)
        WHERE m.provider='spotify' AND m.status='active' AND trim(m.catalog_id) != ''
          AND m.match_tier='unmatched'
          AND t.source_type='catalog'
          AND t.duration_ms=0
          AND COALESCE(t.isrc, '')=''
          AND TRIM(t.display_artist)=''
          AND TRIM(t.display_title)=''
          AND TRIM(t.display_album)=''
          AND l.is_liked=1 AND l.deleted_at IS NULL
        """
    ).fetchall()
    if not rows:
        return {}
    checkpoints = []
    for scope in ("likes", "live:likes"):
        snapshot = conn.execute(
            """
            SELECT snapshot_json FROM sync_snapshots
            WHERE provider='spotify' AND scope=? AND latest_read_complete=1
            """,
            (scope,),
        ).fetchone()
        items = _snapshot_items(snapshot[0] if snapshot else None)
        if items is None:
            return {}
        owners: dict[str, str] = {}
        repeated: set[str] = set()
        for item in items:
            catalog = item.get("catalog_id")
            canonical = item.get("canonical_id")
            if not isinstance(catalog, str) or not catalog:
                continue
            if (
                catalog in owners
                or catalog in repeated
                or not isinstance(canonical, str)
                or not canonical
            ):
                repeated.add(catalog)
                owners.pop(catalog, None)
                continue
            owners[catalog] = canonical
        checkpoints.append((owners, repeated))
    candidates: list[tuple[str, str]] = []
    for row in rows:
        catalog = row["catalog_id"]
        canonical = row["canonical_id"]
        if row["copies"] != 1 or not _blank_document(row["raw_json"]):
            continue
        if any(
            catalog in repeated or owners.get(catalog) != canonical
            for owners, repeated in checkpoints
        ):
            continue
        candidates.append((catalog, canonical))
    if not candidates:
        return {}
    allowed = _unavailable_companions(conn, {canonical for _catalog, canonical in candidates})
    return {catalog: canonical for catalog, canonical in candidates if canonical in allowed}


def _unavailable_companions(conn, canonicals: set[str]) -> set[str]:
    """Apple and YouTube rows that are unavailable and carry no id."""
    if not canonicals:
        return set()
    marks = ",".join("?" for _ in canonicals)
    grouped: dict[str, list] = {}
    for row in conn.execute(
        f"""
        SELECT canonical_id, provider, status, catalog_id, library_item_id
        FROM track_provider_map
        WHERE provider!='spotify' AND canonical_id IN ({marks})
        """,
        tuple(canonicals),
    ):
        grouped.setdefault(row["canonical_id"], []).append(row)
    found = set()
    for canonical, rows in grouped.items():
        if sorted(row["provider"] for row in rows) != ["apple", "ytm"]:
            continue
        if all(
            row["status"] == "unavailable"
            and row["catalog_id"] is None
            and not (row["library_item_id"] or "")
            for row in rows
        ):
            found.add(canonical)
    return found


def _apple_uploads_match(conn, tracks, saved, uploads, *, manual, legacy=False):
    if saved is None:
        return False
    if not uploads:
        return not any(getattr(t, "_apple_retained_purchase", None) is not None for t in tracks)
    seen = Counter()
    others = set()
    for position, track in enumerate(tracks):
        if (
            not isinstance(track, RemoteTrack)
            or track.provider != "apple"
            or not isinstance(track.catalog_id, str)
            or not isinstance(track.library_item_id, str | None)
        ):
            return False
        if conflicts_with_upload(track, uploads):
            return False
        catalog = track.catalog_id
        purchase = getattr(track, "_apple_retained_purchase", None)
        if catalog not in uploads:
            # Legacy pins check only their own subset. The full check must
            # reject a purchase whose private owner changed after decoding.
            if purchase is not None and not legacy:
                return False
            others.add(catalog)
            continue
        owner = uploads[catalog]
        raw = track.raw_metadata
        if (
            manual and not saved and purchase is None and owner["raw_json"] is None
            and not raw.get("retained_coverage") and not raw.get("library_id")
        ):
            # An initial manual pairing with no saved private occurrence
            # does not count as proof for any subsequent guarded cycle.
            continue
        if (
            catalog not in saved
            or saved[catalog][0].purchase != purchase
            or not upload_metadata_matches(raw, owner)
            or not coverage_library_entry(track)
            or raw.get("library_item_id", catalog) != catalog
        ):
            return False
        if purchase and (
            purchase.position not in (None, position)
            or track.explicit is not None or track.content_rating is not None
            or track.isrc is not None
            or raw != {
                "catalog_id": catalog, "library_id": catalog, "isrc": None, "name": track.title,
                "source_type": "upload", "apple_library_only": True,
                "retained_coverage": True, "removal_unverified": True,
            }
        ):
            return False
        expected = saved_library_coverage(
            owner["raw_json"],
            owner["display_artist"],
            owner["display_title"],
            owner["display_album"],
            owner["duration_ms"],
            catalog,
        )
        if expected != (track.artist, track.title, track.album, track.duration_ms):
            return False
        seen[catalog] += 1
    if seen != {catalog: len(receipts) for catalog, receipts in saved.items()}:
        return False
    if not saved or not others:
        return True
    # A second spelling for either owner could become a new upload occurrence.
    protected = {uploads[key]["canonical_id"] for key in saved}
    protected.update(item.logical for receipts in saved.values() for item in receipts)
    return not conn.execute(
        """SELECT 1 FROM track_provider_bindings WHERE provider='apple'
           AND canonical_id IN (SELECT value FROM json_each(?))
           AND catalog_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
        (json.dumps(sorted(protected)), json.dumps(sorted(others))),
    ).fetchone()


def _snapshot_items(payload: object) -> list[dict] | None:
    if payload is None:
        return None
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else payload
    except json.JSONDecodeError:
        return None
    items = parsed.get("items") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    return items
