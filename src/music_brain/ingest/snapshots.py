"""Provider snapshots, Like receipt revocations, and Apple playlist ownership evidence."""

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched
from typing import Any

from music_brain.auth.guard import run_if_current
from music_brain.db import Database, mark_snapshot_incomplete, utcnow
from music_brain.ingest.artwork import valid_apple_id
from music_brain.ingest.models import ApplePlaylistEvidence, RemoteTrack, valid_library_song_id
from music_brain.ingest.sanitize import assert_clean, scrub
from music_brain.like_claims import claims_for, observe_shared_likes, project_likes
from music_brain.secrets_store import SecretsStore


def legacy_apple_alias(provider, primary_catalog, alias_catalog, handle) -> bool:
    """The library spelling is redundant only beside its numeric Apple primary."""
    return (
        provider == "apple"
        and valid_library_song_id(handle)
        and alias_catalog == handle
        and isinstance(primary_catalog, str)
        and valid_apple_id(primary_catalog)
    )


def playlist_fallback_receipt(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("representation") in ("recording_fallback", "detached")
        and bool(item.get("binding_canonical_id"))
        and bool(item.get("canonical_id"))
        and bool(item.get("catalog_id"))
    )


def resolve_snapshot_bindings(
    conn: sqlite3.Connection, provider: str, items: list[Any], *, require_recording: bool = False
) -> list[tuple[str | None, str | None]]:
    """Resolve only unambiguous handles. Preserve explicit playlist catalog spellings.

    An Apple alias whose catalog key *is* the handle is the legacy spelling
    of that library song. Two real catalog IDs still cannot authorize a delete.
    """
    strict_apple = require_recording and provider == "apple"
    resolved = []
    # Separate indexed probes avoid scanning the inbound UNION for every row.
    # Three bind parameters per item, below even SQLite's old 999-variable limit.
    for batch in batched(items, 300):
        values = []
        for item in batch:
            catalog = item.get("catalog_id") if isinstance(item, dict) else None
            canonical = item.get("canonical_id") if isinstance(item, dict) else None
            handle = item.get("library_item_id") if isinstance(item, dict) else None
            if strict_apple and valid_library_song_id(catalog) and not handle:
                handle = catalog
            values.extend(
                (
                    handle if isinstance(handle, str) and handle else None,
                    catalog if isinstance(catalog, str) and catalog else None,
                    canonical if isinstance(canonical, str) and canonical else None,
                )
            )
        marks = ",".join(f"({i}, ?, ?, ?)" for i in range(len(batch)))
        rows = conn.execute(
            f"""
            WITH snapshot(position, handle, catalog_id, canonical_id) AS (VALUES {marks})
            SELECT COALESCE(
                (SELECT m.canonical_id FROM track_provider_map AS m
                 WHERE m.provider = ? AND m.catalog_id = s.catalog_id ORDER BY m.id LIMIT 1),
                (SELECT a.canonical_id FROM track_provider_aliases AS a
                 WHERE a.provider = ? AND a.catalog_id = s.catalog_id)
            ), s.catalog_id, s.handle,
                CASE WHEN s.handle IS NOT NULL AND (
                    s.catalog_id IS NULL OR (? AND s.catalog_id=s.handle AND EXISTS (
                        SELECT 1 FROM track_provider_aliases a
                        WHERE a.provider='apple' AND a.catalog_id=s.handle
                          AND (a.library_item_id IS NULL OR a.library_item_id=s.handle)
                    ))
                ) THEN
                    (SELECT json_array(count(*), count(DISTINCT canonical_id), min(canonical_id),
                            max(primary_catalog), min(catalog_id),
                            max(CASE WHEN primary_catalog IS NULL THEN catalog_id END)) FROM (
                        SELECT canonical_id, catalog_id, catalog_id AS primary_catalog
                        FROM track_provider_map
                        WHERE provider=? AND status='active'
                          AND (
                              library_item_id=s.handle
                              OR (provider='apple' AND catalog_id=s.handle)
                          )
                        UNION ALL
                        SELECT canonical_id, catalog_id, NULL FROM track_provider_aliases
                        WHERE provider=?
                          AND (
                              library_item_id=s.handle
                              OR (provider='apple' AND catalog_id=s.handle)
                          )
                    ))
                END,
                (SELECT t.canonical_id FROM tracks AS t WHERE t.canonical_id = s.canonical_id)
            FROM snapshot AS s ORDER BY s.position
            """,
            (
                *values,
                provider,
                provider,
                strict_apple,
                provider,
                provider,
            ),
        )
        for item, (owner, catalog, handle, exact, fallback) in zip(batch, rows, strict=True):
            # A playlist receipt owns one occurrence, never the catalog binding.
            # Unlinking or discovering an exact slot cannot transfer that occurrence.
            if not require_recording and playlist_fallback_receipt(item):
                resolved.append((fallback, catalog))
                continue
            if exact:
                count, owners, cid, primary, single, alias = json.loads(exact)
                if count == 1 and not catalog:
                    owner, catalog = cid, single
                elif (
                    owners == 1
                    and (not catalog or owner == cid)
                    and (count == 1 or (count == 2 and alias == handle))
                    and legacy_apple_alias(provider, primary, catalog or alias, handle)
                ):
                    owner, catalog = cid, primary
                elif count > 1 and not catalog:
                    # A saved canonical ID cannot disambiguate two catalog editions.
                    fallback = None
            # A legacy library spelling is never a catalog rating receipt.
            # Only the unique primary proven above can authorize its loss.
            if strict_apple and (valid_library_song_id(catalog) or (handle and not catalog)):
                resolved.append((None, None))
            else:
                resolved.append((owner or fallback, catalog or None))
    return resolved


def apple_playlists_with_receipts(db: Database) -> set[str]:
    """Listed empty playlists can return 404. Replacing owned copies requires a full read."""
    with db.connect() as conn:
        return {
            row[0]
            for row in conn.execute(
                """
                SELECT pm.provider_playlist_id FROM playlist_provider_map pm
                WHERE pm.provider='apple' AND (
                    EXISTS (SELECT 1 FROM pending_playlist_writes w WHERE w.provider='apple'
                        AND w.scope='playlist:' || pm.playlist_id
                        AND w.remote_id=pm.provider_playlist_id)
                    OR EXISTS (SELECT 1 FROM sync_snapshots s WHERE s.provider='apple'
                        AND s.scope IN ('playlist:' || pm.playlist_id,
                                        'live:playlist:' || pm.playlist_id)
                        AND COALESCE(json_array_length(s.snapshot_json,'$.items'),
                                     json_array_length(s.snapshot_json)) > 0)
                    OR EXISTS (SELECT 1 FROM playlist_items i
                        LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
                            AND m.provider='apple'
                        WHERE i.playlist_id=pm.playlist_id AND (m.provider_item_id IS NOT NULL
                            OR json_extract(i.provider_item_meta_json,
                                            '$.audit_append.provider')='apple'))
                )
                """
            )
        }


def apple_track_evidence(tracks: list[RemoteTrack]) -> ApplePlaylistEvidence:
    evidence = ApplePlaylistEvidence.from_snapshot(
        {"catalog_id": t.catalog_id, "library_item_id": t.library_item_id} for t in tracks
    )
    if getattr(tracks, "unidentifiable_count", 0):
        evidence.reject(set())
    return evidence


@dataclass
class AppleReceiptHistory:
    handles: dict[str, str] = field(default_factory=dict)
    absent: set[str] = field(default_factory=set)


async def record_apple_playlist_read(
    db: Database,
    store: SecretsStore,
    generation: str | None,
    playlist_id: str,
    remote_id: str,
    evidence: ApplePlaylistEvidence,
    secrets: list[str],
) -> AppleReceiptHistory | None:
    """Persist evidence before the next request. None means the pairing changed."""
    history = None

    def commit(_current):
        nonlocal history
        with db.transaction(immediate=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM playlist_provider_map WHERE provider='apple' "
                "AND playlist_id=? AND provider_playlist_id=?",
                (playlist_id, remote_id),
            ).fetchone():
                return
            assert_clean(evidence.model_dump(mode="json"), secrets)
            history = record_apple_append_evidence(conn, playlist_id, evidence)
            if not evidence.membership_complete:
                mark_snapshot_incomplete(conn, "apple", "playlist:" + playlist_id)

    await run_if_current(
        provider="apple", store=store, expected_generation=generation, commit=commit
    )
    return history


def apple_playlist_handle(row, remote_id):
    """Decode an occurrence handle, excluding position/catalog fallback bindings."""
    prefix = f"{remote_id}:"
    if row is None or not row["provider_item_id"].startswith(prefix):
        return None
    raw = row["provider_item_id"][len(prefix) :]
    handle, separator, ordinal = raw.rpartition("#")
    raw = handle if separator and ordinal.isdecimal() else raw
    position, separator, _ = raw.partition(":")
    return None if separator and position.isdecimal() else raw or None


def _json_items(payload: object) -> list[dict] | None:
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else payload
    except json.JSONDecodeError:
        return None
    items = parsed.get("items") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    return items


def _snapshot_item_id(item: dict) -> int | None:
    value = item.get("item_id")
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _acceptable_library_handle(item: dict, catalog: str) -> bool:
    for key in ("library_item_id", "historical_library_item_id"):
        value = item.get(key)
        if value not in (None, "", catalog):
            return False
    return True


def _single_library_rows(items: list[dict]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        catalog = item.get("catalog_id")
        if isinstance(catalog, str) and valid_library_song_id(catalog):
            grouped[catalog].append(item)
    return {catalog: rows[0] for catalog, rows in grouped.items() if len(rows) == 1}


def _proven_apple_library_holds(conn: sqlite3.Connection, playlist_id: str) -> list[tuple]:
    """Library rows a complete live checkpoint already names, and nothing weaker.

    One active catalog owner, one playlist item, and one handle that names that
    library song. A stale live checkpoint, or a duplicate, ambiguous, or
    reassigned row, is not proof.
    """
    from music_brain.ingest.apple import library_song_occurrence, saved_library_coverage

    remote = conn.execute(
        "SELECT provider_playlist_id FROM playlist_provider_map "
        "WHERE provider='apple' AND playlist_id=?",
        (playlist_id,),
    ).fetchone()
    if remote is None or not remote["provider_playlist_id"]:
        return []
    remote_id = remote["provider_playlist_id"]
    public_key, live_key = f"playlist:{playlist_id}", f"live:playlist:{playlist_id}"
    stored = {
        row["scope"]: row
        for row in conn.execute(
            """
            SELECT scope, snapshot_json, latest_read_complete FROM sync_snapshots
            WHERE provider='apple' AND scope IN (?, ?)
            """,
            (public_key, live_key),
        )
    }
    # The live checkpoint is the proof. A public copy can be marked stale in this
    # same read because a different song disappeared; its rows are still evidence.
    # A stale live checkpoint is not.
    if set(stored) != {public_key, live_key} or not stored[live_key]["latest_read_complete"]:
        return []
    parsed = {scope: _json_items(row["snapshot_json"]) for scope, row in stored.items()}
    if any(items is None for items in parsed.values()):
        return []
    public, live = _single_library_rows(parsed[public_key]), _single_library_rows(parsed[live_key])
    holds = []
    for catalog, live_row in live.items():
        left = public.get(catalog)
        if left is None or not _acceptable_library_handle(left, catalog):
            continue
        if not _acceptable_library_handle(live_row, catalog):
            continue
        canonical = live_row.get("canonical_id")
        if not isinstance(canonical, str) or not canonical or left.get("canonical_id") != canonical:
            continue
        occurrence = library_song_occurrence(conn, playlist_id, remote_id, catalog, canonical)
        item_id = _snapshot_item_id(left) or occurrence
        other_id = _snapshot_item_id(live_row) or occurrence
        if item_id is None or item_id != other_id or occurrence != item_id:
            continue
        active = conn.execute(
            """
            SELECT id,
                   json_extract(provider_item_meta_json, '$.local_to') AS local_to,
                   json_extract(provider_item_meta_json, '$.apple_ownership_ambiguous')
                       AS ambiguous,
                   json_extract(provider_item_meta_json, '$.apple_absent_from') AS absent_from
            FROM playlist_items
            WHERE playlist_id=? AND canonical_id=? AND deleted_at IS NULL
            """,
            (playlist_id, canonical),
        ).fetchall()
        if len(active) != 1 or int(active[0]["id"]) != item_id:
            continue
        owner_row = active[0]
        # This Apple copy may be local to Apple. Another service, or any other
        # value, is not the same proof. Ambiguous and absent rows stay unproven.
        if owner_row["local_to"] not in (None, "apple"):
            continue
        if owner_row["ambiguous"] or owner_row["absent_from"] == remote_id:
            continue
        links = conn.execute(
            """
            SELECT provider_item_id FROM playlist_item_provider_map
            WHERE playlist_item_id=? AND provider='apple'
            """,
            (item_id,),
        ).fetchall()
        if len(links) != 1:
            continue
        handle = apple_playlist_handle(
            {"provider_item_id": links[0]["provider_item_id"]}, remote_id
        )
        if valid_library_song_id(handle) and handle != catalog:
            continue
        # A position binding still names this library song. A later read that
        # puts the same id on a different row is a conflict, not an omission.
        if not valid_library_song_id(handle):
            handle = catalog
        maps = conn.execute(
            """
            SELECT m.canonical_id, m.status, m.raw_json, t.source_type, t.isrc,
                   t.display_artist, t.display_title, t.display_album, t.duration_ms,
                   (
                     SELECT COUNT(*) FROM track_provider_bindings x
                     WHERE x.provider='apple' AND x.catalog_id=m.catalog_id
                   ) AS copies
            FROM track_provider_bindings m
            JOIN tracks t USING (canonical_id)
            WHERE m.provider='apple' AND m.catalog_id=?
            """,
            (catalog,),
        ).fetchall()
        if len(maps) != 1:
            continue
        mapped = maps[0]
        if (
            mapped["copies"] != 1
            or mapped["status"] != "active"
            or mapped["canonical_id"] != canonical
            or mapped["source_type"] not in (None, "catalog")
            or (mapped["isrc"] or "").strip()
        ):
            continue
        try:
            raw = json.loads(mapped["raw_json"]) if isinstance(mapped["raw_json"], str) else None
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict) or raw.get("apple_library_only") is not True:
            continue
        if (
            saved_library_coverage(
                mapped["raw_json"],
                mapped["display_artist"],
                mapped["display_title"],
                mapped["display_album"],
                mapped["duration_ms"],
                catalog,
            )
            is None
        ):
            continue
        holds.append((str(item_id), handle, live_row))
    return holds


def _hold_mentioned(catalog: object, handle: str | None, seen_catalogs, seen_handles) -> bool:
    return catalog in seen_catalogs or bool(handle and handle in seen_handles)


def _omitted_proven_library_owners(holds: list[tuple], observation) -> set[str]:
    """Proven rows this complete read did not show. A reused handle is not omitted."""
    seen_catalogs = {catalog for catalog, _handle in observation.occurrences}
    seen_handles = {handle for _catalog, handle in observation.occurrences if handle}
    return {
        owner
        for owner, handle, row in holds
        if not _hold_mentioned(row.get("catalog_id"), handle, seen_catalogs, seen_handles)
    }


def _hold_in_checkpoint(owner: str, handle: str | None, row: dict, items: list[dict]) -> bool:
    catalog = row.get("catalog_id")
    canonical = row.get("canonical_id")
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("catalog_id") == catalog:
            return True
        item_id = item.get("item_id")
        if item_id is not None and str(item_id) == owner:
            return True
        if handle and item.get("library_item_id") == handle:
            return True
        if (
            canonical
            and item.get("canonical_id") == canonical
            and item.get("catalog_id") not in (None, "", catalog)
        ):
            return True
    return False


def _unseen_apple_library_holds(conn, playlist_id: str, items: list[dict]) -> list[tuple]:
    if not isinstance(items, list):
        return []
    return [
        hold
        for hold in _proven_apple_library_holds(conn, playlist_id)
        if not _hold_in_checkpoint(hold[0], hold[1], hold[2], items)
    ]


def retained_apple_library_rows(conn, playlist_id: str, items: list[dict]) -> list[dict]:
    """Carry prior library rows into a checkpoint without adding them to this read."""
    extra = []
    for offset, (owner, _handle, row) in enumerate(
        _unseen_apple_library_holds(conn, playlist_id, items)
    ):
        copied = dict(row)
        if _snapshot_item_id(copied) is None:
            copied["item_id"] = int(owner)
        copied["position"] = len(items) + offset
        extra.append(copied)
    return [*items, *extra] if extra else items


def ambiguous_apple_survivors(previous, observed):
    """A shrinking group needs an exact owner for each remaining Apple copy."""
    prior = defaultdict(Counter)
    fresh = defaultdict(Counter)
    for key, handle in previous:
        prior[key][handle] += 1
    for key, handle in observed:
        fresh[key][handle] += 1
    return {
        key
        for key, handles in fresh.items()
        if handles.total() < prior[key].total()
        and any(not handle or prior[key][handle] != count for handle, count in handles.items())
    }


def _absent_owners(observation, previous, bindings, attempted_ids):
    if not observation.membership_complete:
        return set()
    catalogs = {catalog for catalog, _ in observation.occurrences}
    handles = {handle for _, handle in observation.occurrences}
    unknown_handles = observation.ambiguous_catalogs.union(
        catalog for catalog, handle in observation.occurrences if not handle
    )

    # Recording a permanent absence before reconciliation would make a later
    # identifiable survivor look like a new append.
    def prior_handle(row):
        return (
            row.get("library_item_id")
            or row.get("historical_library_item_id")
            or bindings.get(str(row.get("item_id")))
        )

    unknown_handles.update(
        ambiguous_apple_survivors(
            ((row.get("catalog_id"), prior_handle(row)) for row in previous),
            observation.occurrences,
        )
    )
    # If a fallback/detached receipt's handle disappears while its physical
    # catalog ID is still observed under another handle, treat the catalog as
    # disputed rather than permanently retiring the prior logical owner.
    for row in previous:
        if row.get("representation") not in {"recording_fallback", "detached"}:
            continue
        catalog = row.get("catalog_id")
        handle = prior_handle(row)
        if (
            catalog
            and catalog in catalogs
            and valid_library_song_id(handle)
            and handle not in handles
        ):
            unknown_handles.add(catalog)
    absent = set()
    for row in previous:
        owner = str(row.get("item_id") or "")
        catalog = row.get("catalog_id")
        if not owner:
            continue
        handle = prior_handle(row)
        if valid_library_song_id(handle):
            # A handle-less member of this recording might be the old copy.
            could_be_unidentified = catalog in unknown_handles if catalog else bool(unknown_handles)
            if handle not in handles and not could_be_unidentified:
                absent.add(owner)
        elif (row.get("append_acknowledged") or owner in attempted_ids) and (
            not catalogs or (catalog and catalog not in catalogs)
        ):
            absent.add(owner)
    return absent


def record_apple_append_evidence(
    conn: sqlite3.Connection,
    playlist_id: str,
    evidence: ApplePlaylistEvidence | None = None,
) -> AppleReceiptHistory:
    """Retain positive and negative occurrence evidence until live reconciliation."""
    scope = "playlist:" + playlist_id
    snapshots = conn.execute(
        "SELECT live.snapshot_json AS baseline, public.snapshot_json AS public, "
        "pm.provider_playlist_id AS remote_id, public.latest_read_complete AS complete, "
        "w.entries_json AS intent "
        "FROM playlist_provider_map pm "
        "LEFT JOIN sync_snapshots live ON live.provider=pm.provider AND live.scope=? "
        "LEFT JOIN sync_snapshots public ON public.provider=pm.provider AND public.scope=? "
        "AND public.snapshot_hash IS NOT live.snapshot_hash "
        "LEFT JOIN pending_playlist_writes w ON w.provider=pm.provider AND w.scope=? "
        "AND w.remote_id=pm.provider_playlist_id "
        "WHERE pm.provider='apple' AND pm.playlist_id=?",
        ("live:" + scope, scope, scope, playlist_id),
    ).fetchone()
    if not snapshots or (not snapshots["public"] and evidence is None):
        return AppleReceiptHistory()

    def items(payload):
        return payload.get("items") if isinstance(payload, dict) else payload

    # A new pairing may have only its pre-POST journal and no live checkpoint.
    intent = json.loads(snapshots["intent"]) if snapshots["intent"] else {}
    checkpoint = (
        json.loads(snapshots["baseline"]) if snapshots["baseline"] else intent.get("before", [])
    )
    previous = items(checkpoint)
    if not isinstance(previous, list):
        return AppleReceiptHistory()
    previous = [row for row in previous if isinstance(row, dict)]
    appends = [
        row
        for row in previous
        if row.get("append_acknowledged") and row.get("item_id") and not row.get("library_item_id")
    ]
    # The journal predates each new GET, but can be newer than the public cache.
    # A handle observed after an uncertain POST is a possible match, never an ack.
    attempted = intent.get("append", [])
    attempted_ids = {str(row["item_id"]) for row in attempted}
    # A last-good public audit can predate this evidence tracking. Visit it
    # before the new read, even if an intervening incomplete read marked it stale.
    observations = []
    if snapshots["public"]:
        public = items(json.loads(snapshots["public"]))
        if isinstance(public, list):
            observations.append(ApplePlaylistEvidence.from_snapshot(public))
    if evidence is not None:
        observations.append(evidence)

    # A stable owner binding can predate historical handles in the checkpoint.
    checkpoint_owners = {str(row.get("item_id")) for row in previous}
    additional = []
    bindings = {}
    held = set()
    retired = set()
    for binding in conn.execute(
        "SELECT i.id, i.canonical_id, m.provider_item_id, t.catalog_id, "
        "json_extract(i.provider_item_meta_json,'$.audit_append') AS audit_append, "
        "json_extract(i.provider_item_meta_json,'$.apple_ownership_ambiguous') AS ambiguous, "
        "json_extract(i.provider_item_meta_json,'$.apple_absent_from') AS absent_from "
        "FROM playlist_items i "
        "LEFT JOIN track_provider_map t ON t.canonical_id=i.canonical_id AND t.provider='apple' "
        "LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='apple' "
        "WHERE i.playlist_id=?",
        (playlist_id,),
    ):
        owner = str(binding["id"])
        if binding["provider_item_id"]:
            bindings[owner] = apple_playlist_handle(binding, snapshots["remote_id"])
        if owner not in checkpoint_owners:
            # A cached audit append may have crossed to another service before
            # Apple acquired a live checkpoint. Legacy bindings also predate it.
            staged = json.loads(binding["audit_append"]) if binding["audit_append"] else {}
            if staged.get("provider") == "apple":
                additional.append(dict(staged, item_id=owner))
            elif bindings.get(owner):
                alias = conn.execute(
                    "SELECT catalog_id FROM track_provider_aliases "
                    "WHERE canonical_id=? AND provider='apple' AND library_item_id=?",
                    (binding["canonical_id"], bindings[owner]),
                ).fetchall()
                catalog = binding["catalog_id"] if not alias else (
                    alias[0][0] if len(alias) == 1 else None
                )
                additional.append(dict(item_id=owner, catalog_id=catalog))
        if binding["absent_from"] == snapshots["remote_id"]:
            retired.add(owner)
        if binding["ambiguous"]:
            held.add(owner)

    changed = False
    intent_changed = False
    new_holds = set()
    newly_retired = set()
    stale_public = False
    # Freeze the proof before this read retires anyone. A later reread sees the same rows.
    library_holds = _proven_apple_library_holds(conn, playlist_id)
    for observation in observations:
        attempts = attempted if observation is evidence else []
        receipts = appends + attempts
        can_retire = observation.membership_complete and (
            observation is evidence or snapshots["complete"]
        )
        missing = set()
        known = Counter()
        owners_by_handle = defaultdict(list)
        pending = Counter()
        for row in previous + attempts:
            if str(row.get("item_id")) in retired:
                continue
            catalog = row.get("catalog_id")
            handle = (
                row.get("library_item_id")
                or row.get("historical_library_item_id")
                or bindings.get(str(row.get("item_id")))
            )
            if handle:
                known[catalog, handle] += 1
                owners_by_handle[handle].append(str(row.get("item_id")))
            else:
                pending[catalog] += 1
        # An extra claimant makes the bound sibling just as uncertain as the append.
        # A subsequent singleton cannot tell which occurrence survived.
        for handle, count in observation.repeated_handles.items():
            if count > len(owners_by_handle[handle]):
                new_holds.update(owners_by_handle[handle])
        seen = Counter(observation.occurrences)
        seen_catalogs = {catalog for catalog, _ in seen}
        candidates = defaultdict(list)
        for catalog, handle in (seen - known).elements():
            candidates[catalog].append(handle)
        for row in receipts:
            owner = str(row["item_id"])
            catalog = row.get("catalog_id")
            eligible = candidates[catalog]
            if not catalog or owner in retired or owner in held or owner in new_holds:
                continue
            history = row.get("historical_library_item_id") or bindings.get(owner)
            if history:
                # A different singleton cannot take over a previously identified append.
                if (
                    observation.membership_complete
                    and any(eligible)
                    and seen[catalog, history] < known[catalog, history]
                ):
                    new_holds.add(owner)
            elif observation.unknown_catalog or catalog in observation.ambiguous_catalogs:
                new_holds.add(owner)
            elif can_retire and not eligible and catalog in seen_catalogs:
                # Only known siblings were observed. Retire the handle-less
                # append without treating that read as a deletion on its source.
                missing.add(owner)
                new_holds.add(owner)
            elif eligible and (
                not observation.membership_complete
                or pending[catalog] > 1
                or len(eligible) > 1
                or eligible[0] in observation.repeated_handles
            ):
                new_holds.add(owner)
            elif eligible and valid_library_song_id(eligible[0]):
                history = eligible[0]
            if history and not row.get("historical_library_item_id"):
                row["historical_library_item_id"] = history
                if owner in attempted_ids or not snapshots["baseline"]:
                    intent_changed = True
                else:
                    changed = True
        # The public audit predates any subsequently staged or recovered bindings.
        # Incomplete caches can retain useful positive history, but cannot end a receipt.
        if not can_retire:
            continue
        existed = previous + additional + attempts if observation is evidence else previous
        missing.update(_absent_owners(observation, existed, bindings, attempted_ids) - retired)
        # The compound handle can disagree with a bare checkpoint. That conflict
        # is not proof the saved song left, and it must not retire the other rows.
        missing.difference_update(_omitted_proven_library_owners(library_holds, observation))
        if missing:
            newly_retired.update(missing)
            retired.update(missing)
            # A failed later request may leave the old public membership on disk.
            # This evidence is saved before planning can see a YouTube handle
            # change. The plan clears that one occurrence; every other retired
            # catalog song keeps this absence.
            if observation is evidence:
                stale_public = True
    if stale_public:
        mark_snapshot_incomplete(conn, "apple", scope)
    if newly_retired:
        conn.executemany(
            "UPDATE playlist_items SET provider_item_meta_json=json_set("
            "COALESCE(provider_item_meta_json,'{}'), '$.apple_absent_from', "
            "?) WHERE playlist_id=? AND id=?",
            ((snapshots["remote_id"], playlist_id, owner) for owner in newly_retired),
        )
    if changed:
        digest, encoded = _encode_snapshot(checkpoint)
        conn.execute(
            "UPDATE sync_snapshots SET snapshot_hash=?, snapshot_json=? "
            "WHERE provider='apple' AND scope=?",
            (digest, encoded, "live:" + scope),
        )
    if intent_changed:
        conn.execute(
            "UPDATE pending_playlist_writes SET entries_json=? WHERE provider='apple' AND scope=?",
            (json.dumps(intent), scope),
        )
    conn.executemany(
        "UPDATE playlist_items SET provider_item_meta_json="
        "json_set(COALESCE(provider_item_meta_json,'{}'), '$.apple_ownership_ambiguous', "
        "json('true')) WHERE playlist_id=? AND id=?",
        ((playlist_id, owner) for owner in new_holds),
    )
    return AppleReceiptHistory(
        handles={
            str(row["item_id"]): row["historical_library_item_id"]
            for row in appends
            if row.get("historical_library_item_id") and str(row["item_id"]) not in retired
        },
        absent=retired,
    )


def _encode_snapshot(payload: Any) -> tuple[str, str]:
    safe = scrub(payload, [])
    encoded = json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return digest, encoded


def capture_split_checkpoints(conn: sqlite3.Connection, provider: str, scope: str) -> None:
    """Record split-guard checkpoints only when saving fresh, complete live observations."""
    if not scope.startswith("live:"):
        return
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='split_checkpoints'"
    ).fetchone():
        return
    conn.execute(
        """
        INSERT INTO split_checkpoints(binding_id, snapshot_id)
        SELECT m.id, s.id
        FROM sync_snapshots s
        JOIN split_guards g ON g.provider = s.provider
        JOIN track_provider_map m
          ON m.provider = g.provider AND m.canonical_id = g.canonical_id
        WHERE s.provider = ? AND s.scope = ?
          AND s.latest_read_complete = 1
          AND m.status = 'active' AND coalesce(m.catalog_id, '') != ''
        ON CONFLICT DO NOTHING
        """,
        (provider, scope),
    )


def _write_snapshot(
    conn: sqlite3.Connection,
    provider: str,
    scope: str,
    payload: Any,
    now: str,
    *,
    fresh: bool = True,
    held_videos=frozenset(),
) -> None:
    if held_videos and (provider, scope) == ("ytm", "likes"):
        # A public receipt can disagree with the live baseline. Keep the
        # old row verbatim without promoting the new read to a saved Like.
        prior = _like_checkpoint(conn, provider, scope)
        if prior:
            seen = {r.get("catalog_id") for r in payload if isinstance(r, dict)}
            carried = [
                r for r in _json_items(prior["snapshot_json"]) or ()
                if isinstance(r.get("catalog_id"), str) and r["catalog_id"] in held_videos
                and r["catalog_id"] not in seen
            ]
            payload = [*payload, *carried]
    digest, encoded = _encode_snapshot(payload)
    conn.execute(
        """
        INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json, captured_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(provider, scope) DO UPDATE SET
            snapshot_hash = excluded.snapshot_hash,
            snapshot_json = excluded.snapshot_json,
            latest_read_complete = 1,
            captured_at = excluded.captured_at
        """,
        (provider, scope, digest, encoded, now),
    )
    if fresh and scope in ("likes", "apple_library"):
        observe_shared_likes(conn, provider, scope, payload, now, held_videos=held_videos)
    if fresh and scope.startswith("live:"):
        capture_split_checkpoints(conn, provider, scope)
    if (provider, scope) == ("spotify", "live:likes"):
        # Scope.save carries outstanding holds into the replacement rows.
        conn.execute("DELETE FROM sync_snapshots WHERE provider='spotify' AND scope='veto:likes'")


def provider_maps(conn, provider=None):
    """Bindings for one provider's snapshot or a cross-provider plan."""
    maps = {
        (r["provider"], r["canonical_id"]): dict(r)
        for r in conn.execute(
            "SELECT provider,canonical_id,catalog_id,library_item_id,status "
            "FROM track_provider_map WHERE :provider IS NULL OR provider=:provider",
            {"provider": provider},
        )
    }
    # Migration 15 can replay an audit before the alias migration runs.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='track_provider_aliases'").fetchone():
        for alias in conn.execute(
            "SELECT provider,canonical_id,catalog_id,library_item_id,'active' AS status "
            "FROM track_provider_aliases WHERE :provider IS NULL OR provider=:provider",
            {"provider": provider},
        ):
            primary = maps.get((alias["provider"], alias["canonical_id"]))
            if primary:
                primary.setdefault("aliases", {})[alias["catalog_id"]] = dict(alias)
    return maps


def observed_binding(primary, catalog):
    """Use the handle of the exact observed recording, never a sibling's."""
    return primary and primary.get("aliases", {}).get(catalog, primary)


def all_bindings(maps):
    for key, primary in maps.items():
        yield key, primary
        for alias in primary.get("aliases", {}).values():
            yield key, alias


def _removal_identity(row):
    return (
        row.get("canonical_id"),
        row.get("catalog_id"),
        row.get("library_item_id"),
        row.get("item_id"),
    )


def removal_key(row):
    """Exact recording and occurrence covered by a destination receipt."""
    return json.dumps(_removal_identity(row))


def same_removal_identity(first, second):
    return _removal_identity(first) == _removal_identity(second)


def split_like_tombstones(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Only an unchanged tombstone created by the split itself is a split decision."""
    # Migration 15 can replay audits before recording history exists.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='recording_events'").fetchone():
        return {}
    # Drive the join from Likes so each tombstone probes the recording
    # history index by song and time instead of scanning the event log.
    return {
        row["canonical_id"]: row
        for row in conn.execute(
            """SELECT l.canonical_id, e.event_id, e.run_id, e.recorded_at
               FROM likes l CROSS JOIN recording_events e USING(canonical_id)
               WHERE l.is_liked=0 AND l.updated_at=l.deleted_at AND l.deleted_at=e.recorded_at
                 AND e.kind='confirmed' AND e.reason='split_release'"""
        )
    }


def spotify_saved_at(value: object) -> datetime | None:
    """Accept only complete instants. Never infer a zone or compare display strings."""
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def latest_spotify_save(*values: object) -> str | None:
    instants = (parsed for value in values if (parsed := spotify_saved_at(value)))
    latest = max(instants, default=None)
    return latest.isoformat().replace("+00:00", "Z") if latest else None


def spotify_like_evidence(track: RemoteTrack, scope: str) -> dict[str, str]:
    if track.provider == "spotify" and scope == "likes":
        if saved := latest_spotify_save(track.added_at):
            return {"added_at": saved}
    return {}


def spotify_playlist_evidence(track: RemoteTrack) -> dict[str, str]:
    """Keep the original Spotify ID for vetoes without changing the row's owner."""
    if track.provider == "spotify":
        original = track.raw_metadata.get("linked_from_id")
        if isinstance(original, str) and original.strip() and original.strip() != track.catalog_id:
            return {"linked_from_id": original.strip()}
    return {}


def carried_spotify_like(row):
    """Membership retained through an incomplete read cannot witness a loss."""
    return row.get("like_receipt_unverified") and (
        row.get("spotify_pending_copy") or row.get("spotify_unlike_veto")
    )


def pending_removals(conn, *, likes_only=False):
    """Exact pre-existing proofs. A rollback may revoke them, never grant new ones."""
    return {
        tuple(row)
        for row in conn.execute(
            "SELECT source, source_scope, destination, destination_scope, target_key, "
            "observed_key, prior_json FROM pending_removal_evidence "
            "WHERE ? = 0 OR source_scope IN ('likes','apple_library')",
            (likes_only,),
        )
    }


def _detached_mirror_copies(conn, fresh, incomplete):
    """A destination loss retires its exact owner even before a retry exists."""
    detached = set()
    for provider, name, payload in conn.execute(
        """
        SELECT s.provider, 'playlist:' || p.playlist_id, s.snapshot_json
          FROM playlists p JOIN sync_snapshots s ON s.scope='live:playlist:' || p.playlist_id
         WHERE p.sync_mode='from_ytm' AND p.deleted_at IS NULL
           AND s.provider IN ('apple','spotify')
        """
    ):
        tracks = fresh.get(provider, {}).get(name)
        if (
            tracks is None or (provider, name) in incomplete
            or getattr(tracks, "unidentifiable_count", 0)
        ):
            continue
        handles = defaultdict(set)
        for track in tracks:
            handles[track.catalog_id].add(track.library_item_id)
        saved = json.loads(payload)
        rows = saved.get("items", []) if isinstance(saved, dict) else saved
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("mirror_detached") or not row.get("item_id") or not row.get("catalog_id"):
                continue
            present = handles.get(row["catalog_id"])
            handle = row.get("library_item_id")
            if not present or (handle and handle not in present):
                detached.add((provider, "live:" + name, removal_key(row)))
    return detached


def _retire_mirror_copies(conn, detached):
    """Mark only the owner that went missing. Keep the membership baseline."""
    grouped = defaultdict(set)
    for provider, scope, key in detached:
        grouped[provider, scope].add(key)
    for (provider, scope), keys in grouped.items():
        stored = conn.execute(
            "SELECT snapshot_json FROM sync_snapshots WHERE provider=? AND scope=?",
            (provider, scope),
        ).fetchone()
        if not stored:
            continue
        payload = json.loads(stored[0])
        rows = payload.get("items", []) if isinstance(payload, dict) else payload
        for row in rows:
            if isinstance(row, dict) and removal_key(row) in keys:
                row["mirror_detached"] = True
        digest, encoded = _encode_snapshot(payload)
        conn.execute(
            "UPDATE sync_snapshots SET snapshot_hash=?, snapshot_json=? "
            "WHERE provider=? AND scope=?",
            (digest, encoded, provider, scope),
        )


def contradicted_mirror_removals(conn, fresh, incomplete=()):
    """Use individual reads to revoke old receipts even if a peer is offline.

    A returning source or a missing/replaced destination can disprove a retry
    while the group is held. This never grants a write or advances a checkpoint.
    """
    pending = {r for r in pending_removals(conn) if r[0] == "ytm" and r[1].startswith("playlist:")}
    if not pending:
        return set()
    mirrors = {
        "playlist:" + r[0]
        for r in conn.execute("SELECT playlist_id FROM playlists WHERE sync_mode='from_ytm'")
    }
    invalid = set()
    for receipt in pending:
        source, name, destination, scope, _, observed, prior = receipt
        if name != scope or name not in mirrors:
            continue
        original = json.loads(prior)
        videos = {r["catalog_id"] for r in original}
        handles = {r["library_item_id"] for r in original if r.get("library_item_id")}
        if any(
            t.catalog_id in videos or t.library_item_id in handles
            for t in fresh.get(source, {}).get(name) or ()
        ):
            invalid.add(receipt)
        tracks = fresh.get(destination, {}).get(scope)
        if (
            tracks is None or (destination, scope) in incomplete
            or getattr(tracks, "unidentifiable_count", 0)
        ):
            continue
        _, catalog, handle, _ = json.loads(observed)
        copies = [t.library_item_id for t in tracks if t.catalog_id == catalog]
        if copies != [handle]:
            invalid.add(receipt)
    return invalid


def retain_apple_fallback_losses(conn, *, playlists=(), invalidated=()):
    """Recover legacy Apple handles before planning or revoking the last receipt.

    An older interrupted run advanced the Apple checkpoint without keeping
    these handles on the tombstone. Only its exact outstanding occurrence may
    inherit them. This is a veto, never a new removal authorization.
    """
    rows = conn.execute(
        """
        SELECT r.source, r.source_scope, r.destination, r.destination_scope, r.target_key,
               r.observed_key, r.prior_json, r.source_remote, i.playlist_id, i.id, i.canonical_id
          FROM pending_removal_evidence r
          JOIN playlist_items i ON i.id=r.target_key->>'$[3]' AND i.canonical_id=r.canonical_id
          JOIN playlist_provider_map pm ON pm.playlist_id=i.playlist_id AND pm.provider='apple'
           AND pm.provider_playlist_id=r.source_remote
         WHERE r.source='apple' AND r.source_scope GLOB 'playlist:*'
           AND r.source_scope='playlist:' || i.playlist_id
           AND r.destination IN ('spotify','ytm') AND r.destination_scope=r.source_scope
           AND r.observed_key=r.target_key AND r.target_key->>'$[0]'=r.canonical_id
           AND i.deleted_at IS NOT NULL
           AND i.provider_item_meta_json->'$.apple_fallback_loss' IS NULL
        """
    )
    updates = defaultdict(set)
    for row in rows:
        # The first seven columns match the exact receipt in pending_removals.
        if row["playlist_id"] not in playlists and row[:7] not in invalidated:
            continue
        handles = {
            handle
            for prior in json.loads(row["prior_json"])
            if playlist_fallback_receipt(prior)
            and prior["canonical_id"] == row["canonical_id"]
            and _snapshot_item_id(prior) == row["id"]
            for handle in (prior.get("library_item_id"), prior.get("historical_library_item_id"))
            if valid_library_song_id(handle)
        }
        if handles:
            updates[row["id"], row["source_remote"]].update(handles)
    if not updates:
        return
    conn.executemany(
        """UPDATE playlist_items SET provider_item_meta_json=json_set(
               COALESCE(provider_item_meta_json,'{}'), '$.apple_fallback_loss', json(?))
           WHERE id=?""",
        (
            (json.dumps(dict(remote_id=remote, handles=sorted(handles))), item)
            for (item, remote), handles in updates.items()
        ),
    )


def retire_removals(conn, invalidated):
    invalidated = frozenset(invalidated)
    if any(r[0] == "apple" and r[1].startswith("playlist:") for r in invalidated):
        retain_apple_fallback_losses(conn, invalidated=invalidated)
    conn.executemany(
        "DELETE FROM pending_removal_evidence WHERE source=? AND source_scope=? "
        "AND destination=? AND destination_scope=? AND target_key=? "
        "AND observed_key=? AND prior_json=?",
        invalidated,
    )


class LikeCopies:
    """Check an identity against every row, including other recordings' handles."""

    def __init__(self, provider, name, rows, maps):
        self.provider = provider
        self.name = name
        self.maps = maps
        self.rows = {}
        self.counts = Counter()
        claimed = set()
        for row in rows or ():
            if isinstance(row, dict):
                cid = row.get("canonical_id")
                self.rows[cid] = row
                if row.get("representation"):
                    physical = (
                        row.get("binding_canonical_id"),
                        row.get("catalog_id"),
                        row.get("library_item_id"),
                    )
                    if physical in claimed:
                        self.counts["canonical_id", cid] += 1
                        continue
                    claimed.add(physical)
                self.counts.update(self._keys(row))

    def _keys(self, row):
        cid = row.get("canonical_id")
        yield "canonical_id", cid
        yield "catalog_id", row.get("catalog_id")
        handle = row.get("library_item_id")
        if handle:
            yield "library_item_id", handle
        binding = self.maps.get((self.provider, row.get("binding_canonical_id", cid)))
        binding = observed_binding(binding, row.get("catalog_id"))
        mapped = binding and binding["library_item_id"]
        if mapped and mapped != handle:
            yield "library_item_id", mapped

    def _bound(self, row):
        binding = observed_binding(
            self.maps.get((self.provider, row.get("binding_canonical_id", row["canonical_id"]))),
            row.get("catalog_id"),
        )
        handle = row.get("library_item_id")
        if (
            row.get("representation") == "detached"
            or not binding
            or not binding["catalog_id"]
            or binding["catalog_id"] != row.get("catalog_id")
            or row.get("removal_unverified")
            or row.get("like_receipt_unverified")
            or (self.name == "apple_library" and not valid_library_song_id(handle))
            or (handle and binding["library_item_id"] and handle != binding["library_item_id"])
            or (row.get("handle_from_map") and handle != binding["library_item_id"])
        ):
            return None
        if not handle and binding["library_item_id"]:
            # A source receipt relying on the map needs that same binding
            # at retry, even if the map has since lost the handle entirely.
            return dict(row, library_item_id=binding["library_item_id"], handle_from_map=True)
        return row

    def _single(self, cid):
        observed = self.rows.get(cid)
        if not observed or any(self.counts[key] != 1 for key in self._keys(observed)):
            return None
        return observed

    def unique(self, cid):
        observed = self._single(cid)
        if not observed:
            return None
        target = self._bound(observed)
        return (observed, target) if target else None

    def confirms(self, row):
        pair = self.unique(row["canonical_id"])
        return pair is not None and same_removal_identity(pair[0], row)

    def retained_spotify_save(self, cid):
        row = self._single(cid)
        return row and carried_spotify_like(row) and not row.get("removal_unverified")

    def spotify_save_time(self, cid):
        # A duplicate's last row is arbitrary. Never use its time as the
        # baseline for a later singleton or promote an unverified receipt.
        if self.unique(cid) or self.retained_spotify_save(cid):
            return self.rows[cid].get("added_at")
        return None

    def spotify_resaves(self, previous, *, splits=None):
        """A later save on the exact same copy can only disprove a removal."""
        changed = set()
        if any((copy.provider, copy.name) != ("spotify", "likes") for copy in (self, previous)):
            return changed
        for cid, row in self.rows.items():
            old = previous.rows.get(cid)
            if not cid or not old or row.get("added_at") == old.get("added_at"):
                continue
            before = spotify_saved_at(previous.spotify_save_time(cid))
            after = spotify_saved_at(row.get("added_at"))
            if not after:
                continue
            newer = before and after > before
            if not newer and splits and cid in splits and previous.unique(cid):
                # A legacy receipt may lack a save time. The split itself
                # supplies a boundary even when this plan cannot checkpoint.
                split_at = spotify_saved_at(splits[cid]["recorded_at"])
                newer = split_at and after >= split_at
            if newer and self.confirms(old):
                changed.add(cid)
        return changed

    def matches(self, cid, observed_key, target_key):
        pair = self.unique(cid)
        return (
            pair is not None
            and removal_key(pair[0]) == observed_key
            and removal_key(pair[1]) == target_key
        )

    def absent(self, row):
        """Membership only. Absence without a bound prior cannot authorize a removal."""
        return not any(self.counts[key] for key in self._keys(row))

    def lost(self, prior):
        # Check the original handle even when a Favorites GET omits it, and
        # reject a different recording now occupying that handle.
        return self._bound(prior) is not None and self.absent(prior)


def _catalog_hash(provider, catalog):
    # Match an as-yet unbound ID without persisting raw data from a failed GET.
    return hashlib.sha256(f"{provider}:{catalog}".encode()).hexdigest()


def like_write_aliases(attempts, identities, *, conn=None):
    """Other owners of a catalog ID or a handle covered by an interrupted request."""
    requested = defaultdict(dict)
    expected = defaultdict(set)
    if conn is not None:
        for p, scope in {(r["provider"], r["scope"]) for r in attempts}:
            for catalog, group in claims_for(conn, p, scope).items():
                for row in group:
                    expected[p, catalog, row["canonical_id"]].update(
                        r["canonical_id"] for r in group
                    )
                    expected[p, catalog, row["canonical_id"]].add(row["binding_canonical_id"])
    for row in attempts:
        for key in ("catalog_id", "library_item_id"):
            if row[key]:
                requested[row["provider"], key, row[key]][row["canonical_id"]] = row["catalog_id"]
    aliases, catalogs = set(), set()
    for provider, cid, catalog, handle in identities:
        for key, value in (("catalog_id", catalog), ("library_item_id", handle)):
            for original, target in requested.get((provider, key, value), {}).items():
                if (
                    cid
                    and cid != original
                    and not (catalog == target and cid in expected[provider, target, original])
                ):
                    aliases.add((original, cid))
                if catalog and catalog != target:
                    catalogs.add((original, _catalog_hash(provider, catalog)))
    return aliases, catalogs


def match_like_catalogs(catalogs, maps):
    """Pair disputed catalog fingerprints with current local owners.

    The original stays unresolved unless exactly one other recording owns the
    catalog. Callers pass stored rows and fingerprints derived in memory; this
    does not read or write the database.
    """
    aliases, unresolved = set(), set()
    owners = {digest: set() for _, digest in catalogs}
    if not owners:
        return aliases, unresolved
    for (provider, cid), row in all_bindings(maps):
        if row["catalog_id"] and (digest := _catalog_hash(provider, row["catalog_id"])) in owners:
            owners[digest].add(cid)
    for original, digest in catalogs:
        matches = owners[digest]
        aliases.update((original, cid) for cid in matches if cid != original)
        if len(matches) != 1 or original in matches:
            unresolved.add(original)
    return aliases, unresolved


def resolve_like_catalogs(conn, maps=None):
    """Follow a disputed catalog through its first match and subsequent ownership changes."""
    catalogs = conn.execute(
        "SELECT canonical_id, catalog_hash FROM pending_like_catalogs"
    ).fetchall()
    if not catalogs:
        return set(), set()
    if maps is None:
        maps = provider_maps(conn)
    return match_like_catalogs(catalogs, maps)


def _like_identities(reads, owners, claims):
    for (p, _), tracks in reads.items():
        for t in tracks:
            if getattr(t, "catalog_id", None):
                yield p, owners.get((p, t.catalog_id)), t.catalog_id, t.library_item_id
        for catalog, handle in getattr(tracks, "library_identities", ()):
            yield p, owners.get((p, catalog)), catalog, handle
    for p, catalog, handle in claims:
        yield p, owners.get((p, catalog)), catalog, handle


type _LikeReceipt = tuple[str, int, str, str]  # Canonical ID, snapshot ID, hash and capture time.


def uncheckpointed_absences(conn):
    """Latest observed losses, scoped to the original diff baseline."""
    return conn.execute(
        """
        SELECT s.provider, replace(s.scope, 'live:', ''), a.canonical_id,
               s.id, s.snapshot_hash, s.captured_at
        FROM routine_like_absences a JOIN sync_snapshots s ON s.id=a.snapshot_id
        WHERE s.scope IN ('live:likes', 'live:apple_library', 'likes', 'apple_library')
        AND (s.scope LIKE 'live:%' OR NOT EXISTS (
            SELECT 1 FROM sync_snapshots l
            WHERE l.provider=s.provider AND l.scope='live:' || s.scope
        ))
        AND (s.provider != 'apple' OR (SELECT apple_likes_mapping FROM sync_settings WHERE id=1)
             IN ('both', CASE WHEN s.scope IN ('likes', 'live:likes')
                               THEN 'favorites' ELSE 'library' END))
        """
    )


def _like_checkpoint(conn, provider, scope):
    return conn.execute(
        "SELECT id, snapshot_hash, captured_at, snapshot_json FROM sync_snapshots "
        "WHERE provider=? AND scope=?",
        (provider, scope),
    ).fetchone()


def held_ytm_like_videos(conn) -> set[str]:
    """The audit hold is never a membership checkpoint, even after a later bind."""
    row = _like_checkpoint(conn, "ytm", "held:likes")
    if not row:
        return set()
    doc = json.loads(row["snapshot_json"])
    if not (
        isinstance(doc, dict) and doc.keys() == {"videos"} and isinstance(doc["videos"], list)
        and all(isinstance(v, str) and v for v in doc["videos"])
        and _encode_snapshot(doc) == (row["snapshot_hash"], row["snapshot_json"])
    ):
        raise ValueError("Could not verify held YouTube Music Likes.")
    return set(doc["videos"])


def held_ytm_like_owners(conn, videos=None) -> set[str]:
    """Resolve vetoes against current bindings, including aliases and shared releases."""
    from music_brain.matching.recording_groups import group_track_ids

    if videos is None:
        videos = held_ytm_like_videos(conn)
    if not videos:
        return set()
    owners = {
        cid for cid, in conn.execute(
            """WITH videos AS (SELECT value FROM json_each(?)),
                    claims AS (SELECT * FROM like_fallback_claims
                               WHERE provider='ytm' AND scope='likes'
                                 AND physical_catalog_id IN videos),
                    bindings AS (SELECT canonical_id FROM track_provider_bindings
                                 WHERE provider='ytm' AND catalog_id IN videos)
               SELECT canonical_id FROM bindings
               UNION SELECT logical_canonical_id FROM claims
               UNION SELECT binding_canonical_id FROM claims
               UNION SELECT canonical_id FROM track_provider_fallbacks
                     WHERE provider='ytm' AND via_canonical_id IN bindings""",
            (json.dumps(sorted(videos)),),
        )
    }
    # A reassigned video can also veto a loss on the old owner. No historical
    # row can establish a new binding, even when its old ID still exists.
    for payload, in conn.execute(
        "SELECT snapshot_json FROM sync_snapshots WHERE provider='ytm' "
        "AND scope IN ('likes','live:likes')"
    ):
        owners.update(
            owner for r in _json_items(payload) or ()
            if isinstance(r.get("catalog_id"), str) and r["catalog_id"] in videos
            for owner in (r.get("canonical_id"), r.get("binding_canonical_id"))
            if isinstance(owner, str) and owner
        )
    return group_track_ids(conn, *owners) if owners else set()


def _spotify_veto_state(conn) -> tuple[dict[str, str], set[str]]:
    """Read provisional vetoes for exactly this live checkpoint.

    An audit, partial read or rejected guard may revoke a removal without
    advancing live membership. Keep the reason distinct from an ambiguous
    copy or an addition on another service in contradicted_like_receipts.
    """
    row = conn.execute(
        "SELECT s.id, s.snapshot_hash, s.captured_at, v.snapshot_json "
        "FROM sync_snapshots s JOIN sync_snapshots v ON v.provider=s.provider "
        "WHERE s.provider='spotify' AND s.scope='live:likes' AND v.scope='veto:likes'"
    ).fetchone()
    if row:
        payload = json.loads(row["snapshot_json"])
        if payload["checkpoint"] == list(row[:3]):
            return payload["saves"], set(payload.get("absent", ()))
    return {}, set()


def spotify_time_vetoes(conn, *, present_only=False) -> dict[str, str]:
    saves, absent = _spotify_veto_state(conn)
    if present_only:
        return {cid: stamp for cid, stamp in saves.items() if cid not in absent}
    return saves


@dataclass
class LikeRevocations:
    """Only revoke. Neither an audit nor a failed provider can grant a removal."""

    # The planner also carries contradicted playlist proofs through this set.
    # Only the Likes subset participates in LikeCopies and Spotify vetoes.
    invalidated: set[tuple] = field(default_factory=set)
    detached_mirrors: set[tuple] = field(default_factory=set)
    catalog_only: set[tuple] = field(default_factory=set)
    aliases: set[tuple[str, str]] = field(default_factory=set)
    catalogs: set[tuple[str, str]] = field(default_factory=set)
    # Only an actual absence makes a later observation a re-like. A receipt
    # invalidated by another service's addition cannot itself prove a loss.
    checkpoints: dict[_LikeReceipt, bool] = field(default_factory=dict)
    # A positive read ends a routine absence. It never reinstates the old
    # receipt or authorizes a retry, which is why these changes are separate.
    absences: dict[_LikeReceipt, bool] = field(default_factory=dict)
    conflicts: dict[_LikeReceipt, int | None] = field(default_factory=dict)
    spotify_resaves: dict[_LikeReceipt, str] = field(default_factory=dict)
    # A revoked receipt stays revoked. Separately order complete absences
    # and exact returns while a Spotify save awaits a live checkpoint.
    spotify_absences: dict[_LikeReceipt, bool] = field(default_factory=dict)

    def __bool__(self):
        return bool(
            self.invalidated
            or self.detached_mirrors
            or self.catalog_only
            or self.checkpoints
            or self.absences
            or self.conflicts
            or self.aliases
            or self.catalogs
            or self.spotify_resaves
            or self.spotify_absences
        )

    def _holds(self, conn, receipt):
        held = dict(
            conn.execute(
                "SELECT canonical_id, observed_absent FROM contradicted_like_receipts "
                "WHERE snapshot_id=?",
                (receipt[0],),
            )
        )
        # Confirmation passes can share this object before either pass commits.
        held.update(
            (key[0], absent) for key, absent in self.checkpoints.items() if key[1:] == receipt
        )
        return held

    def _revoke_other_copies(self, conn, origin, added, audited_at):
        # A fresh Like wins a simultaneous loss even if its provider then
        # fails and is excluded from planning. Invalidate only existing
        # destination receipts, including when no retry has been staged yet.
        if not added:
            return
        for snapshot in conn.execute(
            "SELECT id, snapshot_hash, captured_at, snapshot_json FROM sync_snapshots "
            "WHERE scope IN ('live:likes', 'live:apple_library') AND id IS NOT ? "
            "AND (? IS NULL OR captured_at < ?)",
            (origin, audited_at, audited_at),
        ):
            receipt = snapshot["id"], snapshot["snapshot_hash"], snapshot["captured_at"]
            wanted = added - self._holds(conn, receipt).keys()
            if not wanted:
                continue
            for row in _like_rows(snapshot["snapshot_json"]) or ():
                if isinstance(row, dict) and row.get("canonical_id") in wanted:
                    self.checkpoints[row["canonical_id"], *receipt] = False

    def _check_live(self, conn, current, complete, changes, protected):
        provider, name = current.provider, current.name
        snapshot = _like_checkpoint(conn, provider, "live:" + name)
        prior = snapshot and _like_rows(snapshot["snapshot_json"])
        if changes is not None:
            from music_brain.sync.snapshots import resolve_snapshot_ids

            # The ordinary diff can use a public fallback or an unverified
            # checkpoint. Observe against that same baseline and its current
            # catalog owners, independently of any permission to retry.
            base = snapshot or _like_checkpoint(conn, provider, name)
            rows = prior if snapshot else base and _like_rows(base["snapshot_json"])
            if rows is not None:
                missing, gained = changes
                receipt = base["id"], base["snapshot_hash"], base["captured_at"]
                baseline = set(resolve_snapshot_ids(conn, provider, rows)) - {None}
                if complete:
                    missing.update((cid, *receipt) for cid in baseline - current.rows.keys())
                gained.update((cid, *receipt) for cid in current.rows.keys() - baseline - {None})
        if prior is None:
            # Without a live baseline, an observed Like could itself be new.
            # Do not turn it into permission to remove an older copy.
            return None, current.rows.keys() - {None}, set()
        previous = {
            r["canonical_id"]: r
            for r in prior
            if isinstance(r, dict)
            and r.get("canonical_id")
            and not r.get("like_receipt_unverified")
        }
        receipt = snapshot["id"], snapshot["snapshot_hash"], snapshot["captured_at"]
        held = self._holds(conn, receipt)
        resaved = set()
        if (provider, name) == ("spotify", "likes"):
            copies = LikeCopies(provider, name, prior, current.maps)
            # A carried save cannot prove a removal. Its exact return also
            # isn't a fresh add that could cancel another provider's retry.
            for cid in copies.rows.keys() - previous.keys():
                row = copies.rows[cid]
                if (
                    cid
                    and copies.retained_spotify_save(cid)
                    and (cid not in current.rows or current.confirms(row))
                ):
                    previous[cid] = row
            resaved = current.spotify_resaves(copies, splits=split_like_tombstones(conn))
            persisted, absent = _spotify_veto_state(conn)
            for cid in resaved:
                key = (cid, *receipt)
                old = self.spotify_resaves.get(key, persisted.get(cid))
                latest = latest_spotify_save(old, current.rows[cid]["added_at"])
                if latest and latest != old:
                    self.spotify_resaves[key] = latest
            # The veto may already be on a carried live row. After a
            # confirmed absence, an exact return renews retention even if
            # Spotify omits the time or repeats it. Never renew the receipt.
            for cid, lost in held.items():
                row = previous.get(cid)
                if (
                    lost
                    and cid not in persisted
                    and row
                    and row.get("spotify_unlike_veto")
                    and current.confirms(row)
                    and (stamp := latest_spotify_save(copies.spotify_save_time(cid)))
                ):
                    self.spotify_resaves.setdefault((cid, *receipt), stamp)
            for cid in persisted.keys() | resaved:
                key = (cid, *receipt)
                missing = self.spotify_absences.get(key, cid in absent)
                if missing and cid in previous and current.confirms(previous[cid]):
                    self.spotify_absences[key] = False
                elif not missing and complete and cid not in current.rows:
                    self.spotify_absences[key] = True
        for cid, row in previous.items():
            if cid in protected or (not complete and cid not in current.rows):
                continue
            if cid not in current.rows and not held.get(cid):
                self.checkpoints[cid, *receipt] = True
            elif cid not in held and (cid in resaved or not current.confirms(row)):
                self.checkpoints[cid, *receipt] = False
        # A re-like can follow an observed absence even when the old snapshot
        # couldn't advance. Protect it before and after a retry is created.
        added = current.rows.keys() - previous.keys() - {None}
        added.update(cid for cid, absent in held.items() if absent and cid in current.rows)
        return snapshot["id"], added, resaved

    def observe_copies(
        self,
        conn,
        current,
        pending,
        *,
        audited_at=None,
        complete=True,
        configured=True,
        changes=None,
        protected=frozenset(),
    ):
        scope = current.provider, current.name
        origin, reliked, resaved = self._check_live(conn, current, complete, changes, protected)
        by_recording = defaultdict(list)
        for receipt in pending:
            source, src_name, dest, dest_name, target_key, observed_key, prior_json = receipt
            cid = json.loads(target_key)[0]
            if cid in protected and cid not in current.rows:
                continue
            by_recording[cid].append(receipt)
            if scope == (source, src_name):
                # The witness itself proves a previous absence, even if its
                # checkpoint was removed or replaced since the original run.
                if cid in current.rows:
                    self.invalidated.add(receipt)
                    reliked.add(cid)
                elif complete:
                    prior = json.loads(prior_json)[0]
                    # An empty library cannot confirm a retry, but it does not
                    # contradict a catalog-only requirement to recheck the loss.
                    if not prior.get("catalog_retry_only"):
                        if not current.rows:
                            self.catalog_only.add(receipt)
                        elif not current.lost(prior):
                            self.invalidated.add(receipt)
            if (
                scope == (dest, dest_name)
                and (complete or cid in current.rows)
                and (cid in resaved or not current.matches(cid, observed_key, target_key))
            ):
                self.invalidated.add(receipt)
        # An inactive Apple list can disprove its own receipts if the user
        # switches back. Only a configured list can override another service.
        if not configured:
            return
        self._revoke_other_copies(conn, origin, reliked, audited_at)
        for cid in reliked & by_recording.keys():
            self.invalidated.update(by_recording[cid])

    def observe(self, conn, fresh, *, incomplete=frozenset(), aliases_only=False, claims=()):
        if not aliases_only:
            self.detached_mirrors.update(_detached_mirror_copies(conn, fresh, incomplete))
            self.invalidated.update(contradicted_mirror_removals(conn, fresh, incomplete))
        reads = {
            (p, name): tracks
            for p, scopes in fresh.items()
            for name, tracks in scopes.items()
            if name in ("likes", "apple_library") and tracks is not None
        }
        if not reads:
            return
        attempts = conn.execute("SELECT * FROM pending_like_writes").fetchall()
        if aliases_only and not attempts:
            return
        # Consult existing bindings directly. In particular, a read hidden
        # from the planner must not index new songs or update library handles.
        maps = provider_maps(conn)
        owners = {(p, m["catalog_id"]): cid for (p, cid), m in all_bindings(maps)}
        # Even a failed or partial read may expose a reused handle. Never
        # index partial metadata or treat a library identity as a Favorite.
        if attempts:
            aliases, catalogs = like_write_aliases(
                attempts, _like_identities(reads, owners, claims), conn=conn
            )
            bound, _ = resolve_like_catalogs(conn, maps)
            self.aliases.update(
                (aliases | bound)
                - {tuple(r) for r in conn.execute("SELECT * FROM pending_like_aliases")}
            )
            self.catalogs.update(
                catalogs - {tuple(r) for r in conn.execute("SELECT * FROM pending_like_catalogs")}
            )
        if aliases_only:
            return
        pending = pending_removals(conn, likes_only=True)
        # A rejected plan or an excluded copy may still have a positive
        # checkpoint after a complete read saw the recording disappear.
        absent = defaultdict(set)
        for p, name, cid, *receipt in uncheckpointed_absences(conn):
            absent[p, name].add((cid, *receipt))
        missing, returned, gained = set(), set(), set()
        for (p, name), tracks in reads.items():
            current = LikeCopies(
                p,
                name,
                project_likes(
                    conn,
                    p,
                    name,
                    [
                        dict(
                            canonical_id=owners.get((p, t.catalog_id)),
                            catalog_id=t.catalog_id,
                            library_item_id=t.library_item_id,
                            removal_unverified=t.raw_metadata.get("removal_unverified"),
                            **spotify_like_evidence(t, name),
                        )
                        for t in tracks
                        if getattr(t, "catalog_id", None)
                    ],
                ),
                maps,
            )
            complete = (
                (p, name) not in incomplete
                and not getattr(tracks, "unidentifiable_count", 0)
                and not getattr(tracks, "ytm_header_gap", 0)
            )
            self.observe_copies(
                conn, current, pending, complete=complete, changes=(missing, gained)
            )
            # Identifiable positives can veto a removal even in a partial read.
            returned.update(key for key in absent[p, name] if key[0] in current.rows)

        earlier = {key for keys in absent.values() for key in keys}
        self.absences.update(dict.fromkeys(missing - earlier, True))
        # A positive ends this absence immediately. A later independent loss
        # must not look simultaneous just because no checkpoint could advance.
        self.absences.update(dict.fromkeys(returned, False))
        if returned or gained:
            losses = {cid for cid, *_ in (earlier | missing) - returned}
            # If a real add disappears from the next plan, its competing
            # loss cannot win by default, even after a rejected final read.
            self.conflicts.update((key, key[1]) for key in gained if key[0] in losses)
            self.conflicts.update((key, None) for key in returned if key[0] in losses)

    def save_aliases(self, conn):
        if self.catalogs:
            conn.executemany(
                "INSERT OR IGNORE INTO pending_like_catalogs VALUES (?,?)", self.catalogs
            )
        if self.aliases:
            conn.executemany(
                "INSERT OR IGNORE INTO pending_like_aliases VALUES (?,?)", self.aliases
            )

    def save(self, conn, *, spotify_saves_only=False):
        self.save_aliases(conn)
        if not spotify_saves_only:
            _retire_mirror_copies(conn, self.detached_mirrors)
        invalidated, checkpoints = self.invalidated, self.checkpoints
        if spotify_saves_only:
            # Manual refreshes have no routine guard. Publish only the exact
            # Spotify vetoes before staging, even if the safety limit rejects it.
            ids = {key[0] for key in self.spotify_resaves}
            invalidated = {
                r
                for r in invalidated
                if r[2:4] == ("spotify", "likes") and json.loads(r[4])[0] in ids
            }
            checkpoints = dict.fromkeys(self.spotify_resaves, False)
        if self.catalog_only and not spotify_saves_only:
            # The first pass may already have downgraded the clone. Only
            # weaken an identical outstanding proof in the live database.
            conn.executemany(
                """UPDATE pending_removal_evidence
                   SET prior_json=json_set(prior_json, '$[0].catalog_retry_only', json('true'))
                   WHERE source=? AND source_scope=? AND destination=? AND destination_scope=?
                   AND target_key=? AND observed_key=? AND prior_json=?""",
                self.catalog_only - invalidated,
            )
        retire_removals(conn, invalidated)
        if not spotify_saves_only and self.absences:
            conn.executemany(
                "INSERT OR IGNORE INTO routine_like_absences(snapshot_id, canonical_id) "
                "SELECT id, ? FROM sync_snapshots WHERE id=? AND snapshot_hash=? AND captured_at=?",
                (key for key, missing in self.absences.items() if missing),
            )
            conn.executemany(
                "DELETE FROM routine_like_absences WHERE canonical_id=? AND snapshot_id IN "
                "(SELECT id FROM sync_snapshots WHERE id=? AND snapshot_hash=? AND captured_at=?)",
                (key for key, missing in self.absences.items() if not missing),
            )
        if not spotify_saves_only and self.conflicts:
            # Public observations can predate the first local Like, or the
            # song may already be tombstoned. Never create a Like here.
            conn.executemany(
                "INSERT INTO routine_like_conflicts(canonical_id, gain_snapshot_id) "
                "SELECT canonical_id, ? FROM tracks WHERE canonical_id=? "
                "AND EXISTS (SELECT 1 FROM sync_snapshots "
                "WHERE id=? AND snapshot_hash=? AND captured_at=?) "
                "ON CONFLICT(canonical_id) DO UPDATE SET gain_snapshot_id=NULL "
                "WHERE excluded.gain_snapshot_id IS NULL",
                ((gain, *key) for key, gain in self.conflicts.items()),
            )
        # A checkpoint could have been replaced since the clone was made.
        conn.executemany(
            "INSERT INTO contradicted_like_receipts(snapshot_id, observed_absent, canonical_id) "
            "SELECT id, ?, ? FROM sync_snapshots WHERE id=? AND snapshot_hash=? AND captured_at=? "
            "ON CONFLICT(snapshot_id, canonical_id) DO UPDATE SET observed_absent=1 "
            "WHERE excluded.observed_absent=1",
            ((absent, *key) for key, absent in checkpoints.items()),
        )
        if not self.spotify_resaves and not self.spotify_absences:
            return
        live = conn.execute(
            "SELECT id, snapshot_hash, captured_at FROM sync_snapshots "
            "WHERE provider='spotify' AND scope='live:likes'"
        ).fetchone()
        if not live:
            return
        saves = {k[0]: v for k, v in self.spotify_resaves.items() if k[1:] == tuple(live)}
        changes = {
            k[0]: missing
            for k, missing in self.spotify_absences.items()
            if k[1:] == tuple(live) and (not spotify_saves_only or k[0] in saves)
        }
        if saves or changes:
            persisted, absent = _spotify_veto_state(conn)
            for cid, timestamp in persisted.items():
                saves[cid] = latest_spotify_save(saves.get(cid), timestamp)
            absent = sorted(cid for cid in saves if changes.get(cid, cid in absent))
            _write_snapshot(
                conn,
                "spotify",
                "veto:likes",
                {"checkpoint": list(live), "saves": saves, "absent": absent},
                utcnow(),
            )


def _like_rows(payload):
    try:
        rows = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    return rows if isinstance(rows, list) else None


def pending_like_handles(db: Database, provider: str) -> set[str]:
    with db.connect() as conn:
        return {
            r[0]
            for r in conn.execute(
                "SELECT library_item_id FROM pending_like_writes "
                "WHERE provider=? AND library_item_id IS NOT NULL",
                (provider,),
            )
        }


async def record_audit_like_claims(
    db: Database,
    store: SecretsStore,
    provider: str,
    generation: str | None,
    pairs: set[tuple[str, str]],
) -> None:
    """A later page or sibling failure must not discard a disputed Likes identity."""
    if not pairs:
        return

    def identities(conn):
        # Only look up disputed IDs, even on a large, many-page audit. A
        # missing binding still needs a fingerprint for a future match.
        for catalog, handle in pairs:
            owners = conn.execute(
                "SELECT canonical_id FROM track_provider_bindings "
                "WHERE provider=? AND catalog_id=?",
                (provider, catalog),
            ).fetchall()
            for (owner,) in owners or [(None,)]:
                yield provider, owner, catalog, handle

    def commit(_current):
        with db.transaction(immediate=True) as conn:
            attempts = conn.execute(
                "SELECT * FROM pending_like_writes WHERE provider=?", (provider,)
            ).fetchall()
            aliases, catalogs = like_write_aliases(attempts, identities(conn), conn=conn)
            LikeRevocations(aliases=aliases, catalogs=catalogs).save_aliases(conn)

    await run_if_current(
        provider=provider, store=store, expected_generation=generation, commit=commit
    )


def audited_like_owners(conn, dumps):
    """Protect disputed bindings before an audit can reassign or drop them."""
    # Older databases can record audits before migration 16 installs the journal.
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_like_writes'"
    ).fetchone():
        return set()
    observations = {
        p: {"likes": dump.liked_tracks, "apple_library": dump.extra_library_tracks}
        for p, dump in dumps.items()
    }
    aliases = LikeRevocations()
    claims = (
        (p, catalog, handle)
        for p, dump in dumps.items()
        for catalog, handle in dump.like_identities
    )
    aliases.observe(conn, observations, aliases_only=True, claims=claims)
    aliases.save_aliases(conn)
    return {
        row[0]
        for row in conn.execute(
            "SELECT canonical_id FROM pending_like_writes "
            "UNION SELECT alias_id FROM pending_like_aliases"
        )
    }


def revoke_audited_mirrors(conn, observed_playlists):
    _retire_mirror_copies(conn, _detached_mirror_copies(conn, observed_playlists, ()))
    retire_removals(conn, contradicted_mirror_removals(conn, observed_playlists))


def revoke_audited_likes(conn, *, captured_at=None):
    """Use newer complete audits only to disprove older live or pending receipts."""
    audits = conn.execute(
        """
        SELECT p.provider, p.scope, p.snapshot_json, p.captured_at,
               p.provider != 'apple' OR (SELECT apple_likes_mapping FROM sync_settings WHERE id=1)
                  IN ('both', CASE p.scope WHEN 'likes' THEN 'favorites' ELSE 'library' END)
                  AS configured
        FROM sync_snapshots p LEFT JOIN sync_snapshots live
            ON live.provider=p.provider AND live.scope='live:' || p.scope
        WHERE p.scope IN ('likes','apple_library') AND p.latest_read_complete
            AND (:captured_at IS NULL OR p.captured_at=:captured_at)
            AND (p.captured_at > live.captured_at OR (live.id IS NULL AND (
                EXISTS (SELECT 1 FROM pending_removal_evidence
                        WHERE source_scope IN ('likes','apple_library'))
                OR EXISTS (SELECT 1 FROM sync_snapshots older
                           WHERE older.scope IN ('live:likes','live:apple_library')
                           AND older.captured_at < p.captured_at)
            )))
        """,
        {"captured_at": captured_at},
    ).fetchall()
    if not audits:
        return
    # A legacy writer can record the audit before migration 15 creates the
    # receipt table. The migration replays that last complete observation.
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='contradicted_like_receipts'"
    ).fetchone():
        return
    maps = provider_maps(conn)
    revoked = LikeRevocations()
    pending = pending_removals(conn, likes_only=True)
    for provider, name, payload, audited_at, configured in audits:
        rows = _like_rows(payload)
        if rows is not None:
            protected = set()
            if (provider, name) == ("ytm", "likes") and (videos := held_ytm_like_videos(conn)):
                # Carried receipts cannot prove a gain. An independently observed
                # song on the same owner can still disprove a pending removal.
                protected = held_ytm_like_owners(conn, videos)
                rows = [
                    r for r in rows if isinstance(r, dict) and r.get("catalog_id") not in videos
                ]
            current = LikeCopies(provider, name, rows, maps)
            revoked.observe_copies(
                conn, current, pending, audited_at=audited_at, configured=configured,
                protected=protected,
            )
    revoked.save(conn)
