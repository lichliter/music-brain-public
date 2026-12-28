"""List held Likes and record explicit decisions on a missing shared Like.

A song is held only when a current record says so. Each hold limits a
different change:

- A shared Like is held when the physical item is missing from a complete
  observation and the live checkpoint still names multiple logical owners.
  Only an explicit resolution or a returning positive can end the hold.
- ``routine_like_conflicts`` keeps that recording's membership as it was.
  A confirming sync can release it when every configured copy agrees. An
  anchored gain can also release when a fresh read still shows the song and
  that checkpoint still does not contain it. A missing gain checkpoint cannot
  release on a later sighting alone, whether or not one was stored before.
- ``pending_like_writes`` holds the interrupted request and its linked
  recordings as one group. Current provider bindings are checked separately
  from stored public and live Like checkpoints, using the same local
  identity split as ``_like_write_owners``. A current alias or a current
  catalog claim is a competing binding even when that fingerprint already
  has one other local owner. Membership agreement cannot clear that
  connected group, and this page does not predict a later release. A stored
  checkpoint link, or a saved link, is not by itself a continuing dispute;
  those recordings can still release together when maps still match and
  every linked recording agrees on its own lists. A catalog fingerprint
  with no single other local owner stays unresolved. Unsaved provider reads
  are not invented here. This page does not release a hold, and a read-only
  preview does not either.
- A Spotify save-time veto blocks removing that song from Spotify. Other
  services can still change. Provisional vetoes are the saves on
  ``veto:likes`` that still match the live checkpoint and are not confirmed
  absent. Live vetoes are rows on that checkpoint with ``spotify_unlike_veto``
  set. A receipt whose catalog now has one different local owner is not listed
  for either recording.

Removal retries, contradicted receipts, routine absences, and review-queue
rows are not holds. Listing is read-only. Resolution edits local state under the job lock.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow
from music_brain.ingest.artwork import sanitize_artwork_url
from music_brain.ingest.snapshots import (
    all_bindings,
    latest_spotify_save,
    like_write_aliases,
    match_like_catalogs,
    provider_maps,
    spotify_saved_at,
    spotify_time_vetoes,
)
from music_brain.like_claims import shared_holds

_MAX_LIMIT = 200
_KINDS = frozenset(
    {"all", "shared_like", "routine_conflict", "uncertain_write", "spotify_save_veto"}
)
_SCOPES = frozenset({"likes", "apple_library"})
_CONFLICT_PAGE = (
    "This page does not release the hold or change any service, "
    "and a read-only preview does not release it either."
)
_VETO_WARNING = (
    "Spotify's provisional save-time veto could not be read. Other holds are still listed."
)
_LIVE_WARNING = (
    "The Spotify Liked songs checkpoint could not be read for save-time vetoes. "
    "Other holds are still listed."
)


def list_like_holds(
    db: Database,
    *,
    q: str = "",
    kind: str = "all",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return one page of held songs. ``counts`` follow the search, before ``kind``."""
    if kind not in _KINDS:
        raise ValueError("Unknown hold type.")
    safe_limit = min(max(int(limit), 1), _MAX_LIMIT)
    safe_offset = max(int(offset), 0)
    with db.connect() as conn:
        # Reject writes on this connection, including a statement rolled back later.
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        collected = _collect(conn)
    songs = _songs(collected)
    searched = [song for song in songs if _matches(song, q.strip())]
    selected = searched if kind == "all" else [song for song in searched if _has(song, kind)]
    return {
        "total": len(selected),
        "limit": safe_limit,
        "offset": safe_offset,
        "counts": _counts(searched),
        "warnings": collected["warnings"],
        "songs": selected[safe_offset : safe_offset + safe_limit],
    }


def _collect(conn: sqlite3.Connection) -> dict[str, Any]:
    warnings: list[str] = []
    live_rows, live_warning = _spotify_like_rows(conn)
    provisional, veto_warning = _provisional_saves(conn)
    if veto_warning:
        warnings.append(veto_warning)
        provisional = {}
    if live_warning:
        warnings.append(live_warning)
    # Owner checks are only for veto receipts. An empty pending-write list
    # never needs the full provider map; the nav badge uses this same read.
    owners = _veto_owners(conn, None if live_warning else live_rows, provisional)
    if not veto_warning:
        provisional = _without_rebound_saves(provisional, live_rows, owners)
    live = {} if live_warning else _live_vetoes(live_rows or [], owners)
    conflicts = {
        row["canonical_id"]: {
            "provider": row["provider"],
            "scope": row["scope"],
            "captured_at": row["captured_at"],
        }
        for row in conn.execute(
            """
            SELECT c.canonical_id, s.provider, s.scope, s.captured_at
            FROM routine_like_conflicts AS c
            LEFT JOIN sync_snapshots AS s ON s.id = c.gain_snapshot_id
            """
        )
    }
    writes = {
        row["canonical_id"]: {
            "canonical_id": row["canonical_id"],
            "provider": row["provider"],
            "scope": row["scope"],
            "action": row["action"],
            "catalog_id": row["catalog_id"],
            "library_item_id": row["library_item_id"],
            "run_id": row["run_id"],
        }
        for row in conn.execute(
            """
            SELECT canonical_id, provider, scope, action, catalog_id, library_item_id, run_id
            FROM pending_like_writes
            """
        )
    }
    groups, unresolved_ids, competing = _groups_for_writes(conn, writes)
    ids = set(conflicts) | set(writes) | set(provisional) | set(live)
    shared = defaultdict(list)
    for hold in shared_holds(conn):
        for cid in hold["canonical_ids"]:
            ids.add(cid)
            shared[cid].append(hold)
    for original, linked in groups.items():
        ids.add(original)
        ids.update(linked)
    return {
        "shared": shared,
        "conflicts": conflicts,
        "writes": writes,
        "groups": groups,
        "unresolved": unresolved_ids,
        "competing": competing,
        "provisional": provisional,
        "live": live,
        "tracks": _load_tracks(conn, ids),
        "lists": _configured_lists(_mapping(conn)),
        "warnings": warnings,
    }


def _groups_for_writes(
    conn: sqlite3.Connection, writes: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[str]], set[str], set[str]]:
    """Aliases, unresolved catalogs, and writes a current binding still blocks.

    Skip the provider map when nothing is pending. The read does not persist
    derived aliases or catalog fingerprints.
    """
    if not writes:
        return {}, set(), set()
    maps = provider_maps(conn)
    attempts = list(writes.values())
    current, claims = like_write_aliases(
        attempts, _current_map_identities(attempts, maps), conn=conn
    )
    previous, old_claims = like_write_aliases(
        attempts, _checkpoint_identities(conn, attempts), conn=conn
    )
    saved_hashes = [
        (row["canonical_id"], row["catalog_hash"])
        for row in conn.execute("SELECT canonical_id, catalog_hash FROM pending_like_catalogs")
    ]
    bound, unresolved = match_like_catalogs([*saved_hashes, *claims, *old_claims], maps)
    pairs = current | previous | bound
    pairs.update(
        (row["canonical_id"], row["alias_id"])
        for row in conn.execute("SELECT canonical_id, alias_id FROM pending_like_aliases")
    )
    disputed = {
        original
        for original, _other in current | claims
        if isinstance(original, str) and original
    }
    groups, unresolved_ids = _alias_groups(writes, pairs, unresolved)
    blocked = _writes_blocked_by_current_bindings(pairs, disputed, set(writes))
    return groups, unresolved_ids, blocked


def _alias_groups(
    writes: dict[str, dict[str, Any]],
    pairs: set[tuple[Any, Any]],
    unresolved: set[Any],
) -> tuple[dict[str, list[str]], set[str]]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for original, alias in pairs:
        if original not in writes or not isinstance(alias, str) or not alias or alias == original:
            continue
        grouped[original].add(alias)
    return (
        {key: sorted(value) for key, value in grouped.items()},
        {cid for cid in unresolved if isinstance(cid, str) and cid in writes},
    )


def _mapping(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT apple_likes_mapping FROM sync_settings WHERE id = 1").fetchone()
    value = row[0] if row else None
    if value in {"favorites", "library", "both"}:
        return str(value)
    return "favorites"


def _configured_lists(mapping: str) -> str:
    if mapping == "library":
        return "Spotify Liked songs, YouTube Music likes, and the Apple Music library"
    if mapping == "both":
        return (
            "Spotify Liked songs, YouTube Music likes, Apple Music favorites, "
            "and the Apple Music library"
        )
    return "Spotify Liked songs, YouTube Music likes, and Apple Music favorites"


def _current_map_identities(attempts, maps):
    """Bindings already stored for providers with an interrupted request.

    ``_like_write_owners`` also sees the current sync's observations. Those are
    not stored, so they are not invented here.
    """
    providers = {row["provider"] for row in attempts}
    for (provider, cid), row in all_bindings(maps):
        if provider in providers:
            yield provider, cid, row["catalog_id"], row["library_item_id"]


def _checkpoint_identities(conn, attempts):
    """Raw public and live Like checkpoints for the interrupted scopes.

    Canonical ids stay as stored. Resolving them would assign a reused catalog
    to its new owner and hide the recording the planner links. These links are
    not a continuing dispute by themselves.
    """
    from music_brain.sync.snapshots import _like_payload

    scopes = {(row["provider"], row["scope"]) for row in attempts}
    for provider, name in scopes:
        for prefix in ("live:", ""):
            for raw in _like_payload(conn, provider, prefix + name) or ():
                if isinstance(raw, dict):
                    yield (
                        provider,
                        raw.get("canonical_id"),
                        raw.get("catalog_id"),
                        raw.get("library_item_id"),
                    )


def _writes_blocked_by_current_bindings(
    pairs: set[tuple[Any, Any]],
    disputed: set[str],
    write_ids: set[str],
) -> set[str]:
    """Interrupted requests a present competing binding still blocks.

    ``_recover_like_writes`` refuses agreement for a current alias or catalog
    claim, then withdraws agreement from the rest of that connected group.
    Checkpoint links and saved links spread an existing dispute. They do not
    create one.
    """
    graph: dict[str, set[str]] = defaultdict(set)
    for original, alias in pairs:
        if (
            isinstance(original, str)
            and isinstance(alias, str)
            and original
            and alias
            and original != alias
        ):
            graph[original].add(alias)
            graph[alias].add(original)
    blocked: set[str] = set()
    seen: set[str] = set()
    pending = [cid for cid in disputed if isinstance(cid, str) and cid]
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if node in write_ids:
            blocked.add(node)
        pending.extend(graph.get(node, ()))
    return blocked


def _provisional_saves(conn: sqlite3.Connection) -> tuple[dict[str, object], str | None]:
    try:
        saves = spotify_time_vetoes(conn, present_only=True)
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}, _VETO_WARNING
    if not isinstance(saves, dict):
        return {}, _VETO_WARNING
    return {cid: stamp for cid, stamp in saves.items() if isinstance(cid, str) and cid}, None


def _without_rebound_saves(
    saves: dict[str, object],
    live_rows: list[Any] | None,
    owners: dict[str, set[str]],
) -> dict[str, object]:
    if not saves:
        return saves
    by_cid = _rows_by_canonical(live_rows or ())
    return {
        cid: stamp
        for cid, stamp in saves.items()
        if not _all_receipts_rebound(by_cid.get(cid, ()), owners, cid)
    }


def _veto_owners(
    conn: sqlite3.Connection,
    live_rows: list[Any] | None,
    provisional: dict[str, object],
) -> dict[str, set[str]]:
    """Local owners of catalogs that can still prove a Spotify veto moved."""
    catalogs: set[str] = set()
    by_cid = _rows_by_canonical(live_rows or ())
    for cid in provisional:
        for row in by_cid.get(cid, ()):
            _remember_catalog(catalogs, row.get("catalog_id"))
    for item in live_rows or ():
        if isinstance(item, dict) and item.get("spotify_unlike_veto") is True:
            _remember_catalog(catalogs, item.get("catalog_id"))
    if not catalogs:
        return {}
    return _spotify_catalog_owners(conn, catalogs)


def _remember_catalog(catalogs: set[str], catalog: object) -> None:
    if isinstance(catalog, str) and catalog:
        catalogs.add(catalog)


def _spotify_like_rows(conn: sqlite3.Connection) -> tuple[list[Any] | None, str | None]:
    """Raw Spotify likes checkpoint. ``None`` without a warning means it is absent."""
    row = conn.execute(
        """
        SELECT snapshot_json FROM sync_snapshots
        WHERE provider = 'spotify' AND scope = 'live:likes'
        """
    ).fetchone()
    if row is None:
        return None, None
    try:
        payload = json.loads(row["snapshot_json"])
    except (TypeError, json.JSONDecodeError):
        return None, _LIVE_WARNING
    if not isinstance(payload, list):
        return None, _LIVE_WARNING
    return payload, None


def _spotify_catalog_owners(conn: sqlite3.Connection, catalogs: set[str]) -> dict[str, set[str]]:
    """Every local owner of each catalog, in one batched read."""
    owners = {catalog: set() for catalog in catalogs}
    ordered = sorted(catalogs)
    for start in range(0, len(ordered), 400):
        chunk = ordered[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""
            SELECT catalog_id, canonical_id FROM track_provider_bindings
            WHERE provider = 'spotify' AND catalog_id IN ({marks})
            """,
            chunk,
        )
        for row in rows:
            owners[row["catalog_id"]].add(row["canonical_id"])
    return owners


def _rows_by_canonical(rows) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in rows:
        if not isinstance(item, dict):
            continue
        cid = item.get("canonical_id")
        if isinstance(cid, str) and cid:
            grouped[cid].append(item)
    return grouped


def _catalog_rebound(owners: dict[str, set[str]], catalog: object, cid: str) -> bool:
    """True only when this catalog has exactly one owner and it is not ``cid``."""
    if not isinstance(catalog, str) or not catalog:
        return False
    found = owners.get(catalog)
    return found is not None and len(found) == 1 and cid not in found


def _all_receipts_rebound(
    rows: list[dict[str, Any]], owners: dict[str, set[str]], cid: str
) -> bool:
    """A provisional save follows the canonical only when every stored receipt moved.

    No receipt, a missing catalog, or more than one owner does not prove a move.
    """
    if not rows:
        return False
    return all(
        _catalog_rebound(owners, row.get("catalog_id"), row.get("binding_canonical_id", cid))
        for row in rows
    )


def _live_vetoes(payload: list[Any], owners: dict[str, set[str]]) -> dict[str, str | None]:
    """Flagged rows that still belong to their stored recording.

    Duplicate times use the latest complete instant. A row whose catalog has a
    single different owner is dropped and is not reassigned.
    """
    grouped: dict[str, list[str | None]] = defaultdict(list)
    for item in payload:
        if not isinstance(item, dict) or item.get("spotify_unlike_veto") is not True:
            continue
        cid = item.get("canonical_id")
        if not isinstance(cid, str) or not cid:
            continue
        if _catalog_rebound(owners, item.get("catalog_id"), item.get("binding_canonical_id", cid)):
            continue
        added = item.get("added_at")
        grouped[cid].append(added if isinstance(added, str) else None)
    return {cid: _latest_added_at(stamps) for cid, stamps in grouped.items()}


def _latest_added_at(stamps: list[str | None]) -> str | None:
    best_at = None
    best: str | None = None
    for stamp in stamps:
        parsed = spotify_saved_at(stamp) if isinstance(stamp, str) else None
        if parsed is not None and (best_at is None or parsed > best_at):
            best_at = parsed
            best = stamp
    if best is not None:
        return best
    for stamp in stamps:
        if isinstance(stamp, str) and stamp.strip() and spotify_saved_at(stamp) is None:
            return stamp
    return None


def _load_tracks(conn: sqlite3.Connection, ids: set[str]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    ordered = sorted(cid for cid in ids if isinstance(cid, str) and cid)
    for start in range(0, len(ordered), 400):
        chunk = ordered[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""
            SELECT t.canonical_id, t.display_artist AS artist, t.display_title AS title,
                   t.display_album AS album, t.artwork_url,
                   COALESCE(t.source_type, 'catalog') AS source_type,
                   CASE
                       WHEN l.canonical_id IS NULL THEN 0
                       WHEN l.is_liked = 1 AND l.deleted_at IS NULL THEN 1
                       ELSE 0
                   END AS liked
            FROM tracks AS t
            LEFT JOIN likes AS l ON l.canonical_id = t.canonical_id
            WHERE t.canonical_id IN ({marks})
            """,
            chunk,
        )
        for row in rows:
            found[row["canonical_id"]] = {
                "artist": row["artist"] or "",
                "title": row["title"] or "",
                "album": row["album"] or "",
                "artwork_url": sanitize_artwork_url(row["artwork_url"]),
                "source_type": row["source_type"],
                "liked": bool(row["liked"]),
            }
    return found


def _songs(collected: dict[str, Any]) -> list[dict[str, Any]]:
    ids = set(collected["conflicts"]) | set(collected["writes"])
    ids.update(collected.get("shared", {}))
    ids |= set(collected["provisional"]) | set(collected["live"])
    for original, linked in collected["groups"].items():
        ids.add(original)
        ids.update(linked)
    songs = []
    for cid in ids:
        holds = _holds(cid, collected)
        if not holds:
            continue
        info = collected["tracks"].get(cid)
        if info:
            song = {"canonical_id": cid, "in_library": True, **info}
        else:
            song = {
                "canonical_id": cid,
                "artist": "",
                "title": "",
                "album": "",
                "artwork_url": None,
                "source_type": None,
                "in_library": False,
                "liked": None,
            }
        song["holds"] = holds
        song["identity_uncertain"] = any(hold.get("identity_uncertain") for hold in holds)
        songs.append(song)
    songs.sort(
        key=lambda song: (song["artist"].casefold(), song["title"].casefold(), song["canonical_id"])
    )
    return songs


def _holds(cid: str, collected: dict[str, Any]) -> list[dict[str, Any]]:
    lists = collected["lists"]
    holds: list[dict[str, Any]] = list(collected["shared"].get(cid, ()))
    if cid in collected["conflicts"]:
        holds.append(_conflict_hold(collected["conflicts"][cid], lists))
    if cid in collected["writes"]:
        holds.append(
            _write_hold(
                collected["writes"][cid],
                cid,
                collected["groups"].get(cid, []),
                cid in collected["unresolved"],
                cid in collected["competing"],
                collected["tracks"],
                lists,
                role="requested",
            )
        )
    for original in sorted(collected["groups"]):
        linked = collected["groups"][original]
        if cid == original or cid not in linked:
            continue
        holds.append(
            _write_hold(
                collected["writes"][original],
                cid,
                linked,
                original in collected["unresolved"],
                original in collected["competing"],
                collected["tracks"],
                lists,
                role="alias",
            )
        )
    if cid in collected["provisional"] or cid in collected["live"]:
        holds.append(_veto_hold(cid, collected["provisional"], collected["live"], lists))
    return holds


def _conflict_hold(row: dict[str, Any], lists: str) -> dict[str, Any]:
    provider = row["provider"] if row["provider"] in PROVIDERS else None
    scope = _plain_scope(row["scope"]) if provider else None
    captured, time_state = _instant(row["captured_at"]) if scope else (None, "omitted")
    if provider and scope:
        list_name = _list_name(provider, scope)
        reason = (
            "A Like gain still disagrees with a saved absence. "
            f"The gain is tied to the {list_name} checkpoint."
        )
        if time_state == "ok":
            reason += (
                " The capture time is when that checkpoint was saved, not when the Like was added."
            )
        elif time_state == "invalid":
            captured = None
            reason += (
                " A checkpoint time is stored, but it is not a complete instant, "
                "so it is not shown."
            )
        guidance = (
            "Sync keeps this recording's membership as it was. "
            f"On {lists}, include the song on every configured list or remove it from all of them. "
            "The hold ends when a sync confirms those reads and saves the result. "
            f"Because this gain is still tied to the {list_name} checkpoint, that sync can also "
            "end the hold when a fresh read of that list shows the song and the checkpoint "
            "still does not contain it. " + _CONFLICT_PAGE
        )
    else:
        provider = None
        scope = None
        captured = None
        reason = (
            "A Like gain still disagrees with a saved absence. "
            "No checkpoint is stored for that gain."
        )
        guidance = (
            "Sync keeps this recording's membership as it was. "
            "No checkpoint is stored for this gain, so seeing the song on a later read "
            "does not end the hold. "
            f"On {lists}, include the song on every configured list or remove it from all of them. "
            "The hold ends only when a sync confirms those reads and the copies agree. "
            + _CONFLICT_PAGE
        )
    return {
        "kind": "routine_conflict",
        "provider": provider,
        "scope": scope,
        "gain_captured_at": captured,
        "reason": reason,
        "guidance": guidance,
    }


def _write_hold(
    write: dict[str, Any],
    cid: str,
    linked: list[str],
    unresolved: bool,
    competing: bool,
    tracks: dict[str, dict[str, Any]],
    lists: str,
    *,
    role: str,
) -> dict[str, Any]:
    original = write["canonical_id"]
    others = [member for member in (original, *linked) if member != cid]
    provider, scope, action = write["provider"], write["scope"], write["action"]
    where = _list_name(provider, scope)
    verb = "add" if action == "add" else "remove"
    library_item = write["library_item_id"] or None
    if role == "requested":
        reason = (
            f"An {verb} on {where} may have reached the service without a receipt "
            f"(run {write['run_id']})."
        )
        if others:
            noun = "recording" if len(others) == 1 else "recordings"
            reason += f" The same catalog or library ID also points at {len(others)} other {noun}."
    else:
        reason = (
            f"This recording may own a catalog or library ID from an interrupted {verb} "
            f"on {where} for {_recording_name(original, tracks)} (run {write['run_id']})."
        )
    if competing:
        reason += " A present competing binding must be addressed first."
    if unresolved:
        reason += (
            " A catalog ID from that request does not have one unique local recording, "
            "so a future match inherits this hold."
        )
    phrase = f"the {where}" if scope == "apple_library" else where
    guidance = _write_guidance(
        lists,
        phrase,
        unresolved=unresolved,
        linked=bool(others),
        alias=role == "alias",
        competing=competing,
    )
    return {
        "kind": "uncertain_write",
        "provider": provider,
        "scope": scope,
        "action": action,
        "role": role,
        "run_id": write["run_id"],
        "catalog_id": write["catalog_id"] or "",
        "library_item_id": library_item,
        "requested_canonical_id": original,
        "aliases": [_linked(member, tracks) for member in others],
        "unresolved_catalog": unresolved,
        "identity_uncertain": role == "alias" or bool(others) or unresolved,
        "reason": reason,
        "guidance": guidance,
    }


def _competing_guidance(
    lists: str,
    *,
    unresolved: bool,
    linked: bool,
    alias: bool,
) -> str:
    """Current binding blocks release. Membership agreement does not clear it."""
    if linked:
        opening = "Sync holds this interrupted request and its linked recordings as one group."
    elif unresolved:
        opening = "Sync holds this interrupted request as one group."
    else:
        opening = "Sync holds this interrupted request."
    sentences = [
        opening,
        "It does not send the request again or copy it onto another recording.",
        (
            "A present competing binding must be addressed first. "
            "Mere membership agreement cannot clear this group."
        ),
    ]
    if unresolved:
        sentences.append(
            "The disputed catalog also needs exactly one local owner, and that owner has to be "
            "a different recording from the interrupted request."
        )
    sentences.append(f"Matching membership on {lists} does not remove the competing binding.")
    if linked:
        sentences.append(
            "Decide each linked recording separately. They can want different membership. "
            "That choice cannot clear the group while the competing binding remains."
        )
    if alias:
        sentences.append("This recording's membership can differ from the other recording.")
    sentences.append("This page does not predict whether a later sync will release the group.")
    sentences.append(
        "This page does not send, cancel, or override it. "
        "A read-only preview does not release the hold."
    )
    return " ".join(sentences)


def _write_guidance(
    lists: str,
    phrase: str,
    *,
    unresolved: bool,
    linked: bool,
    alias: bool,
    competing: bool,
) -> str:
    """Release rules from ``_recover_like_writes``, not membership agreement alone."""
    if competing:
        return _competing_guidance(lists, unresolved=unresolved, linked=linked, alias=alias)
    if linked:
        opening = "Sync holds this interrupted request and its linked recordings as one group."
    elif unresolved:
        opening = "Sync holds this interrupted request as one group."
    else:
        opening = "Sync holds this interrupted request."
    sentences = [
        opening,
        "It does not send the request again or copy it onto another recording.",
    ]
    if unresolved:
        sentences.append(
            "Agreement alone cannot clear this group. Resolve the identities first. "
            "The disputed catalog needs exactly one local owner, and that owner has to be "
            "a different recording from the interrupted request."
        )
    sentences.append(f"Set the membership you want on {lists}.")
    if linked:
        sentences.append(
            "Decide each linked recording separately. They can want different membership."
        )
    if alias:
        sentences.append("This recording's membership can differ from the other recording.")
    sentences.append(
        f"Then run a write-enabled sync with complete fresh reads of every service and {phrase}."
    )
    sentences.append(
        "Every recording in the group must agree across its configured lists "
        "before they release together. A changed identity, a missing provider match, "
        "or another blocker keeps the group held. Music Brain then updates its local "
        "records and does not send this request."
    )
    sentences.append(
        "This page does not send, cancel, or override it. "
        "A read-only preview does not release the hold."
    )
    return " ".join(sentences)


def _veto_hold(
    cid: str,
    provisional: dict[str, object],
    live: dict[str, str | None],
    lists: str,
) -> dict[str, Any]:
    in_provisional = cid in provisional
    in_live = cid in live
    if in_provisional and in_live:
        persistence = "provisional_and_live"
    elif in_provisional:
        persistence = "provisional"
    else:
        persistence = "live"
    raw: list[object] = []
    if in_provisional:
        raw.append(provisional[cid])
    if in_live:
        raw.append(live[cid])
    saved = latest_spotify_save(*raw)
    unreadable = saved is None and any(_time_unreadable(value) for value in raw)
    if persistence == "provisional":
        reason = (
            "A later Spotify save blocks removing this song from Spotify. "
            "It applies to the current Liked songs checkpoint and is not yet "
            "stored on the live row."
        )
    elif persistence == "live":
        reason = (
            "The current Spotify Liked songs checkpoint keeps this Like because of a later save. "
            "Only removal from Spotify is blocked."
        )
    else:
        reason = (
            "A later Spotify save is stored both as a provisional veto for the current "
            "Liked songs checkpoint and on the live Liked songs row. "
            "Only removal from Spotify is blocked."
        )
    if unreadable:
        reason += " A save time is stored, but it is not a complete instant, so it is not shown."
    return {
        "kind": "spotify_save_veto",
        "provider": "spotify",
        "scope": "likes",
        "action": "remove",
        "persistence": persistence,
        "saved_at": saved,
        "save_time_unreadable": unreadable,
        "reason": reason,
        "guidance": (
            "Sync will not remove this song from Spotify. Other services can still change. "
            "The Spotify block ends when a complete Spotify read no longer includes the song, "
            f"or when every configured copy shows it as liked ({lists}). "
            "The save time does not restore a Like, authorize a deletion, or change playlists. "
            "This page does not release the hold or contact Spotify, "
            "and a read-only preview does not release it either."
        ),
    }


def _instant(value: object) -> tuple[str | None, str]:
    """Classify a checkpoint time without treating a blank as a broken instant."""
    if not isinstance(value, str) or not value.strip():
        return None, "omitted"
    if spotify_saved_at(value) is None:
        return None, "invalid"
    return value, "ok"


def _time_unreadable(value: object) -> bool:
    if value is None or (isinstance(value, str) and not value.strip()):
        return False
    return spotify_saved_at(value) is None


def _plain_scope(scope: object) -> str | None:
    if not isinstance(scope, str):
        return None
    if scope.startswith("live:"):
        scope = scope[5:]
    return scope if scope in _SCOPES else None


def _list_name(provider: str, scope: str) -> str:
    if scope == "apple_library":
        return "Apple Music library"
    if provider == "apple":
        return "Apple Music favorites"
    if provider == "spotify":
        return "Spotify Liked songs"
    return "YouTube Music likes"


def _recording_name(cid: str, tracks: dict[str, dict[str, Any]]) -> str:
    info = tracks.get(cid)
    if not info:
        return cid
    title, artist = info["title"].strip(), info["artist"].strip()
    if title and artist:
        return f"{title} by {artist}"
    return title or artist or cid


def _linked(cid: str, tracks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    info = tracks.get(cid)
    if not info:
        return {
            "canonical_id": cid,
            "artist": "",
            "title": "",
            "source_type": None,
            "in_library": False,
        }
    return {
        "canonical_id": cid,
        "artist": info["artist"],
        "title": info["title"],
        "source_type": info["source_type"],
        "in_library": True,
    }


def _has(song: dict[str, Any], kind: str) -> bool:
    return any(hold["kind"] == kind for hold in song["holds"])


def _counts(songs: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "songs": len(songs),
        "shared_like": sum(_has(song, "shared_like") for song in songs),
        "routine_conflict": sum(1 for song in songs if _has(song, "routine_conflict")),
        "uncertain_write": sum(1 for song in songs if _has(song, "uncertain_write")),
        "spotify_save_veto": sum(1 for song in songs if _has(song, "spotify_save_veto")),
        "identity_uncertain": sum(1 for song in songs if song["identity_uncertain"]),
    }


def _matches(song: dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    folded = needle.casefold()
    return any(folded in value.casefold() for value in _haystacks(song) if value)


def _haystacks(song: dict[str, Any]) -> list[str]:
    values = [song["artist"], song["title"], song["album"], song["canonical_id"]]
    for hold in song["holds"]:
        for key in (
            "provider",
            "scope",
            "action",
            "role",
            "run_id",
            "catalog_id",
            "library_item_id",
            "requested_canonical_id",
            "persistence",
        ):
            value = hold.get(key)
            if isinstance(value, str):
                values.append(value)
        for alias in hold.get("aliases") or ():
            values.extend(
                item
                for item in (alias.get("canonical_id"), alias.get("artist"), alias.get("title"))
                if isinstance(item, str)
            )
    return values


def resolve_shared_like(conn, body):
    """Consume this missing membership only. Keep peer baselines for ordinary live diffs."""
    from music_brain.ingest.snapshots import LikeCopies, _spotify_veto_state
    from music_brain.matching.merge_state import _replace_snapshot, _rewrite_spotify_veto
    from music_brain.sync.snapshots import _like_payload, _like_scopes

    key = body.provider, body.scope, body.catalog_id
    owners = sorted(body.canonical_ids)
    if not any(
        (h["provider"], h["scope"], h["catalog_id"]) == key and h["canonical_ids"] == owners
        and h["hold_revision"] == body.expected_hold_revision
        for h in shared_holds(conn)
    ):
        raise ValueError("This shared Like has changed. Refresh the holds list.")
    keep = body.keep_canonical_id
    if (body.action == "keep_one" and keep not in owners) or (
        body.action == "unlike_all" and keep is not None
    ):
        raise ValueError("Choose one of the releases sharing this Like, or unlike them all.")
    if conn.execute(
        """SELECT 1 FROM pending_like_writes WHERE canonical_id IN (SELECT value FROM json_each(?))
           UNION ALL SELECT 1 FROM pending_like_aliases WHERE alias_id IN
                (SELECT value FROM json_each(?))""",
        (json.dumps(owners), json.dumps(owners)),
    ).fetchone():
        raise ValueError("Verify the interrupted Like changes before resolving this hold.")
    saves, absent = _spotify_veto_state(conn) if body.provider == "spotify" else ({}, set())
    # A routine wipe hold deliberately left both baselines intact. Consume
    # only this physical item on resolution, including in the cached preview.
    snapshots = {
        scope: (snapshot_id, json.loads(raw))
        for scope, snapshot_id, raw in conn.execute(
            "SELECT scope,id,snapshot_json FROM sync_snapshots WHERE provider=? AND scope IN (?,?)",
            (body.provider, body.scope, "live:" + body.scope),
        )
    }
    sid = snapshots["live:" + body.scope][0]
    for snapshot_id, rows in snapshots.values():
        kept = [r for r in rows if r.get("catalog_id") != body.catalog_id]
        if len(kept) != len(rows):
            _replace_snapshot(conn, snapshot_id, kept)
    if saves:
        for cid in owners:
            saves.pop(cid, None)
            absent.discard(cid)
        _rewrite_spotify_veto(conn, saves, absent)
    conn.execute(
        "DELETE FROM shared_like_absences WHERE provider=? AND scope=? AND physical_catalog_id=?",
        key,
    )
    conn.execute(
        "DELETE FROM like_fallback_claims WHERE provider=? AND scope=? AND physical_catalog_id=?",
        key,
    )
    now = utcnow()
    # Pin each grant to the precise peer copy the user chose to remove.
    # The surviving owner's row represents a pending addition at the source.
    mapping = _mapping(conn)
    maps = provider_maps(conn)
    peers = {}
    for provider in PROVIDERS:
        for name, _ in _like_scopes(provider, mapping):
            if (provider, name) != key[:2]:
                rows = _like_payload(conn, provider, "live:" + name, require_complete=True)
                if rows is None:
                    rows = _like_payload(conn, provider, name, require_complete=True)
                peers[provider, name] = LikeCopies(provider, name, rows, maps)
    for cid in owners:
        conn.execute(
            """INSERT INTO likes(canonical_id,is_liked,updated_at,deleted_at) VALUES(?,?,?,?)
               ON CONFLICT(canonical_id) DO UPDATE SET is_liked=excluded.is_liked,
                   updated_at=excluded.updated_at, deleted_at=excluded.deleted_at""",
            (cid, cid == keep, now, None if cid == keep else now),
        )
        conn.execute(
            "DELETE FROM routine_like_absences WHERE snapshot_id=? AND canonical_id=?", (sid, cid)
        )
        conn.execute(
            "DELETE FROM pending_removal_evidence WHERE canonical_id=? "
            "AND source_scope IN ('likes','apple_library')",
            (cid,),
        )
        conn.execute("DELETE FROM shared_like_resolutions WHERE canonical_id=?", (cid,))
        targets = {key[:2]: None} if cid == keep else {
            peer: json.dumps(pair[1])
            for peer, copies in peers.items() if (pair := copies.unique(cid))
        }
        conn.executemany(
            """INSERT INTO shared_like_resolutions
               (provider,scope,physical_catalog_id,owners_json,action,keep_canonical_id,
                canonical_id,resolved_at,destination,destination_scope,target_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                (*key, json.dumps(owners), body.action, keep, cid, now, *peer, target)
                for peer, target in targets.items()
            ),
        )
    return {"resolved": True, "keep_canonical_id": keep}
