"""Confirm a reviewed, strictly additive Spotify saved-tracks delta locally.

The caller verifies the complete fresh read, account/generation, historical
baselines and catalog match, and stages the reviewed bindings before planning.
This module neither discovers bindings nor refreshes coverage of old receipts.
"""

import hashlib
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass

from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _catalog_hash, latest_spotify_save, spotify_saved_at
from music_brain.matching.merge_state import _replace_snapshot
from music_brain.matching.reviews import _has_origin_conflict, _PendingSlotIndex
from music_brain.matching.uploads import restricted_video_owners
from music_brain.sync.catalog_disappearance import account_market
from music_brain.sync.known_ids import _catalog_holds, _facts, _same_release
from music_brain.sync.ytm_like_evidence import _blocked, _digest, _document
from music_brain.sync.ytm_unlikes import _ordinary, _primary


class PositiveLikesError(ValueError):
    """The read or stored evidence cannot support this exact confirmation."""


@dataclass(frozen=True, slots=True)
class Receipt:
    canonical_id: str
    catalog_id: str
    added_at: str
    library_item_id: None = None


@dataclass(frozen=True, slots=True)
class PositiveLikesPlan:
    receipts: tuple[Receipt, ...]
    incoming: tuple[str, ...]
    revision: str


def _checkpoints(conn):
    snapshots = conn.execute(
        """SELECT id,scope,captured_at,snapshot_hash,snapshot_json FROM sync_snapshots
           WHERE provider='spotify' AND scope IN ('likes','live:likes','veto:likes')
           AND (scope='veto:likes' OR (latest_read_complete=1 AND json_valid(snapshot_json)))
           ORDER BY scope"""
    ).fetchall()
    # A separate veto is pinned to the old live hash. Even leaving its row
    # untouched would invalidate it. Only a full reconciliation may handle it.
    if [s[1] for s in snapshots] != ["likes", "live:likes"]:
        raise PositiveLikesError("Need both complete Spotify checkpoints without a separate veto.")
    raw = snapshots[0][4]
    if (
        not isinstance(raw, str) or raw != snapshots[1][4]
        or any(s[3] != hashlib.sha256(raw.encode()).hexdigest() for s in snapshots)
        or not isinstance(rows := _document(raw), list) or not rows
        or not all(
            isinstance(r, dict) and isinstance(r.get("catalog_id"), str) and r["catalog_id"].strip()
            for r in rows
        )
    ):
        raise PositiveLikesError("Invalid or divergent Spotify checkpoints.")
    return tuple(s[:4] for s in snapshots), rows


def _markers(conn):
    # _replace_snapshot restores the rows affected by both replacement
    # triggers. Check the result too, including pointers that could become NULL.
    return tuple(
        tuple(map(tuple, conn.execute(query)))
        for query in (
            "SELECT * FROM contradicted_like_receipts ORDER BY snapshot_id, canonical_id",
            "SELECT * FROM routine_like_absences ORDER BY snapshot_id, canonical_id",
            "SELECT * FROM routine_like_conflicts ORDER BY canonical_id",
            "SELECT * FROM split_checkpoints ORDER BY snapshot_id, binding_id",
        )
    )


def _guard_targets(conn, approved, incoming):
    # A nonabsence dispute still protects that exact peer receipt.
    # It cannot supply evidence for a local gain. For a previously liked
    # owner, only the independent Spotify read supplies the new receipt.
    existing = set(approved.values()).difference(incoming)
    exemptions = {
        (sid, cid)
        for sid, cid in conn.execute(
            """SELECT r.snapshot_id,r.canonical_id FROM contradicted_like_receipts r
               JOIN sync_snapshots s ON s.id=r.snapshot_id JOIN likes l USING(canonical_id)
               WHERE s.provider='apple' AND s.scope='live:likes' AND r.observed_absent=0
                 AND l.is_liked=1 AND l.deleted_at IS NULL"""
        )
        if cid in existing
    }
    blocked, _ = _blocked(conn, exemptions)
    pending = _PendingSlotIndex.from_conn(conn)
    blocked.update(restricted_video_owners(conn).values(), pending.pending_tracks)
    blocked.update(r[0] for r in conn.execute(
        """SELECT canonical_id FROM pending_like_writes UNION ALL
           SELECT alias_id FROM pending_like_aliases UNION ALL
           SELECT canonical_id FROM track_provider_map WHERE status='needs_review'"""
    ))
    held = _catalog_holds(conn)
    # A removal decided on another service can still reserve this Spotify
    # copy. Its source catalog ID alone does not identify the destination.
    for target, in conn.execute(
        """SELECT target_json FROM shared_like_resolutions
           WHERE destination='spotify' AND target_json IS NOT NULL"""
    ):
        prior = _document(target)
        if (
            not isinstance(prior, dict)
            or not isinstance(prior.get("catalog_id"), str)
            or prior["catalog_id"] in approved
            or any(prior.get(k) in approved.values() for k in (
                "canonical_id", "binding_canonical_id", "logical_canonical_id"
            ))
        ):
            raise PositiveLikesError("A pending Spotify resolution conflicts with this batch.")
    for catalog, cid in approved.items():
        if (
            cid in blocked or ("spotify", catalog) in held
            or _has_origin_conflict(conn, cid, whole=True)
            or ("spotify", catalog) in pending.recording_refs
            or _catalog_hash("spotify", catalog) in pending.pending_copies
            or conn.execute(
                """SELECT 1 FROM like_fallback_claims
                   WHERE provider='spotify' AND physical_catalog_id=:catalog
                   UNION ALL SELECT 1 FROM shared_like_resolutions
                   WHERE provider='spotify' AND physical_catalog_id=:catalog
                   UNION ALL SELECT 1 FROM pending_removal_evidence
                   WHERE (source='spotify' AND source_scope='likes'
                          AND prior_json->>'$[0].catalog_id'=:catalog)
                      OR (destination='spotify' AND destination_scope='likes'
                          AND (observed_key->>'$[1]'=:catalog OR target_key->>'$[1]'=:catalog))""",
                {"catalog": catalog},
            ).fetchone()
        ):
            raise PositiveLikesError("A target has competing claims or an unresolved hold.")


def _same_owner(metadata, cid, catalog):
    # A stored response may wrap the normalized observation (and its
    # attributes). Only follow track envelopes, never album or artist IDs.
    remaining = [metadata]
    while remaining:
        part = remaining.pop()
        if not _ordinary(part, "spotify", cid, catalog, None):
            return False
        remaining.extend(part[k] for k in ("raw_metadata", "attributes") if k in part)
    return True


def _target(conn, track, cid, market):
    catalog = track.catalog_id
    owner = conn.execute(
        """SELECT * FROM tracks WHERE canonical_id=? AND coalesce(source_type,'catalog')='catalog'
           AND local_file_path IS NULL""", (cid,)
    ).fetchone()
    # Checks primary identity, aliases, inactive reservations and exclusions.
    slot = _primary(conn, cid, "spotify", catalog)
    if not owner or not slot or slot["library_item_id"] is not None:
        raise PositiveLikesError("Need a single active public Spotify primary.")
    raw = _document(slot["raw_json"])
    observed = track.model_dump()
    saved = _facts(raw, "spotify", catalog, market)
    fresh = _facts(observed, "spotify", catalog, market)
    stamp = latest_spotify_save(track.added_at)
    if (
        not stamp or not saved or not fresh or not track.duration_ms
        or not _same_owner(raw, cid, catalog) or not _same_owner(track.raw_metadata, cid, catalog)
        or not all(label.strip() for label in (track.title, track.artist, track.album))
        or any(f["media"] == "video" or f["playable"] is False for f in (saved, fresh))
        or not _same_release(fresh, saved)
    ):
        raise PositiveLikesError("Missing or contradictory Spotify save evidence.")
    return Receipt(cid, catalog, stamp), (tuple(owner), tuple(slot), observed)


def _inspect(conn, observations, approved, incoming):
    owners = set(approved.values())
    if (
        not approved or len(owners) != len(approved) or not set(incoming) <= owners
        or not all(isinstance(s, str) and s and s == s.strip() for s in (*approved, *owners))
        or getattr(observations, "unidentifiable_count", 0)
    ):
        raise PositiveLikesError("Need distinct approvals and a complete saved-tracks read.")
    checkpoints, rows = _checkpoints(conn)
    old = {r["catalog_id"] for r in rows}
    seen = set()
    targets = []
    for track in observations:
        if (
            not isinstance(track, RemoteTrack) or track.provider != "spotify"
            or track.library_item_id is not None or track.catalog_id in seen
        ):
            raise PositiveLikesError("Invalid or duplicated Spotify observation.")
        meta = track.raw_metadata
        if any(
            isinstance(meta.get(key), str) and meta[key] in approved
            and (key == "linked_from_id" or meta[key] != track.catalog_id)
            for key in ("id", "catalog_id", "linked_from_id")
        ):
            raise PositiveLikesError("A second observation claims an approved Spotify ID.")
        seen.add(track.catalog_id)
        if track.catalog_id in approved:
            targets.append(track)
    if seen != old.union(approved):
        raise PositiveLikesError("Spotify membership changed outside the approved additions.")

    _guard_targets(conn, approved, incoming)
    market = account_market(conn, "spotify")
    receipts, evidence = [], []
    for track in targets:
        receipt, identity = _target(conn, track, approved[track.catalog_id], market)
        receipts.append(receipt)
        evidence.append(identity)

    # Allow a replay only if the entire batch is already confirmed exactly.
    # A different copy of an owner, even as a fallback, cannot become exact.
    previous = [
        r for r in rows if r["catalog_id"] in approved or r.get("canonical_id") in owners
        or r.get("binding_canonical_id") in owners or r.get("logical_canonical_id") in owners
        or r.get("linked_from_id") in approved
    ]
    if previous and previous != [asdict(r) for r in receipts]:
        raise PositiveLikesError("Existing receipts conflict with the approved batch.")

    gains = []
    for receipt in receipts:
        cid = receipt.canonical_id
        local = conn.execute("SELECT * FROM likes WHERE canonical_id=?", (cid,)).fetchone()
        if local is None:
            gains.append(cid)
        elif not local["is_liked"] or local["deleted_at"] is not None:
            raise PositiveLikesError("Cannot revive an unliked recording.")
        else:
            evidence.append(tuple(local))
    if set(gains) != (set() if previous else set(incoming)):
        raise PositiveLikesError("Local gains differ from the approved set.")
    markers = _markers(conn)
    revision = _digest((checkpoints, markers, evidence, sorted(incoming)))
    result = PositiveLikesPlan(() if previous else tuple(receipts), tuple(gains), revision)
    return result, checkpoints, rows, markers


def plan(
    conn: sqlite3.Connection, *, observations: Sequence[RemoteTrack],
    approved: Mapping[str, str], incoming: Collection[str],
) -> PositiveLikesPlan:
    """Read only. Approvals map Spotify IDs to canonical IDs. Gains are canonical IDs."""
    return _inspect(conn, observations, approved, incoming)[0]


def apply(
    conn: sqlite3.Connection, *, observations: Sequence[RemoteTrack],
    approved: Mapping[str, str], incoming: Collection[str], expected: PositiveLikesPlan, now: str,
) -> PositiveLikesPlan:
    """Recheck and apply inside the caller's BEGIN IMMEDIATE, without committing it."""
    if not conn.in_transaction or not spotify_saved_at(now):
        raise PositiveLikesError("Need an active transaction and an explicit timestamp.")
    conn.execute("SAVEPOINT positive_likes")
    try:
        actual, checkpoints, rows, markers = _inspect(conn, observations, approved, incoming)
        if actual != expected:
            raise PositiveLikesError("Spotify confirmation plan changed.")
        if actual.receipts:
            # As in live reconciliation, updated_at records the local gain.
            # The remote save time belongs to the Spotify receipt.
            inserted = conn.executemany(
                "INSERT INTO likes(canonical_id,is_liked,updated_at) VALUES (?,1,?)",
                ((cid, now) for cid in actual.incoming),
            )
            if inserted.rowcount != len(actual.incoming):
                raise PositiveLikesError("A local Like was not inserted.")
            rows.extend(asdict(r) for r in actual.receipts)
            for sid, *_ in checkpoints:
                _replace_snapshot(conn, sid, rows)
            after, saved = _checkpoints(conn)
            if (
                saved != rows or _markers(conn) != markers
                or any(a[:3] != b[:3] for a, b in zip(checkpoints, after, strict=True))
            ):
                raise PositiveLikesError("Snapshot replacement changed protected evidence.")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO positive_likes")
            conn.execute("RELEASE positive_likes")
        raise
    conn.execute("RELEASE positive_likes")
    return actual
