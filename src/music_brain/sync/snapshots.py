"""Read canonical membership from provider snapshots, including pre-merge IDs."""

import json
import sqlite3
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from typing import Any

from music_brain.constants import PROVIDERS
from music_brain.ingest.snapshots import resolve_snapshot_bindings as resolve_snapshot_bindings
from music_brain.matching.uploads import APPLE_CLOUD_UPLOAD_OWNER


def pending_review_blocks(conn: sqlite3.Connection) -> dict[str, set[str]]:
    # An unsplit catalog owner with a proven personal Apple file is a physical
    # conflict even if a stale client has dismissed its queue entry.
    mixed = {
        r[0] for r in conn.execute(
            f"""SELECT t.canonical_id FROM tracks t WHERE t.source_type IS NOT 'upload'
                AND {APPLE_CLOUD_UPLOAD_OWNER}"""
        )
    }
    found = _pending_queue_blocks(conn)
    for blocked in found.values():
        blocked.update(mixed)
    return found


def _pending_queue_blocks(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Only pending queue entries, without persistent physical origin holds."""
    found: dict[str, set[str]] = {provider: set() for provider in PROVIDERS}
    rows = conn.execute(
        """
        SELECT reason, source_provider, target_provider, canonical_id,
               source_track_json, candidates_json
        FROM review_queue
        WHERE status = 'pending'
        """
    )
    for row in rows:
        canonicals: set[str] = set()
        if isinstance(row["canonical_id"], str):
            canonicals.add(row["canonical_id"])
        source = load_json(row["source_track_json"])
        if isinstance(source, dict) and isinstance(source.get("canonical_id"), str):
            canonicals.add(source["canonical_id"])
        candidates = load_json(row["candidates_json"])
        if isinstance(candidates, list):
            for candidate in candidates:
                if isinstance(candidate, dict) and isinstance(candidate.get("canonical_id"), str):
                    canonicals.add(candidate["canonical_id"])
        # Conflict reviews use a representative recording for display only.
        providers = (
            PROVIDERS
            if row["reason"] == "binding_conflict"
            else (row["source_provider"], row["target_provider"])
        )
        for provider in providers:
            if provider in found:
                found[str(provider)].update(canonicals)
    return found


def scoped_likes(conn: sqlite3.Connection) -> set[str]:
    local = {
        row[0]
        for row in conn.execute(
            "SELECT canonical_id FROM likes WHERE is_liked = 1 AND deleted_at IS NULL"
        )
    }
    setting = conn.execute("SELECT apple_likes_mapping FROM sync_settings WHERE id = 1").fetchone()
    mapping = setting[0] if setting else "favorites"

    def snapshot_ids(provider: str, scope: str) -> Iterator[str]:
        payload = _like_payload(conn, provider, scope)
        return (cid for cid in resolve_snapshot_ids(conn, provider, payload or []) if cid)

    # In library mode an Apple-only favorite must also be in the library.
    if mapping == "library":
        local.difference_update(snapshot_ids("apple", "likes"))
    for provider in PROVIDERS:
        for scope, _ in _like_scopes(provider, mapping):
            local.update(snapshot_ids(provider, scope))
    local.difference_update(
        row[0]
        for row in conn.execute(
            "SELECT canonical_id FROM likes WHERE is_liked = 0 OR deleted_at IS NOT NULL"
        )
    )
    return local


def _like_scopes(provider: str, mapping: str) -> tuple[tuple[str, str], ...]:
    if provider == "apple":
        if mapping == "library":
            return (("apple_library", "library"),)
        if mapping == "both":
            return (("likes", "favorites"), ("apple_library", "library"))
    return (("likes", "likes"),)


def _like_payload(
    conn: sqlite3.Connection, provider: str, scope: str, *, require_complete: bool = False
) -> list[Any] | None:
    """``None`` is a missing snapshot. ``[]`` is an observed empty snapshot."""
    row = conn.execute(
        """
        SELECT snapshot_json FROM sync_snapshots
        WHERE provider = ? AND scope = ? AND (latest_read_complete OR NOT ?)
        """,
        (provider, scope, require_complete),
    ).fetchone()
    if row is None:
        return None
    payload = load_json(row["snapshot_json"])
    return payload if isinstance(payload, list) else None


def inherit_playlist_item_ids(provider: str, entries: list, checkpoint: list) -> None:
    """Audits record remote membership without local occurrence ids. Carry forward
    the live receipts for surviving copies, matching indistinguishable copies FIFO.
    """

    def key(entry, *, prior=False):
        handle = entry.get("library_item_id") if provider != "spotify" else None
        if prior and provider == "apple" and not handle:
            handle = entry.get("historical_library_item_id")
        return str(entry.get("catalog_id") or entry.get("canonical_id") or ""), str(handle or "")

    claimed = {str(e["item_id"]) for e in entries if isinstance(e, dict) and e.get("item_id")}
    receipts = defaultdict(deque)
    for entry in checkpoint:
        if isinstance(entry, dict) and str(entry.get("item_id")) not in claimed:
            receipts[key(entry, prior=True)].append(entry)
    # Apple may acknowledge an append before exposing its library handle.
    # A later audit with exactly one copy can identify that receipt by catalog.
    if provider != "spotify":
        old_counts = Counter(key(e)[0] for e in checkpoint if isinstance(e, dict))
        new_counts = Counter(key(e)[0] for e in entries if isinstance(e, dict))
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("item_id") or entry.get("reassigned"):
            continue
        catalog, handle = key(entry)
        queue = receipts.get((catalog, handle))
        if not queue and provider != "spotify" and old_counts[catalog] == new_counts[catalog] == 1:
            queue = receipts.get((catalog, ""))
        if queue:
            old = queue.popleft()
            if old.get("item_id"):
                entry["item_id"] = old["item_id"]
            if old.get("reassigned"):
                entry["reassigned"] = True


def restore_legacy_playlist_owners(
    conn: sqlite3.Connection,
    provider: str,
    playlist_id: str,
    entries: list[Any],
    resolved: list[str | None],
) -> None:
    """Recover legacy occurrence evidence before replacing a snapshot's recording IDs."""
    if not any(isinstance(e, dict) and not e.get("item_id") for e in entries):
        return
    rows = conn.execute(
        """
        SELECT i.id, i.canonical_id, i.deleted_at, pm.provider_playlist_id, m.provider_item_id,
               json_extract(i.provider_item_meta_json, '$.local_to') AS local_to
        FROM playlist_items i
        JOIN playlist_provider_map pm ON pm.playlist_id=i.playlist_id AND pm.provider=?
        LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider=pm.provider
        WHERE i.playlist_id=? ORDER BY i.position, i.id
        """,
        (provider, playlist_id),
    )
    recording_by_id = {}
    bound = defaultdict(deque)
    local_rows = []
    claimed = {str(e["item_id"]) for e in entries if isinstance(e, dict) and e.get("item_id")}
    for row in rows:
        recording_by_id[str(row["id"])] = row["canonical_id"]
        if str(row["id"]) in claimed:
            continue
        if row["local_to"] == provider and row["deleted_at"] is None:
            local_rows.append((row["canonical_id"], row["id"]))
        prefix = row["provider_playlist_id"] + ":"
        handle = row["provider_item_id"] or ""
        if handle.startswith(prefix):
            raw = handle[len(prefix) :]
            position, sep, catalog = raw.partition(":")
            if sep and position.isdecimal():
                bound["catalog", catalog].append(row["id"])
            elif provider != "spotify":
                handle, sep, ordinal = raw.rpartition("#")
                bound["handle", handle if sep and ordinal.isdecimal() else raw].append(row["id"])

    for entry in entries:
        if not isinstance(entry, dict) or entry.get("item_id"):
            continue
        handle = entry.get("library_item_id") if provider != "spotify" else None
        key = ("handle", str(handle)) if handle else ("catalog", str(entry.get("catalog_id") or ""))
        candidates = bound[key]
        if candidates:
            entry["item_id"] = candidates.popleft()
            claimed.add(str(entry["item_id"]))
    local = defaultdict(deque)
    for cid, item_id in local_rows:
        if str(item_id) not in claimed:
            local[cid].append(item_id)
    recordings = set(recording_by_id.values())
    unmatched = []
    for entry, cid in zip(entries, resolved, strict=True):
        if not isinstance(entry, dict):
            continue
        historical = recording_by_id.get(str(entry.get("item_id")), entry.get("canonical_id"))
        if isinstance(historical, str) and historical in recordings and historical != cid:
            entry["reassigned"] = True
            # Reserve one corrected copy for each stale receipt before
            # considering an unreceipted append of the same recording.
            if local[cid]:
                local[cid].popleft()
        elif not entry.get("item_id"):
            unmatched.append((entry, cid))
    for entry, cid in unmatched:
        if local[cid]:
            entry["item_id"] = local[cid].popleft()


def resolve_snapshot_ids(
    conn: sqlite3.Connection, provider: str, items: list[Any]
) -> list[str | None]:
    return [cid for cid, _ in resolve_snapshot_bindings(conn, provider, items)]


def load_json(raw: object) -> Any:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
