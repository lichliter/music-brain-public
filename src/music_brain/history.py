"""Local timeline of what happened to each recording.

Rows are append-only and stay on this machine. They name the recording, the
service or playlist, the kind of event, and a short reason code. They do not
store provider payloads, secrets, or web addresses. Reading the timeline does
not write, and writing a row does not change a sync decision.

Standing lines (an observation, a preview, a plan, or a hold) are kept once
until a later attempt, confirmation, rejection, or the opposite observation
makes the situation different. Attempts and their outcomes are kept per run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow

logger = logging.getLogger(__name__)

KINDS = (
    "observation",
    "plan",
    "preview",
    "attempt",
    "confirmed",
    "uncertain",
    "blocker",
)
Kind = Literal["observation", "plan", "preview", "attempt", "confirmed", "uncertain", "blocker"]
RUN_MODES = ("dry_run", "live", "routine")
_OCCURRENCE_KINDS = frozenset({"attempt", "confirmed", "uncertain"})
_OCCURRENCE_REASONS = frozenset(
    {
        "rejected",
        "write_skipped",
        "observation_invalid",
        "auth",
        "cooldown",
        "spotify_write_scopes",
        "uncertain_outcome",
    }
)
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
_CATALOG = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SCOPE = re.compile(r"^(likes|apple_library|playlist:[A-Za-z0-9._:-]{1,80})$")
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_WHEN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
_URL = re.compile(r"(?i)https?://|www\.|javascript:")
_SECRET = re.compile(
    r"(?i)(bearer\s+\S+|authorization\s*:|cookie\s*:|media-user-token|"
    r"refresh_token|access_token|client_secret|\bpassword\b)"
)

HISTORY_LIMITATIONS = (
    "History starts with this version. Earlier runs were not reconstructed.",
    "Songs that did not change are not written down again on a later run.",
    "The first snapshot of a library does not list songs that were already there.",
    "An incomplete read does not name songs it could not see.",
    "The same observation, preview, plan, or hold is kept once until an attempt, "
    "a confirmation, a rejection, or the opposite observation changes that situation.",
    "A plan that rolls back is not kept. A saved attempt remains when the outcome is unknown.",
    "Each recording keeps the outcome of its own request. A later song is not described "
    "from the status of the whole run.",
    "A line keeps the name saved with it. A later catalog match does not turn that line "
    "into a different recording. Opening the recording that now uses the catalog id can "
    "still show the line.",
    "The page shows a window of lines. Older lines stay stored and can be opened.",
    "Times are stored in UTC and shown in Pacific Time.",
    "Provider payloads, secrets, and web addresses are not stored.",
)

_PROVIDER_LABEL = {"spotify": "Spotify", "apple": "Apple Music", "ytm": "YouTube Music"}
_KIND_LABEL = {
    "observation": "Observed",
    "plan": "Planned",
    "preview": "Preview",
    "attempt": "Attempted",
    "confirmed": "Confirmed",
    "uncertain": "Uncertain",
    "blocker": "Held",
}
_MODE_LABEL = {"dry_run": "Dry run", "live": "Live sync", "routine": "Routine sync"}
_REASONS = {
    "split_release": "A release was split into a separate library track.",
    "verified": "The change passed the checks for that run.",
    "seen_present": "A fresh read showed it here and the previous snapshot did not.",
    "seen_absent": "A fresh read no longer showed it here.",
    "unliked_on_swipe": "You unliked it on the Swipe page.",
    "swiped": "You picked this playlist on the Swipe page.",
    "fits_vibe": "You liked it, and nearly all songs of this artist are on this playlist.",
    "partial_observation": "The read was incomplete, so songs in this scope were not listed.",
    "manual_playlist_deletion": "The playlist or library looked cleared, so this stays manual.",
    "duplicate_already_present": "The add would copy a recording that is already in the playlist.",
    "ownership_unconfirmed": "Playlist ownership was not confirmed.",
    "unverified_removal": "A removal was not verified on the same library.",
    "over_delete_ratio": "This scope would delete more than its allowed share of songs.",
    "run_delete_cap": "Deletions across the run exceeded the limit.",
    "unconfirmed_change": "A second read did not repeat the same change.",
    "pending_write": "An earlier write to this scope is still unresolved.",
    "auth": "The service needs to be reconnected.",
    "cooldown": "The service is rate limited.",
    "provider_error": "The service could not be read.",
    "spotify_write_scopes": "Spotify write permission is missing.",
    "unavailable": "No usable copy is linked on this service.",
    "needs_lookup": "This service still needs a catalog match.",
    "blocked_review": "A review is blocking this recording on this service.",
    "process_read_only": "This process is read-only, so nothing was sent.",
    "app_read_only": "The app is read-only, so nothing was sent.",
    "no_provider_available": "No service could be written.",
    "no_writable_provider": "No service was writable.",
    "unconfirmed_plan": "The confirmation pass did not match the plan.",
    "job_busy": "Another job holds the lock.",
    "catalog_hold": "The missing Like could not be verified against the same playable recording.",
    "identity_corrected": "Sync corrected the playlist identity and deferred this edit.",
    "recovered_read": "An interrupted playlist change needs a clean read before removal.",
    "catalog_conflict": "A catalog conflict blocked the cycle.",
    "backup_failed": "The backup did not finish.",
    "active_run": "Another run is still marked running.",
    "rejected": "The service rejected the change.",
    "write_skipped": "The change was skipped before it was sent.",
    "observation_invalid": "The playlist read no longer matched, so the rest of the batch stopped.",
    "uncertain_outcome": "No receipt came back. The service may have applied the change.",
    "attempted": "Recorded as the request was sent, so a crash still leaves a trace.",
    "confirmed": "The checkpoint was saved after the request.",
    "preview_only": "This check proposed the change and did not send it.",
    "not_sent": "The cycle did not send this change.",
    "held_by_other_recording": (
        "Another recording on this scope has an unverified removal, so this change was held."
    ),
    "safety_pause": "The run exceeded a delete limit, so nothing in the run was sent.",
}
_WITHHOLD = frozenset(
    {
        "process_read_only",
        "app_read_only",
        "no_provider_available",
        "no_writable_provider",
        "unconfirmed_plan",
        "job_busy",
        "catalog_conflict",
        "backup_failed",
        "active_run",
    }
)


@dataclass(frozen=True)
class RecordingEvent:
    kind: str
    provider: str | None = None
    scope: str | None = None
    action: str | None = None
    canonical_id: str | None = None
    playlist_id: str | None = None
    playlist_name: str = ""
    artist: str = ""
    title: str = ""
    album: str = ""
    reason: str | None = None
    hold_origin: str | None = None
    caused_by_provider: str | None = None
    caused_by_scope: str | None = None
    catalog_keys: tuple[tuple[str, str], ...] = ()
    run_id: str | None = None
    run_mode: str | None = None


def new_history_run_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def record_events(
    conn: sqlite3.Connection,
    events: list[RecordingEvent],
    *,
    recorded_at: str | None = None,
) -> int:
    """Insert events on ``conn`` without committing.

    A failure rolls back only these rows when the caller already has a
    transaction, then raises. Callers that must not change a sync decision
    catch that error.
    """
    if not events:
        return 0
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    conn.execute("SAVEPOINT recording_history")
    try:
        inserted = _insert_events(conn, events, recorded_at)
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT recording_history")
        conn.execute("RELEASE SAVEPOINT recording_history")
        if own:
            conn.rollback()
        raise
    conn.execute("RELEASE SAVEPOINT recording_history")
    return inserted


def remember_db(db: Database, events: list[RecordingEvent]) -> None:
    """Commit history on its own. A failure does not change the caller's decision."""
    if not events:
        return
    try:
        with db.transaction() as conn:
            record_events(conn, events)
    except Exception:
        logger.warning("Song history was not saved.")


def list_history(
    db: Database,
    *,
    q: str = "",
    kind: str = "all",
    canonical_id: str = "",
    provider: str = "",
    scope: str = "",
    limit: int = 25,
    offset: int = 0,
    event_limit: int = 50,
    event_offset: int = 0,
) -> dict[str, Any]:
    """Read one page. The connection is query-only, so browsing cannot write."""
    if kind not in {"all", *KINDS}:
        raise ValueError("Unknown history type.")
    if canonical_id and not _ID.fullmatch(canonical_id):
        raise ValueError("Unknown recording.")
    if provider and provider not in PROVIDERS:
        raise ValueError("Unknown service.")
    if scope and not (isinstance(scope, str) and _SCOPE.fullmatch(scope)):
        raise ValueError("Unknown scope.")
    if bool(provider) != bool(scope):
        raise ValueError("Unknown scope.")
    query = " ".join(q.split())
    if len(query) > 200:
        raise ValueError("Search is too long.")
    safe_limit = min(max(int(limit), 1), 100)
    safe_offset = max(int(offset), 0)
    safe_event_limit = min(max(int(event_limit), 1), 100)
    safe_event_offset = max(int(event_offset), 0)
    with db.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        page = _page(
            conn,
            query,
            kind,
            canonical_id,
            safe_limit,
            safe_offset,
            event_limit=safe_event_limit,
            event_offset=safe_event_offset,
            focus_provider="" if canonical_id else provider,
            focus_scope="" if canonical_id else scope,
        )
    return page


def _insert_events(
    conn: sqlite3.Connection, events: list[RecordingEvent], recorded_at: str | None
) -> int:
    stamped = recorded_at if recorded_at and _WHEN.fullmatch(recorded_at) else utcnow()
    labels = _labels(conn, events)
    inserted = 0
    for event in events:
        cleaned = _clean(event, labels)
        if cleaned is None:
            logger.warning("A song history line was dropped by the privacy check.")
            continue
        link = _link(conn, cleaned)
        event_id = _event_id(cleaned, link)
        if _standing(cleaned) and _already_recorded(conn, event_id):
            continue
        cursor = conn.execute(
            """
            INSERT INTO recording_events (
                event_id, recorded_at, canonical_id, artist, title, album,
                provider, scope, playlist_id, playlist_name, kind, action, reason,
                hold_origin, caused_by_provider, caused_by_scope, run_id, run_mode
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(event_id) DO NOTHING
            """,
            (
                event_id,
                stamped,
                cleaned["canonical_id"],
                cleaned["artist"],
                cleaned["title"],
                cleaned["album"],
                cleaned["provider"],
                cleaned["scope"],
                cleaned["playlist_id"],
                cleaned["playlist_name"],
                cleaned["kind"],
                cleaned["action"],
                cleaned["reason"],
                cleaned["hold_origin"],
                cleaned["caused_by_provider"],
                cleaned["caused_by_scope"],
                cleaned["run_id"],
                cleaned["run_mode"],
            ),
        )
        if cursor.rowcount == 0:
            continue
        conn.executemany(
            """
            INSERT OR IGNORE INTO recording_event_keys (event_id, provider, catalog_id)
            VALUES (?, ?, ?)
            """,
            ((event_id, provider, catalog) for provider, catalog in cleaned["catalog_keys"]),
        )
        inserted += 1
    return inserted


def _standing(cleaned: dict[str, Any]) -> bool:
    return not _is_occurrence(cleaned)


def _is_occurrence(cleaned: dict[str, Any]) -> bool:
    return cleaned["kind"] in _OCCURRENCE_KINDS or cleaned["reason"] in _OCCURRENCE_REASONS


def _already_recorded(conn: sqlite3.Connection, event_id: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM recording_events WHERE event_id=?", (event_id,)).fetchone()
        is not None
    )


def _link(conn: sqlite3.Connection, cleaned: dict[str, Any]) -> str:
    if _is_occurrence(cleaned) and cleaned["kind"] != "observation":
        return cleaned["run_id"] or ""
    kinds = tuple(sorted(_OCCURRENCE_KINDS))
    reasons = tuple(sorted(_OCCURRENCE_REASONS))
    kind_marks = ",".join("?" for _ in kinds)
    reason_marks = ",".join("?" for _ in reasons)
    if cleaned["kind"] == "observation":
        opposite = "remove" if cleaned["action"] == "add" else "add"
        row = conn.execute(
            f"""
            SELECT event_id FROM recording_events
            WHERE canonical_id IS ? AND provider IS ? AND scope IS ?
              AND (
                (kind = 'observation' AND action IS ?)
                OR kind IN ({kind_marks})
                OR reason IN ({reason_marks})
              )
            ORDER BY recorded_at DESC, rowid DESC
            LIMIT 1
            """,
            (
                cleaned["canonical_id"],
                cleaned["provider"],
                cleaned["scope"],
                opposite,
                *kinds,
                *reasons,
            ),
        ).fetchone()
        return str(row["event_id"]) if row else ""
    row = conn.execute(
        f"""
        SELECT event_id FROM recording_events
        WHERE canonical_id IS ? AND provider IS ? AND scope IS ?
          AND (kind IN ({kind_marks}) OR reason IN ({reason_marks}))
        ORDER BY recorded_at DESC, rowid DESC
        LIMIT 1
        """,
        (cleaned["canonical_id"], cleaned["provider"], cleaned["scope"], *kinds, *reasons),
    ).fetchone()
    return str(row["event_id"]) if row else ""


def _event_id(cleaned: dict[str, Any], link: str) -> str:
    payload = {
        "action": cleaned["action"],
        "canonical_id": cleaned["canonical_id"],
        "catalog_keys": cleaned["catalog_keys"],
        "caused_by_provider": cleaned["caused_by_provider"],
        "caused_by_scope": cleaned["caused_by_scope"],
        "hold_origin": cleaned["hold_origin"],
        "kind": cleaned["kind"],
        "link": link,
        "provider": cleaned["provider"],
        "reason": cleaned["reason"],
        "scope": cleaned["scope"],
    }
    if _is_occurrence(cleaned):
        payload["run_id"] = cleaned["run_id"]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _clean(event: RecordingEvent, labels: dict[str, dict[str, str]]) -> dict[str, Any] | None:
    kind = event.kind if event.kind in KINDS else None
    provider = event.provider if event.provider in PROVIDERS else None
    scope = event.scope if isinstance(event.scope, str) and _SCOPE.fullmatch(event.scope) else None
    action = event.action if event.action in {"add", "remove"} else None
    canonical = (
        event.canonical_id
        if isinstance(event.canonical_id, str) and _ID.fullmatch(event.canonical_id)
        else None
    )
    if event.canonical_id not in (None, "") and canonical is None:
        return None
    if kind is None or (event.provider not in (None, "") and provider is None):
        return None
    if event.scope not in (None, "") and scope is None:
        return None
    if scope is None and canonical is None:
        return None
    reason = event.reason if isinstance(event.reason, str) and event.reason in _REASONS else None
    if event.reason not in (None, "") and reason is None:
        return None
    if not _REASON.fullmatch(reason or "verified"):
        return None
    hold = event.hold_origin if event.hold_origin in {"direct", "other_scope"} else None
    cause_provider = event.caused_by_provider if event.caused_by_provider in PROVIDERS else None
    cause_scope = (
        event.caused_by_scope
        if isinstance(event.caused_by_scope, str) and _SCOPE.fullmatch(event.caused_by_scope)
        else None
    )
    if cause_provider is None or cause_scope is None:
        cause_provider, cause_scope = None, None
    playlist_id = (
        event.playlist_id
        if isinstance(event.playlist_id, str) and _ID.fullmatch(event.playlist_id)
        else None
    )
    if scope and scope.startswith("playlist:") and playlist_id is None:
        playlist_id = scope[9:]
    run_id = event.run_id if isinstance(event.run_id, str) and _ID.fullmatch(event.run_id) else None
    if event.run_id not in (None, "") and run_id is None:
        return None
    run_mode = event.run_mode if event.run_mode in RUN_MODES else None
    track = labels["tracks"].get(canonical or "")
    artist = _plain(event.artist) or _plain((track or {}).get("artist"))
    title = _plain(event.title) or _plain((track or {}).get("title"))
    album = _plain(event.album) or _plain((track or {}).get("album"))
    playlist_name = _plain(event.playlist_name) or _plain(
        labels["playlists"].get(playlist_id or "")
    )
    keys: list[tuple[str, str]] = []
    for key_provider, catalog in event.catalog_keys:
        if key_provider in PROVIDERS and isinstance(catalog, str) and _CATALOG.fullmatch(catalog):
            keys.append((key_provider, catalog))
    return {
        "kind": kind,
        "provider": provider,
        "scope": scope,
        "action": action,
        "canonical_id": canonical,
        "playlist_id": playlist_id,
        "playlist_name": playlist_name,
        "artist": artist,
        "title": title,
        "album": album,
        "reason": reason,
        "hold_origin": hold,
        "caused_by_provider": cause_provider,
        "caused_by_scope": cause_scope,
        "catalog_keys": tuple(sorted(set(keys))),
        "run_id": run_id,
        "run_mode": run_mode,
    }


def _labels(conn: sqlite3.Connection, events: list[RecordingEvent]) -> dict[str, dict[str, Any]]:
    canonicals = sorted(
        {event.canonical_id for event in events if isinstance(event.canonical_id, str)}
    )
    playlists = sorted(
        {event.playlist_id for event in events if isinstance(event.playlist_id, str)}
    )
    tracks: dict[str, dict[str, str]] = {}
    names: dict[str, str] = {}
    if canonicals:
        marks = ",".join("?" for _ in canonicals)
        for row in conn.execute(
            f"""
            SELECT canonical_id, display_artist, display_title, display_album
            FROM tracks WHERE canonical_id IN ({marks})
            """,
            canonicals,
        ):
            tracks[str(row["canonical_id"])] = {
                "artist": row["display_artist"] or "",
                "title": row["display_title"] or "",
                "album": row["display_album"] or "",
            }
    if playlists:
        marks = ",".join("?" for _ in playlists)
        for row in conn.execute(
            f"""
            SELECT playlist_id, name FROM playlists
            WHERE deleted_at IS NULL AND playlist_id IN ({marks})
            """,
            playlists,
        ):
            names[str(row["playlist_id"])] = row["name"] or ""
    return {"tracks": tracks, "playlists": names}


def _plain(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", " ").split())
    if not text or _URL.search(text) or _SECRET.search(text):
        return ""
    return text[:200]


def _page(
    conn: sqlite3.Connection,
    query: str,
    kind: str,
    canonical_id: str,
    limit: int,
    offset: int,
    *,
    event_limit: int,
    event_offset: int,
    focus_provider: str,
    focus_scope: str,
) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM recording_events ORDER BY recorded_at, rowid").fetchall()
    # A line that names its song needs its catalog ids only when one song is looked up by them.
    needed = "" if canonical_id else (
        "WHERE event_id IN (SELECT event_id FROM recording_events WHERE canonical_id IS NULL)"
    )
    key_rows = conn.execute(
        f"SELECT event_id, provider, catalog_id FROM recording_event_keys {needed}"
    ).fetchall()
    keys: dict[str, list[tuple[str, str]]] = {}
    for row in key_rows:
        keys.setdefault(str(row["event_id"]), []).append(
            (str(row["provider"]), str(row["catalog_id"]))
        )
    owners: dict[tuple[str, str], set[str]] = {}
    if key_rows:
        for row in conn.execute(
            f"""
            SELECT m.provider, m.catalog_id, m.canonical_id
            FROM track_provider_bindings AS m
            JOIN (SELECT DISTINCT provider, catalog_id FROM recording_event_keys {needed}) AS k
              ON k.provider = m.provider AND k.catalog_id = m.catalog_id
            WHERE m.status = 'active'
            """
        ):
            owners.setdefault((str(row["provider"]), str(row["catalog_id"])), set()).add(
                str(row["canonical_id"])
            )
    library = {
        str(row["canonical_id"]): {
            "artist": row["display_artist"] or "",
            "title": row["display_title"] or "",
            "album": row["display_album"] or "",
        }
        for row in conn.execute(
            "SELECT canonical_id, display_artist, display_title, display_album FROM tracks"
        )
    }
    playlist_names = {
        str(row["playlist_id"]): row["name"] or ""
        for row in conn.execute("SELECT playlist_id, name FROM playlists WHERE deleted_at IS NULL")
    }
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        event = dict(row)
        event_keys = keys.get(str(event["event_id"]), [])
        linked = set()
        for key in event_keys:
            linked |= owners.get(key, set())
        stored = event["canonical_id"] if isinstance(event["canonical_id"], str) else None
        if stored:
            linked.discard(stored)
        if focus_scope and not canonical_id:
            if (
                event.get("provider") != focus_provider
                or event.get("scope") != focus_scope
                or stored
            ):
                continue
            group_id = f"scope:{event['provider'] or ''}:{event['scope'] or ''}"
            matched_by = "scope"
        elif canonical_id:
            via_catalog = canonical_id in linked and stored != canonical_id
            if stored != canonical_id and not via_catalog:
                continue
            group_id = canonical_id
            matched_by = "catalog" if via_catalog else "recording"
        elif stored:
            group_id = stored
            matched_by = "recording"
        elif len(linked) == 1:
            group_id = next(iter(linked))
            matched_by = "catalog"
        else:
            group_id = f"scope:{event['provider'] or ''}:{event['scope'] or ''}"
            matched_by = "scope"
        if event["kind"] not in KINDS or not isinstance(event["recorded_at"], str):
            continue
        event["matched_by"] = matched_by
        bucket = grouped.setdefault(
            group_id,
            {"events": [], "matched": set(), "latest": event["recorded_at"]},
        )
        bucket["events"].append(event)
        bucket["matched"].add(matched_by)
        bucket["latest"] = max(bucket["latest"], event["recorded_at"])
    if not query:
        # Only a search has to read every song. This page needs the newest ones, and all
        # that share the time of the last one, because those are sorted by title.
        counts = _counts(list(grouped.values()))
        if kind != "all":
            grouped = {
                group_id: bucket for group_id, bucket in grouped.items()
                if any(event["kind"] == kind for event in bucket["events"])
            }
        total = len(grouped)
        newest = sorted((bucket["latest"] for bucket in grouped.values()), reverse=True)
        last = newest[min(offset + limit, total) - 1] if newest else ""
        grouped = {
            group_id: bucket for group_id, bucket in grouped.items() if bucket["latest"] >= last
        }
    for bucket in grouped.values():
        bucket["events"] = [
            _public_event(event, playlist_names, event["matched_by"]) for event in bucket["events"]
        ]
    recordings = [_recording(group_id, bucket, library) for group_id, bucket in grouped.items()]
    searched = [item for item in recordings if _matches(item, query)]
    if query:
        counts = _counts(searched)
    selected = searched if kind == "all" else [_filter_kind(item, kind) for item in searched]
    selected = [item for item in selected if item["events"]]
    selected.sort(key=lambda item: (item["latest"], item["title"].casefold(), item["group_id"]))
    selected.reverse()
    if query:
        total = len(selected)
    page = selected[offset : offset + limit]
    focused = bool(canonical_id or focus_scope)
    for item in page:
        _window_events(item, event_offset if focused else 0, event_limit)
        item.pop("group_id", None)
        item.pop("latest", None)
        item.pop("search", None)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "event_limit": event_limit,
        "counts": counts,
        "limitations": list(HISTORY_LIMITATIONS),
        "recordings": page,
    }


def _window_events(recording: dict[str, Any], event_offset: int, event_limit: int) -> None:
    events = recording["events"]
    total = len(events)
    offset = min(max(event_offset, 0), total)
    end = total - offset
    start = max(0, end - event_limit)
    recording["events_total"] = total
    recording["events_offset"] = offset
    recording["events_truncated"] = start > 0
    recording["events"] = events[start:end]


def _recording(
    group_id: str, bucket: dict[str, Any], library: dict[str, dict[str, str]]
) -> dict[str, Any]:
    events = bucket["events"]
    events.sort(key=lambda item: (item["recorded_at"], item["event_id"]))
    track = library.get(group_id) if not group_id.startswith("scope:") else None
    earliest = next((item for item in events if item.get("title") or item.get("artist")), None)
    saved_artist = earliest["artist"] if earliest else ""
    saved_title = earliest["title"] if earliest else ""
    saved_album = earliest["album"] if earliest else ""
    catalog_only = "catalog" in bucket["matched"] and "recording" not in bucket["matched"]
    current_library_title = ""
    if track and catalog_only:
        artist, title, album = (
            _plain(track["artist"]),
            _plain(track["title"]),
            _plain(track["album"]),
        )
        in_library = True
    elif track:
        lib_artist = _plain(track["artist"])
        lib_title = _plain(track["title"])
        lib_album = _plain(track["album"])
        in_library = True
        renamed = bool(saved_title) and (
            saved_title != lib_title or (saved_artist != "" and saved_artist != lib_artist)
        )
        if renamed:
            artist, title, album = saved_artist or lib_artist, saved_title, saved_album or lib_album
            current_library_title = lib_title
        else:
            artist, title, album = lib_artist, lib_title, lib_album
    else:
        artist, title, album = saved_artist, saved_title, saved_album
        in_library = False
    if not title and events:
        title = events[-1]["place_label"]
    shown = []
    for item in events:
        saved_line_title = item.get("title") or ""
        saved_line_artist = item.get("artist") or ""
        public = {
            key: value
            for key, value in item.items()
            if key not in {"playlist_name", "artist", "title", "album"}
        }
        if saved_line_title and saved_line_title != title:
            public["recorded_title"] = saved_line_title
            public["recorded_artist"] = saved_line_artist
        shown.append(public)
    matched = (
        "catalog"
        if "catalog" in bucket["matched"] and "recording" not in bucket["matched"]
        else ("scope" if bucket["matched"] == {"scope"} else "recording")
    )
    if "catalog" in bucket["matched"] and matched == "recording":
        matched = "catalog"
    blob = " ".join(
        [
            artist,
            title,
            album,
            current_library_title,
            "" if group_id.startswith("scope:") else group_id,
            *(item.get("title") or "" for item in events),
            *(item.get("artist") or "" for item in events),
            *(item["playlist_name"] for item in events),
            *(item["place_label"] for item in events),
        ]
    )
    return {
        "group_id": group_id,
        "latest": bucket["latest"],
        "search": blob.casefold(),
        "canonical_id": None if group_id.startswith("scope:") else group_id,
        "artist": artist,
        "title": title or "Untitled recording",
        "album": album,
        "in_library": in_library,
        "current_library_title": current_library_title,
        "matched_by": matched,
        "events_total": len(shown),
        "events_offset": 0,
        "events_truncated": False,
        "events": shown,
    }


def _public_event(
    event: dict[str, Any], playlist_names: dict[str, str], matched_by: str
) -> dict[str, Any]:
    provider = event["provider"] if event["provider"] in PROVIDERS else None
    scope = (
        event["scope"]
        if isinstance(event["scope"], str) and _SCOPE.fullmatch(event["scope"])
        else None
    )
    playlist_id = event["playlist_id"] if isinstance(event["playlist_id"], str) else None
    playlist_name = _plain(playlist_names.get(playlist_id or "")) or _plain(event["playlist_name"])
    place = _place(provider, scope, playlist_name)
    cause = _place(
        event["caused_by_provider"],
        event["caused_by_scope"],
        playlist_names.get(
            event["caused_by_scope"][9:]
            if isinstance(event["caused_by_scope"], str)
            and event["caused_by_scope"].startswith("playlist:")
            else "",
            "",
        ),
    )
    reason = event["reason"] if event["reason"] in _REASONS else None
    kind = event["kind"]
    action = event["action"] if event["action"] in {"add", "remove"} else None
    hold = event["hold_origin"] if event["hold_origin"] in {"direct", "other_scope"} else None
    explanation = _explanation(
        kind, action, place, reason, hold, cause if hold == "other_scope" else ""
    )
    reason_label = _reason_text(reason, hold)
    if _URL.search(explanation) or _SECRET.search(explanation):
        explanation = "This line was stored without the original wording."
    return {
        "event_id": event["event_id"],
        "recorded_at": event["recorded_at"],
        "kind": kind,
        "kind_label": _KIND_LABEL[kind],
        "action": action,
        "action_label": {"add": "Add", "remove": "Remove"}.get(action or ""),
        "provider": provider,
        "provider_label": _PROVIDER_LABEL.get(provider or ""),
        "scope": scope,
        "place_label": place,
        "playlist_name": playlist_name,
        "reason": reason,
        "reason_label": reason_label,
        "hold_origin": hold,
        "hold_label": {
            "direct": "Held on this scope.",
            "other_scope": "Held because of a different scope.",
        }.get(hold or ""),
        "caused_by_label": cause or None,
        "explanation": explanation,
        "run_mode": event["run_mode"] if event["run_mode"] in RUN_MODES else None,
        "run_mode_label": _MODE_LABEL.get(event["run_mode"] or ""),
        "matched_by": matched_by,
        "artist": _plain(event["artist"]),
        "title": _plain(event["title"]),
        "album": _plain(event["album"]),
    }


def _place(provider: object, scope: object, playlist_name: str) -> str:
    if not isinstance(provider, str) or provider not in _PROVIDER_LABEL:
        if scope == "likes":
            return "your likes"
        return f"playlist {playlist_name}" if playlist_name else ""
    service = _PROVIDER_LABEL[provider]
    if scope == "apple_library":
        return "Apple Music library"
    if scope == "likes":
        if provider == "apple":
            return "Apple Music favorites"
        if provider == "ytm":
            return "YouTube Music likes"
        if provider == "spotify":
            return "Spotify Liked songs"
        return f"{service} likes"
    if isinstance(scope, str) and scope.startswith("playlist:"):
        return f"{service} playlist {playlist_name or 'untitled'}"
    return service


def _explanation(
    kind: str,
    action: str | None,
    place: str,
    reason: str | None,
    hold: str | None,
    cause: str,
) -> str:
    place = place or "this scope"
    subject = {"add": "Add", "remove": "Remove"}.get(action or "", "This recording")
    why = _reason_text(reason, hold)
    if kind == "blocker" and reason == "run_delete_cap" and not cause:
        return f"{subject} on {place} was held because deletions across the run exceeded the limit."
    if kind == "blocker" and hold == "direct":
        head = f"{subject} on {place} was held on this scope."
    elif kind == "blocker" and hold == "other_scope":
        if cause:
            head = f"{subject} on {place} was held because {cause} was held."
        else:
            head = f"{subject} on {place} was held because of a different scope."
    elif kind == "blocker":
        head = f"{subject} on {place} did not proceed."
    elif kind == "preview":
        head = f"{subject} on {place} was previewed."
    elif kind == "plan":
        head = f"{subject} on {place} was planned."
    elif kind == "observation":
        head = f"{subject} on {place} was observed."
    elif kind == "attempt":
        head = f"{subject} on {place} was attempted."
    elif kind == "confirmed":
        head = f"{subject} on {place} was confirmed."
    else:
        head = f"{subject} on {place} is uncertain."
    return f"{head} {why}"


def _reason_text(reason: str | None, hold: str | None) -> str:
    if reason == "over_delete_ratio" and hold == "other_scope":
        return "Another scope would delete more than its allowed share, so this change was held."
    if reason == "unverified_removal" and hold == "other_scope":
        return "A removal on another scope was not verified, so this change was held."
    return _REASONS.get(reason or "", "No further detail was stored.")


def _matches(recording: dict[str, Any], query: str) -> bool:
    if not query:
        return True
    return query.casefold() in recording["search"]


def _filter_kind(recording: dict[str, Any], kind: str) -> dict[str, Any]:
    events = [event for event in recording["events"] if event["kind"] == kind]
    return {**recording, "events": events}


def _counts(recordings: list[dict[str, Any]]) -> dict[str, int]:
    counts = {kind: 0 for kind in KINDS}
    events = 0
    for recording in recordings:
        for event in recording["events"]:
            events += 1
            counts[event["kind"]] += 1
    counts["recordings"] = len(recordings)
    counts["events"] = events
    return counts
