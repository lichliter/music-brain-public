"""Run per-song sync of playlists and likes: a preview, an approved apply, or the routine pass.

Order of a run: take the shared job lock, read every copy, identify entries
from stored bindings, plan each playlist, check safety limits, back up the
database and the reads, then write and save each playlist's checkpoint right
after its own writes. A preview never writes anything, locally or remotely.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
from base64 import b64decode
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched, groupby
from pathlib import Path
from typing import Any

from music_brain import spotify_budget
from music_brain.auth.guard import CredentialsChanged, update_account_if_current
from music_brain.auth.spotify import SPOTIFY_WRITE_SCOPES, granted_scopes
from music_brain.config import Settings
from music_brain.db import (
    Database,
    cooldown_deadline,
    fail_abandoned_runs,
    set_catalog_cooldown,
    utcnow,
)
from music_brain.history import RecordingEvent, new_history_run_id, remember_db
from music_brain.ingest.apple import cloud_status_titles
from music_brain.ingest.backup import (
    PLAYLIST_READS,
    prune_routine_backups,
    register_routine_backup,
)
from music_brain.ingest.http import (
    ProviderAuthExpired,
    ProviderRequestError,
    request_error_details,
)
from music_brain.ingest.models import valid_library_song_id
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.exclusions import load_exclusions, pair_excluded
from music_brain.matching.normalize import normalize_text
from music_brain.playlist_ownership import one_way_sql, owned_playlist_sql
from music_brain.playlist_sync import clean_ups, likes, vibes
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import (
    LIKES,
    MAX_ADD_ATTEMPTS,
    PROVIDERS,
    USABLE,
    CopyPlan,
    CopyRead,
    CopyState,
    Entry,
    Op,
    PlaylistPlan,
    Want,
    confirm_writes,
    plan_playlist,
)
from music_brain.playlist_sync.reads import (
    AppleReader,
    RawEntry,
    RawRead,
    read_spotify,
    read_ytm,
)
from music_brain.secrets_store import SecretsStore, generation_of
from music_brain.spotify_jobs import spotify_job
from music_brain.sync.live import snapshot_database
from music_brain.sync.settings import read_sync_settings
from music_brain.sync.writers import (
    WRITERS,
    PlaylistObservationInvalid,
    WriteSkipped,
    provider_clients,
)

log = logging.getLogger(__name__)

_WRITE_SCOPES = frozenset(SPOTIFY_WRITE_SCOPES).difference(
    {
        "user-read-private",
        "user-library-read",
        "playlist-read-private",
        "playlist-read-collaborative",
    }
)

# A routine run sends each service at most this many adds. The rest go out on later runs.
MAX_ADDS_PER_RUN = 500
# Small per-copy removal allowance, independent of playlist size.
REMOVALS_ALWAYS_ALLOWED = 2
RECEIPTS_KEPT = 240  # about ten days
# This many refused writes in a row mean the playlist is at fault, not one song.
MAX_REFUSALS = 3
# For this long after our own write, a service may still answer with the older list.
SETTLE = timedelta(hours=1)
# A failed read gets one more try after this pause, unless the reason will last.
READ_RETRY_SECONDS = 3.0
# Songs a run may queue for lookup. The routine allows 20 requests per service.
LOOKUPS_PER_RUN = 20
_LASTING = frozenset({"missing", "rate_limited"})
_ENDS_BY_ITSELF = frozenset({"rate_limited", "spotify_budget"})
_BATCH = {"spotify": 100, "apple": 25, "ytm": 50}


class AuthPaused(Exception):
    def __init__(self, provider: str, generation: str | None) -> None:
        super().__init__(provider)
        self.provider = provider
        self.generation = generation


@dataclass
class Target:
    playlist_id: str
    name: str
    mirror: bool
    desired: dict[str, Want] | None
    remotes: dict[str, str]
    states: dict[str, CopyState]
    # Services without a copy, which get one once there is a song for it.
    absent: list[str] = field(default_factory=list)
    # The owner changed how it syncs, so what was saved before that no longer counts.
    restarted: bool = False


def scope_of(playlist_id: str) -> str:
    """The name the rest of the app has for this list."""
    return LIKES if playlist_id == LIKES else f"playlist:{playlist_id}"


@dataclass
class Outcome:
    created: list[dict] = field(default_factory=list)
    # Writes that a service accepted: the playlist, the service and the song.
    done: list[tuple[str, str, Op]] = field(default_factory=list)
    sent: Counter = field(default_factory=Counter)
    skipped: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def eligible_sql(adopted: bool = True) -> str:
    state = (
        "LEFT JOIN playlist_sync_state s USING (playlist_id)" if adopted
        else "LEFT JOIN (SELECT NULL AS playlist_id, NULL AS desired_json, NULL AS adopted_at) s "
        "USING (playlist_id)"
    )
    return f"""
        SELECT pl.playlist_id, pl.name, pl.sync_mode, s.desired_json, s.adopted_at = ''
        FROM playlists pl {state}
        WHERE pl.deleted_at IS NULL AND (
            (pl.sync_mode = 'two_way' AND {owned_playlist_sql("pl.playlist_id")})
            OR (pl.sync_mode = 'from_ytm' AND {one_way_sql("pl.playlist_id")}))
        ORDER BY pl.name COLLATE NOCASE, pl.playlist_id
    """


def has_state_tables(conn) -> bool:
    return conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('playlist_sync_state', 'playlist_sync_copies')"
    ).fetchone()[0] == 2


def load_targets(conn, adopt: str | set[str] | None) -> tuple[list[Target], list[str]]:
    """Adopted playlists, plus any eligible ones named for adoption. Liked songs come first.

    Likes are adopted only by their own name, never by "all". A database from before
    migration 29 has no adoptions. Only a preview reads it.
    """
    targets = []
    liked = likes.load(conn)
    if liked or (isinstance(adopt, set) and LIKES in adopt):
        desired, states = liked or (None, {})
        remotes = dict.fromkeys(PROVIDERS, LIKES)
        targets.append(Target(LIKES, likes.NAME, False, desired, remotes, states))
    eligible = set()
    tables = has_state_tables(conn)
    for pid, name, mode, desired_json, restarted in conn.execute(eligible_sql(tables)):
        eligible.add(pid)
        adopted = desired_json is not None and not restarted
        if not adopted and not (adopt == "all" or (isinstance(adopt, set) and pid in adopt)):
            continue
        remotes = {
            provider: remote
            for provider, remote in conn.execute(
                "SELECT provider, provider_playlist_id FROM playlist_provider_map "
                "WHERE playlist_id=? AND trim(provider_playlist_id) != ''",
                (pid,),
            )
        }
        states = {}
        had = set(remotes)
        for provider, remote, state_json in conn.execute(
            "SELECT provider, remote_id, state_json FROM playlist_sync_copies WHERE playlist_id=?",
            (pid,),
        ) if tables else ():
            had.add(provider)  # A copy that is gone was deleted there, so it stays gone.
            if remotes.get(provider) == remote:
                states[provider] = CopyState.load(remote, json.loads(state_json))
        desired = None
        if adopted:
            desired = {cid: Want.load(row) for cid, row in json.loads(desired_json).items()}
        mirror = mode == "from_ytm"
        absent = [p for p in PROVIDERS if p not in had]
        targets.append(
            Target(pid, name, mirror, desired, remotes, states, absent, bool(restarted))
        )
    stale = [
        row[0]
        for row in conn.execute("SELECT playlist_id FROM playlist_sync_state ORDER BY playlist_id")
        if row[0] not in eligible
    ] if tables else []
    return targets, stale


def provider_holds(conn) -> dict[str, str]:
    holds = {"apple": "connector_not_included", "ytm": "connector_not_included"}
    now = datetime.now(UTC)
    for provider, status, cooldown in conn.execute(
        "SELECT provider, auth_status, catalog_cooldown_until FROM provider_accounts"
    ):
        if provider in holds:
            continue
        if status not in ("connected", "configured"):
            holds[provider] = f"auth_{status}"
            continue
        if cooldown:
            try:
                until = datetime.fromisoformat(str(cooldown).replace("Z", "+00:00"))
            except ValueError:
                holds[provider] = "cooldown"
                continue
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            if until > now:
                holds[provider] = "cooldown"
    for provider in PROVIDERS:
        holds.setdefault(provider, None)
    return {p: r for p, r in holds.items() if r}


def _clear_expired_cooldowns(conn) -> None:
    now = datetime.now(UTC)
    for provider, cooldown in conn.execute(
        "SELECT provider, catalog_cooldown_until FROM provider_accounts "
        "WHERE catalog_cooldown_until IS NOT NULL"
    ).fetchall():
        try:
            until = datetime.fromisoformat(str(cooldown).replace("Z", "+00:00"))
        except ValueError:
            continue  # Leave unparseable deadlines held (fail closed).
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until <= now:
            set_catalog_cooldown(conn, provider, None)


def load_seed(conn, provider: str, playlist_id: str) -> list[Entry] | None:
    """The older engine's last complete checkpoint, when every item has a handle.

    Its live checkpoint is the last state it synced. An audit can refresh the
    plain observation later and hide a removal, so that is only a fallback.
    """
    row = None
    for scope in (f"live:playlist:{playlist_id}", f"playlist:{playlist_id}"):
        row = conn.execute(
            "SELECT snapshot_json, latest_read_complete FROM sync_snapshots "
            "WHERE provider=? AND scope=?",
            (provider, scope),
        ).fetchone()
        if row is not None:
            break
    if row is None or not row[1]:
        return None
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return None
    entries = []
    for item in items:
        if not isinstance(item, dict):
            return None
        catalog = item.get("catalog_id")
        handle = catalog if provider == "spotify" else item.get("library_item_id")
        if not isinstance(handle, str) or not handle.strip() or handle.startswith("pos:"):
            return None
        if provider == "apple" and not valid_library_song_id(handle):
            return None
        cid = item.get("canonical_id")
        entries.append(Entry(handle, catalog if isinstance(catalog, str) else None,
                             cid if isinstance(cid, str) else None))
    return entries


async def read_copies(
    settings: Settings,
    db: Database,
    store: SecretsStore,
    targets: list[Target],
    holds: dict[str, str],
    *,
    spotify_room: int | None,
    written: Mapping[str, str | None] | None = None,
) -> tuple[dict[tuple[str, str], RawRead], dict[str, Any]]:
    """Read each provider in parallel and its playlists one at a time.

    ``written`` is for a look right after our own writes: the version that each Spotify
    playlist has now, where nobody else changed it. The list of playlists would still
    name the one before.
    """
    from music_brain.routine.inventory import _known

    raw: dict[tuple[str, str], RawRead] = {}
    info: dict[str, Any] = {
        "spotify_pages": 0, "spotify_skipped_unchanged": 0,
        "on_spotify": None,  # what the list of playlists says, once it is read
        "gone": set(),  # copies that the list no longer names
    }

    async def provider(p: str) -> None:
        wanted = [t for t in targets if p in t.remotes]
        if not wanted:
            return
        if p in holds:
            for t in wanted:
                raw[t.playlist_id, p] = RawRead("failed", [], holds[p])
            return
        writer = WRITERS[p](settings, db, store)
        room = spotify_room if p == "spotify" else None
        reader = AppleReader(writer, settings.data_dir) if p == "apple" else None
        stopped = None

        async def read_likes(t: Target) -> RawRead:
            state = t.states.get(p)
            if state is None:
                # The older checkpoint also has likes that were sent and never showed.
                with db.connect() as conn:
                    state = CopyState(LIKES, likes.seed(conn, p) or [])
                doubted = {e.handle for e in state.entries}
            else:
                doubted = {
                    op.handle for op in state.pending
                    if op.action == "remove" and op.cid not in state.owed
                }
            return await likes.read(
                p, writer, settings.data_dir, state.entries,
                [op.catalog for op in state.pending if op.action == "add"],
                doubted=doubted, marker=state.snapshot_id, room=room,
            )

        async def read_one(t: Target) -> RawRead:
            nonlocal stopped
            remote = t.remotes[p]
            # In a routine run Spotify's pages are counted, so it waits for the next run.
            tries = 1 if room is not None else 2
            while tries:
                tries -= 1
                try:
                    if t.playlist_id == LIKES:
                        result = await read_likes(t)
                    elif p == "spotify":
                        known = written and written.get(t.playlist_id)
                        result = await read_spotify(
                            writer, remote, _what_we_left(t.states[p]) if known else None
                        )
                    elif p == "apple":
                        result = await reader.read(remote)
                    else:
                        result = await read_ytm(writer, remote, source_only=t.mirror)
                except (ProviderAuthExpired, CredentialsChanged) as exc:
                    raise AuthPaused(p, getattr(exc, "generation", None)) from exc
                except ProviderRequestError as exc:
                    if exc.auth or exc.status in (401, 403):
                        raise AuthPaused(p, getattr(exc, "generation", None)) from exc
                    if _rate_limited(db, p, exc):
                        stopped = "rate_limited"
                    result = RawRead("failed", [], stopped or f"http_{exc.status}")
                except Exception as exc:  # one broken playlist must not stop the others
                    log.warning("Playlist read failed: %s %s", p, type(exc).__name__)
                    if _rate_limited(db, p, exc):
                        stopped = "rate_limited"
                    result = RawRead("failed", [], stopped or f"error_{type(exc).__name__}")
                if result.status != "failed" or result.reason in _LASTING:
                    break
                if tries:
                    await asyncio.sleep(READ_RETRY_SECONDS)
            return result

        if wanted[0].playlist_id == LIKES:
            liked = raw[LIKES, p] = await read_one(wanted.pop(0))
            if p == "spotify":
                info["spotify_likes_requests"] = liked.requests
                room = None if room is None else room - liked.requests
            if not wanted:
                return
        unchanged: set[str] = set()
        if p == "spotify":
            inventory = {}
            if written is not None:
                for t in wanted:
                    version = written.get(t.playlist_id)
                    inventory[t.remotes[p]] = version, 1 if version else len(t.states[p].entries)
                listed = []
            else:
                listed = await writer.pages("/v1/me/playlists?limit=50", "items")
                with db.connect() as conn:
                    info["on_spotify"] = _on_spotify(listed, _known(conn))
            for row in listed:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    tracks = row.get("items") or row.get("tracks") or {}
                    total = tracks.get("total") if isinstance(tracks, dict) else None
                    inventory[row["id"]] = (row.get("snapshot_id"), total)
            pages = 0
            # Copies holding our own unconfirmed writes are read first.
            for t in sorted(wanted, key=lambda t: not (t.states.get(p) and t.states[p].pending)):
                remote = t.remotes[p]
                if remote not in inventory:
                    raw[t.playlist_id, p] = RawRead("failed", [], "missing")
                    info["gone"].add((t.playlist_id, p))
                    continue
                snapshot, total = inventory[remote]
                state = t.states.get(p)
                if (
                    state is not None and snapshot and state.snapshot_id == snapshot
                    and not state.unseen
                    # Only a read can index a new id, or say which song its tags name today.
                    and all(e.cid or not e.catalog for e in state.entries)
                ):
                    unchanged.add(t.playlist_id)
                    continue
                cost = max(1, math.ceil((total if isinstance(total, int) else 100) / 100))
                if room is not None and pages + cost > room:
                    # Read what the budget allows. The rest waits for a later run.
                    raw[t.playlist_id, p] = RawRead("failed", [], "spotify_budget")
                    continue
                pages += cost
            info["spotify_pages"] = pages
            info["spotify_skipped_unchanged"] = len(unchanged)
            snapshots = {remote: snap for remote, (snap, _) in inventory.items()}
        for t in wanted:
            key = (t.playlist_id, p)
            if key in raw:
                continue
            if t.playlist_id in unchanged:
                raw[key] = RawRead("unchanged", [])
                continue
            if stopped:
                raw[key] = RawRead("failed", [], stopped)
                continue
            result = raw[key] = await read_one(t)
            if p == "spotify" and result.status == "complete":
                # Only a complete read may stand in for an unchanged snapshot.
                result.snapshot = snapshots.get(t.remotes[p])

    outcomes = await asyncio.gather(*(provider(p) for p in PROVIDERS), return_exceptions=True)
    for p, outcome in zip(PROVIDERS, outcomes, strict=True):
        if isinstance(outcome, AuthPaused):
            raise outcome
        if isinstance(outcome, BaseException):
            if isinstance(outcome, (ProviderAuthExpired, CredentialsChanged)):
                raise AuthPaused(p, getattr(outcome, "generation", None)) from outcome
            if isinstance(outcome, ProviderRequestError) and (
                outcome.auth or outcome.status in (401, 403)
            ):
                raise AuthPaused(p, getattr(outcome, "generation", None)) from outcome
            _rate_limited(db, p, outcome)
            info.setdefault("provider_errors", {})[p] = type(outcome).__name__
            for t in targets:
                if p in t.remotes:
                    raw.setdefault((t.playlist_id, p), RawRead("failed", [], "provider_error"))
    return raw, info


def _settling(state: CopyState | None) -> bool:
    if state is None or not state.sent_at:
        return False
    sent = datetime.fromisoformat(state.sent_at.replace("Z", "+00:00"))
    return datetime.now(UTC) - sent < SETTLE


def to_copy_read(ident: Identity, provider: str, target: Target, read: RawRead) -> CopyRead:
    def saved(entries: list[Entry]) -> list[Entry]:
        """Entries of the checkpoint, as identified today."""
        return [
            Entry(e.handle, e.catalog, ident.resolve(e.cid, provider, e.catalog)
                  if e.cid else (ident.owners.get((provider, e.catalog)) if e.catalog else None),
                  hint=e.hint, owner=e.owner)
            for e in entries
        ]

    remote = target.remotes[provider]
    if read.status == "unchanged":
        state = target.states[provider]
        return CopyRead(
            remote, "unchanged", saved(state.entries), snapshot_id=state.snapshot_id,
        )
    state = target.states.get(provider)
    # A row may be a song we sent, under another id. A new like may be one that the
    # service moved to another release.
    sent = bool(state and state.pending)
    moved = target.playlist_id == LIKES
    known = {e.handle for e in state.entries} if state else set()
    entries = []
    for r in read.entries:
        cid = ident.identify(provider, r)
        tags = r.track or r.tags
        entries.append(Entry(
            r.handle, r.catalog, cid, hint=None if cid else ident.hint(tags),
            alike=(
                ident.alike(tags) if sent or (moved and r.handle not in known) else frozenset()
            ),
        ))
    entries += saved(read.still)
    settling = _settling(state)
    # A list that may be out of date must be read again, whatever its snapshot says.
    snapshot = None if settling else read.snapshot
    return CopyRead(remote, read.status, entries, read.reason, snapshot, settling)


def restart(conn, playlist_id: str) -> None:
    """Adopt this playlist again from its copies as they are.

    The empty date says so until the next run. The row itself keeps the older engine
    away, whose checkpoints are from before the change.
    """
    now = utcnow()
    conn.execute("DELETE FROM playlist_sync_state WHERE playlist_id=?", (playlist_id,))
    conn.execute(
        "INSERT INTO playlist_sync_state (playlist_id, desired_json, adopted_at, updated_at) "
        "VALUES (?, '{}', '', ?)", (playlist_id, now),
    )


def _leave_out_deleted(targets: list[Target], raw, gone: set[tuple[str, str]]) -> None:
    """Start a playlist over without the copies that the user deleted on a service.

    A copy counts as deleted if it did not read and the service's own list does not name
    it either. Its empty checkpoint keeps it from being waited for or made again. If it
    ever comes back, it only adds songs.
    """
    for t in targets:
        lost = {
            p for p in t.remotes
            if (t.playlist_id, p) in gone and raw[t.playlist_id, p].status == "failed"
        }
        # Without its source, or without any copy, there is nothing to start from.
        if t.restarted and ({"ytm"} if t.mirror else set(t.remotes)) - lost:
            t.states |= {p: CopyState(t.remotes[p], []) for p in lost}


def _older_engine_busy(conn, playlist_id: str, restarted: bool) -> dict[str, str]:
    """Copies the older engine wrote moments ago, or has yet to finish.

    What it just sent may not show yet, and would be sent once more. It has nothing
    to send to a playlist's only copy. A like can be sent twice without harm.

    What it left unfinished counts for a day after the playlist last changed here, and
    not at all once the owner changed how it syncs. Nobody may be left to finish it.
    """
    if playlist_id == LIKES:
        return dict(conn.execute(
            "SELECT provider, 'older_sync_unfinished' FROM pending_like_writes"
        ).fetchall())
    now = datetime.now(UTC)
    return dict(conn.execute(
        """
        WITH unfinished AS (SELECT 1 FROM playlists WHERE playlist_id = :pid
            AND NOT :restarted AND updated_at > :yesterday)
        SELECT provider, 'just_written' FROM playlist_provider_map
        WHERE playlist_id = :pid AND updated_at > :recent AND 1 < (
            SELECT count(*) FROM playlist_provider_map WHERE playlist_id = :pid)
        UNION ALL SELECT provider, 'older_sync_unfinished' FROM pending_playlist_writes
        WHERE scope = 'playlist:' || :pid AND EXISTS (SELECT 1 FROM unfinished)
        UNION ALL SELECT destination, 'older_sync_unfinished' FROM pending_removal_evidence
        WHERE destination_scope = 'playlist:' || :pid AND EXISTS (SELECT 1 FROM unfinished)
        """,
        {
            "pid": playlist_id, "restarted": restarted, "recent": (now - SETTLE).isoformat(),
            "yesterday": (now - timedelta(days=1)).isoformat(),
        },
    ).fetchall())


def plan_all(
    conn, ident: Identity, targets: list[Target], raw: dict[tuple[str, str], RawRead],
    *, unattended: bool = False,
) -> tuple[list[PlaylistPlan], list[dict]]:
    """A copy that does not exist yet is planned like an empty one, without a remote id."""
    plans = []
    skipped = []
    for t in targets:
        reads = {p: to_copy_read(ident, p, t, raw[t.playlist_id, p]) for p in t.remotes}
        seeds = None
        unliked = frozenset()
        if t.desired is None:
            wait = {
                p: r.reason or r.status for p, r in reads.items()
                if r.status not in ("complete", "partial") and p not in t.states
            } | _older_engine_busy(conn, t.playlist_id, t.restarted)
            if wait:
                skipped.append({
                    "playlist_id": t.playlist_id, "name": t.name,
                    "reason": "adoption_needs_every_copy", "copies": wait,
                })
                continue
            if t.playlist_id == LIKES:
                seeds = {p: likes.seed(conn, p) for p in t.remotes}
                unliked = likes.unliked_in_app(conn, ident)
            elif not t.restarted:
                seeds = {p: load_seed(conn, p, t.playlist_id) for p in t.remotes}
        reads |= {p: CopyRead("", "complete") for p in t.absent}
        plan = plan_playlist(
            t.playlist_id, mirror=t.mirror, desired=t.desired, states=t.states,
            reads=reads, ident=ident, seeds=seeds, unliked=unliked,
        )
        if unattended and plan.bootstrap_removed:
            # A first sync that would remove songs needs an approved apply.
            skipped.append({
                "playlist_id": t.playlist_id, "name": t.name,
                "reason": "adoption_would_remove",
                "songs": [_key_label(ident, plan, key) for key in plan.bootstrap_removed],
            })
            continue
        plan.statuses |= dict.fromkeys(t.absent, "not_created")
        plans.append(plan)
    return plans, skipped


def _split_parked(
    removes: list[Op], parked: dict[str, int], ident: Identity
) -> tuple[list[Op], list[Op]]:
    """Planned removals that an earlier run held, and new ones."""
    left = Counter()
    for cid, n in parked.items():
        left[ident.key(cid)] += n
    old, new = [], []
    for op in removes:
        k = ident.key(op.cid) if op.cid else None
        (old if left[k] > 0 else new).append(op)
        left[k] -= 1
    return old, new


def apply_limits(plans: list[PlaylistPlan], limits: dict, ident: Identity) -> list[dict]:
    """Routine safety: hold removals over the run or playlist limit. Spread bulk adds.

    A held removal is parked. It stays owed until the owner decides about it. Removals
    made later are judged without it. Up to ``REMOVALS_ALWAYS_ALLOWED`` new ones per
    copy always go out, unless those alone are more than a run may remove. So a big
    clean-up never holds a song removed later, there or elsewhere. Adds over a
    service's cap wait for the next run.
    """
    held = []
    max_deletes = int(limits["max_deletes_per_run"])
    max_ratio = float(limits["max_delete_ratio"])
    split = {}
    # Held songs that a partial or failed read did not show. They stay parked while
    # they are owed.
    hidden = {}
    for plan in plans:
        for p, copy in plan.copies.items():
            if state := plan.states.get(p):
                split[plan.playlist_id, p] = _split_parked(copy.removes, state.parked, ident)
                due = {ident.key(cid) for cid in state.owed}
                hidden[plan.playlist_id, p] = Counter(
                    {cid: n for cid, n in state.parked.items() if ident.key(cid) in due}
                )
    fresh = sum(len(new) for _, new in split.values())
    few = sum(len(new) for _, new in split.values() if len(new) <= REMOVALS_ALWAYS_ALLOWED)

    def too_many(count: int, run_total: int, size: int) -> str | None:
        if run_total > max_deletes:
            return "run_delete_cap"
        if count > REMOVALS_ALWAYS_ALLOWED and count / max(size, 1) > max_ratio:
            return "playlist_ratio"
        return None

    adds_left = dict.fromkeys(PROVIDERS, MAX_ADDS_PER_RUN)
    for plan in plans:
        counts = Counter()
        for cid, item in plan.desired.items():
            counts[ident.key(cid)] += item.n
        for provider, copy in plan.copies.items():
            state = plan.states.get(provider)
            if state is None:
                continue  # Never read, so nothing is planned.
            # Entries carried past a partial read are not in the playlist now.
            size = plan.sizes.get(provider, 0)
            parked, new = split[plan.playlist_id, provider]
            small = len(new) <= REMOVALS_ALWAYS_ALLOWED
            reason = "waits_for_answer"
            if new and (over_limit := too_many(len(new), few if small else fresh, size)):
                parked, new, reason = copy.removes, [], over_limit
            copy.removes = new
            if parked:
                for op in parked:
                    if op.cid:
                        state.owed[op.cid] = counts[ident.key(op.cid)]
                held.append({
                    "playlist_id": plan.playlist_id, "provider": provider, "action": "remove",
                    "count": len(parked), "reason": reason,
                })
            if plan.statuses.get(provider) in USABLE:
                state.parked = dict(
                    hidden[plan.playlist_id, provider]
                    | Counter(op.cid for op in parked if op.cid)
                )
            if (over := len(copy.adds) - adds_left[provider]) > 0:
                held.append({
                    "playlist_id": plan.playlist_id, "provider": provider, "action": "add",
                    "count": over, "reason": "deferred_to_next_run",
                })
                copy.adds = copy.adds[:adds_left[provider]]
            adds_left[provider] -= len(copy.adds)
    return held


def _digest(value) -> str:
    payload = json.dumps(value, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def playlist_hashes(plans: list[PlaylistPlan]) -> dict[str, str]:
    """One digest per playlist of exactly what would be written there."""
    hashes = {}
    for plan in plans:
        rows = [["adopt" if plan.bootstrap else "sync", "", "", ""]]
        for provider, copy in plan.copies.items():
            remote = plan.states[provider].remote_id if provider in plan.states else ""
            rows.extend(
                [f"{provider}:{remote}", op.action, op.catalog, op.handle or ""]
                for op in copy.removes + copy.adds
            )
        hashes[plan.playlist_id] = _digest(sorted(rows))
    return hashes


def plan_hash(plans: list[PlaylistPlan]) -> str:
    return _digest(sorted(playlist_hashes(plans).items()))


def approved_hashes(settings: Settings, approve: str | None) -> dict[str, str]:
    """What the approved preview would have written, playlist by playlist."""
    for path in sorted((settings.data_dir / "playlist-sync").glob("*-preview/receipt.json")):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if approve and receipt.get("plan_hash") == approve:
            return receipt.get("playlist_hashes") or {}
    return {}


def _http_status(exc: Exception) -> int | None:
    status = request_error_details(exc)[0]
    if status is None and (found := re.match(r"Server returned HTTP (\d{3})\b", str(exc))):
        return int(found[1])
    return status


def _rate_limited(db: Database, provider: str, exc: BaseException) -> bool:
    """Save a rate limit where every job looks for it before its next request."""
    if _http_status(exc) != 429:
        return False
    deadline = cooldown_deadline(request_error_details(exc)[1])
    with db.transaction() as conn:
        set_catalog_cooldown(conn, provider, deadline)
    return True


def _turned_away(exc: Exception) -> bool:
    """The login, the quota or another edit stopped this request, not one of its songs."""
    return isinstance(exc, (ProviderAuthExpired, CredentialsChanged)) or (
        _http_status(exc) in (401, 403, 409, 429)
    )


def _refused(exc: Exception) -> bool:
    """The provider answered no to this request. The next one may still work."""
    status = _http_status(exc)
    if status is None:
        return isinstance(exc, ProviderRequestError)
    return 400 <= status < 500


def _write_error(playlist_id: str, provider: str, exc: Exception) -> dict:
    return {
        "playlist_id": playlist_id, "provider": provider,
        "status": _http_status(exc), "error": type(exc).__name__,
    }


def _add_batches(size: int, adds: list[Op], tries: Mapping[str, int]) -> list[list[Op]]:
    """Songs that failed before go out last, in smaller batches and then alone.

    One bad song makes a provider refuse its whole batch, every time. Apple takes
    library files and store songs only in separate requests, so they never share a batch.
    The rest keep the order of their playlist.
    """
    batches: list[list[Op]] = []
    for tried in range(MAX_ADD_ATTEMPTS):
        ops = [op for op in adds if min(tries.get(op.catalog, 0), MAX_ADD_ATTEMPTS - 1) == tried]
        for _, kind in groupby(ops, lambda op: valid_library_song_id(op.catalog)):
            batches.extend(map(list, batched(kind, max(1, size // 10**tried))))
    return batches


async def apply_copy(writer, provider: str, remote: str, copy: CopyPlan, state: CopyState,
                     outcome: Outcome, playlist_id: str, persist, owe) -> None:
    """Save each write as pending before sending it, so the next read can explain it."""
    size = (likes.BATCH if playlist_id == LIKES else _BATCH)[provider]
    refusals = writes = 0
    clear = not state.pending  # Every write so far had a plain answer.

    async def send(ops: list[Op], call, *args) -> list | None:
        """Send one saved request. None means the provider refused it."""
        nonlocal refusals, writes, clear
        state.pending.extend(ops)
        state.sent_at = utcnow()
        persist()
        try:
            result = await call(*args)
        except Exception as exc:
            clear = False
            if _turned_away(exc):
                del state.pending[-len(ops):]
                raise
            # A removal that keeps failing must not stop the rest of its playlist.
            # It stays owed, so whether it landed shows on the next read. A like can
            # be sent twice, so an unclear answer need not stop the others either.
            harmless = ops[0].action == "remove" or playlist_id == LIKES
            if not _refused(exc) and not (harmless and _http_status(exc)):
                raise
            refusals += 1
            outcome.errors.append(_write_error(playlist_id, provider, exc))
            if ops[0].action == "add" and _http_status(exc):
                # A plain no, so nothing was added. That is one failed try per song.
                del state.pending[-len(ops):]
                for catalog in {op.catalog for op in ops}:
                    state.failed_adds[catalog] = state.failed_adds.get(catalog, 0) + 1
            return None
        refusals = 0
        writes += 1
        return result or []

    version = state.snapshot_id
    if provider == "spotify":
        writer.snapshot_id = None
        if playlist_id != LIKES:
            # Our own write changes the snapshot. Read the copy again next time.
            state.snapshot_id = None
        by_handle: dict[str, list[Op]] = {}
        for op in copy.removes:
            by_handle.setdefault(op.handle or op.catalog, []).append(op)
        for batch in batched(sorted(by_handle), size):
            ops = [op for handle in batch for op in by_handle[handle]]
            rows = [{"catalog_id": handle} for handle in batch]
            if (
                refusals == MAX_REFUSALS
                or await send(ops, writer.remove_playlist_items, remote, rows) is None
            ):
                owe([op.cid for op in ops if op.cid])
                continue
            outcome.sent["spotify_remove"] += len(ops)
            outcome.done.extend((playlist_id, provider, op) for op in ops)
    else:
        remove = writer.remove_playlist_items
        if provider == "apple":
            remove = partial(remove, exact_row=True)
        for op in copy.removes:
            row = {"library_item_id": op.handle, "catalog_id": op.catalog}
            try:
                refused = (
                    refusals == MAX_REFUSALS or await send([op], remove, remote, [row]) is None
                )
            except WriteSkipped as exc:
                # Checked before anything is sent. A failed re-read is worth
                # another try; a refusal is final.
                state.pending.pop()
                if isinstance(exc, PlaylistObservationInvalid) and op.cid:
                    owe([op.cid])
                outcome.skipped.append({
                    "playlist_id": playlist_id, "provider": provider, "action": "remove",
                    "cid": op.cid, "reason": type(exc).__name__,
                })
                continue
            if refused:
                owe([op.cid] if op.cid else [])
                continue
            outcome.sent[f"{provider}_remove"] += 1
            outcome.done.append((playlist_id, provider, op))
    refusals = 0  # A removal that keeps failing must not hold back new songs.
    for batch in _add_batches(size, copy.adds, state.failed_adds):
        if refusals == MAX_REFUSALS:
            break
        handles = await send(
            batch, writer.add_playlist_items, remote, [op.catalog for op in batch]
        )
        if handles is None:
            continue
        for op, handle in zip(batch, handles, strict=True):
            op.handle, op.ok = handle, True
        outcome.sent[f"{provider}_add"] += len(batch)
        outcome.done.extend((playlist_id, provider, op) for op in batch)
    if provider == "spotify" and clear and _only_ours(version, writer.snapshot_id, writes):
        copy.version = writer.snapshot_id


def _only_ours(before: str | None, after: str | None, writes: int) -> bool:
    """Whether a Spotify playlist went from one version to the other by our writes alone.

    A version starts with the number of changes so far, in four of its 24 bytes. Spotify
    does not promise that. If it ever looks different, the whole list is read as before.
    """
    counts = []
    for version in (before, after):
        try:
            raw = b64decode(version or "", validate=True)
        except ValueError:
            return False
        if len(raw) != 24:
            return False
        counts.append(int.from_bytes(raw[:4], "big"))
    return counts[1] - counts[0] == writes


def _what_we_left(state: CopyState) -> list[RawEntry]:
    """The rows of the checkpoint that our writes did not remove."""
    gone = {op.handle for op in state.pending if op.action == "remove"}
    return [RawEntry(e.handle, e.catalog, None) for e in state.entries if e.handle not in gone]


def save_plan(db: Database, plan: PlaylistPlan) -> None:
    now = utcnow()
    wanted = {cid: item.dump() for cid, item in sorted(plan.desired.items()) if item.n > 0}
    if plan.playlist_id == LIKES:
        with db.transaction(immediate=True) as conn:
            likes.save(conn, wanted, plan.states)
        return
    desired = json.dumps(wanted, separators=(",", ":"))
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """INSERT INTO playlist_sync_state (playlist_id, desired_json, adopted_at, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT (playlist_id) DO UPDATE
               SET desired_json=excluded.desired_json, updated_at=excluded.updated_at,
                   adopted_at=CASE adopted_at WHEN '' THEN excluded.adopted_at
                                              ELSE adopted_at END""",
            (plan.playlist_id, desired, now, now),
        )
        for provider, state in sorted(plan.states.items()):
            if not state.remote_id:
                continue  # not created yet
            conn.execute(
                """INSERT INTO playlist_sync_copies
                       (playlist_id, provider, remote_id, state_json, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (playlist_id, provider) DO UPDATE
                   SET remote_id=excluded.remote_id, state_json=excluded.state_json,
                       updated_at=excluded.updated_at""",
                (plan.playlist_id, provider, state.remote_id,
                 json.dumps(state.dump(), separators=(",", ":")), now),
            )


def _owe_removals(
    plan: PlaylistPlan, provider: str, ident: Identity, cids: list[str] | None = None
) -> None:
    """A removal that may not have been sent is owed. One that landed leaves no surplus."""
    counts: Counter[str] = Counter()
    for cid, item in plan.desired.items():
        counts[ident.key(cid)] += item.n
    state = plan.states[provider]
    if cids is None:
        cids = [op.cid for op in plan.copies[provider].removes if op.cid]
    for cid in cids:
        state.owed[cid] = counts[ident.key(cid)]


def _auth_error(exc: ProviderRequestError) -> ProviderRequestError | None:
    # A later batch's 401/403 is wrapped as an ambiguous write with no status.
    for err in (exc, exc.__cause__):
        if isinstance(err, ProviderRequestError) and (err.auth or err.status in (401, 403)):
            return err
    return None


def _generation(err) -> str | None:
    return getattr(err, "generation", None) or getattr(err, "request_generation", None)


async def create_copy(settings, db, store, writer, provider: str, plan: PlaylistPlan) -> str | None:
    """Create a playlist's missing copy. Its id is saved before any song is sent.

    An earlier try may have worked without telling us. Then its empty playlist is
    used. If the user has another one of that name there, nothing is created.
    """
    from music_brain.routine.fetch import list_libraries

    with db.connect() as conn:
        name, about = conn.execute(
            "SELECT name, coalesce(description, '') FROM playlists WHERE playlist_id=?",
            (plan.playlist_id,),
        ).fetchone()
        mapped = {row[0] for row in conn.execute(
            "SELECT provider_playlist_id FROM playlist_provider_map WHERE provider=?", (provider,)
        )}
    if provider == "apple" and name.strip().casefold() in cloud_status_titles(settings.data_dir):
        return None
    skip = {p: "not_needed" for p in PROVIDERS if p != provider}
    libraries, errors = await list_libraries(settings, db, store, skip=skip)
    if provider in errors or provider not in libraries:
        raise ProviderRequestError("The playlists on this service could not be listed.")
    same = [
        entry.remote_id for entry in libraries[provider].values()
        if entry.owner and normalize_text(entry.name) == normalize_text(name)
    ]
    if not same:
        remote = await writer.create_playlist(name, about)
    elif len(same) == 1 and same[0] not in mapped:
        (remote,) = same
        target = Target(plan.playlist_id, name, False, None, {provider: remote}, {})
        raw, _ = await read_copies(settings, db, store, [target], {}, spotify_room=None)
        read = raw[plan.playlist_id, provider]
        if read.status != "complete" or read.entries:
            return None
    else:
        return None
    plan.states[provider].remote_id = remote
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO playlist_provider_map (playlist_id, provider, provider_playlist_id) "
            "VALUES (?,?,?)", (plan.playlist_id, provider, remote),
        )
    return remote


def _save_list_cooldowns(db: Database, errors: Mapping[str, Any]) -> None:
    for provider, info in errors.items():
        if provider in PROVIDERS and isinstance(info, dict) and info.get("status") == 429:
            with db.transaction() as conn:
                set_catalog_cooldown(
                    conn, provider, cooldown_deadline(info.get("retry_after"))
                )


def _on_spotify(rows: list, known: list) -> tuple[dict[str, Any], set[str]] | None:
    """What is on the user's list, and which of it has songs. None if nobody knows whose it is.

    It costs no request. The owner of a playlist that we sync is the user. take_in asks
    Spotify who the user is before it takes one in.
    """
    from music_brain.routine.inventory import RemoteEntry

    ours = {link.remote_id for link in known if link.provider == "spotify" and link.is_owner}
    found = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            owner, songs = row.get("owner"), row.get("items") or row.get("tracks")
            found.append((
                row["id"], str(row.get("name") or "").strip(),
                owner.get("id") if isinstance(owner, dict) else None,
                songs.get("total") if isinstance(songs, dict) else None,
            ))
    users = {owner for remote, _, owner, _ in found if remote in ours}
    if found and not users:
        return None
    return {
        remote: RemoteEntry("spotify", remote, name, owner in users, False)
        for remote, name, owner, _ in found
    }, {remote for remote, *_, total in found if total != 0}


def _same_playlist(conn, copies: dict[str, RawRead]) -> bool:
    """Whether new playlists of one name are certainly one playlist.

    A wrong yes would mix two lists on the user's accounts, so any doubt is a no. Every
    song of the smaller ones must be in the largest: at least three, or two if they are
    equal. Only a Bind or Link that we have says that two rows are one song. With an equal
    recording code alone, the app may still store two songs and send both to every copy.
    """
    if any(read.status != "complete" or not read.entries for read in copies.values()):
        return False
    ident, exclusions = Identity(conn), load_exclusions(conn)
    songs = {provider: defaultdict(set) for provider in copies}
    for provider, read in copies.items():
        for row in read.entries:
            cid = ident.identify(provider, row)
            # Review may still have to say which song it is.
            sure = cid and cid not in ident.questioned[provider]
            songs[provider][ident.key(cid) if sure else None].add(row.catalog)
    largest = max(songs, key=lambda provider: len(songs[provider]))
    for provider in songs.keys() - {largest}:
        smaller, all_of_them = songs[provider], songs[largest]
        if None in smaller or not smaller.keys() <= all_of_them.keys():
            return False
        if len(smaller) < (2 if len(smaller) == len(all_of_them) else 3):
            return False
        if any(
            pair_excluded(exclusions, provider, a or "", largest, b or "")
            for key, catalogs in smaller.items() for a in catalogs for b in all_of_them[key]
        ):
            return False
    return True


async def take_in(
    settings, db, store, holds: Mapping[str, str], *, spotify_room: int | None = None,
    trouble: set[str] | None = None, on_spotify: tuple[dict[str, Any], set[str]] | None = None,
    gone: set[tuple[str, str]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Take in the user's new playlists, and say which ones have to wait.

    Playlists that are new on several services under one name may be different ones. They
    are taken in as one playlist if ``_same_playlist`` is certain, else left alone. So is
    a new one whose name is there twice on one service, or belongs to one that syncs.

    Spotify counts requests, so it is asked only if another service has a new playlist, or
    if ``on_spotify`` has one. That is what the read of its known ones saw, or None if
    there was none. ``trouble`` gets what could not be read, and ``gone`` the known copies
    that the lists no longer name.
    """
    from music_brain.routine.adoption import pair_new_playlists, playlist_id_for
    from music_brain.routine.fetch import list_libraries
    from music_brain.routine.inventory import _known, classify_inventory

    skip = {**holds, "spotify": "read_later"}
    libraries, errors = await list_libraries(settings, db, store, skip=skip)
    _save_list_cooldowns(db, errors)
    trouble = set() if trouble is None else trouble
    with db.connect() as conn:
        known = _known(conn)
    if gone is not None:
        gone |= {(pid, p) for pid, p, _ in classify_inventory(libraries, known).missing}
    if errors.keys() != {"spotify"}:
        trouble |= {f"{p}_inventory_failed" for p in errors if p != "spotify"}
        return [], []  # The service that did not answer may have the name too.
    taken = []

    async def read(entry) -> RawRead:
        pid = playlist_id_for(entry.provider, entry.remote_id)
        target = Target(pid, entry.name, False, None, {entry.provider: entry.remote_id}, {})
        raw, _ = await read_copies(
            settings, db, store, [target], {}, spotify_room=spotify_room,
        )
        found = raw[pid, entry.provider]
        if found.status == "failed":
            trouble.add("discovery_read_failed")
        return found

    async def has_songs(entry) -> bool:
        if entry.provider == "spotify" and on_spotify:
            return entry.remote_id in full
        return bool((reads.get(entry) or await read(entry)).entries)

    def hold(entry, reason: str) -> dict:
        pid = playlist_id_for(entry.provider, entry.remote_id)
        return {
            "playlist_id": pid, "name": entry.name, "provider": entry.provider, "reason": reason,
        }

    with db.connect() as conn:
        known = _known(conn)
    found = classify_inventory(libraries, known)
    reads = {entry: await read(entry) for entry in found.adopt}
    waiting = [entry for entry in found.adopt if reads[entry].entries]
    held, free = [], []
    libraries["spotify"], full = on_spotify or ({}, set())
    new = classify_inventory({"spotify": libraries["spotify"]}, known).adopt
    if waiting or not on_spotify or any(entry.remote_id in full for entry in new):
        reason = None
        if "spotify" in holds:
            reason = f"spotify_{holds['spotify']}"
        elif spotify_room == 0:
            reason = "spotify_budget"
        else:
            listed, errors = await list_libraries(
                settings, db, store, skip={p: "not_needed" for p in PROVIDERS if p != "spotify"},
            )
            _save_list_cooldowns(db, errors)
            if "spotify" in errors or "spotify" not in listed:
                error = errors.get("spotify")
                limited = isinstance(error, dict) and error.get("status") == 429
                reason = "spotify_rate_limited" if limited else "spotify_list_failed"
        if reason:
            trouble.add(reason)
            held = [hold(entry, reason) for entry in waiting]
        else:
            libraries |= listed
            free = classify_inventory(libraries, known).adopt
    found = classify_inventory(libraries, known)
    live = {
        normalize_text(link.name) for link in known
        if not link.deleted and link.sync_mode in ("two_way", "from_ytm")
    }
    clashes = []
    for provider, remote, why in found.ignored:
        if why == "ambiguous_name":
            entry = libraries[provider][remote]
            if normalize_text(entry.name):
                clashes.append(entry)
            elif await has_songs(entry):  # Only emoji or signs: no name to compare.
                held.append(hold(entry, "name_without_letters"))
    for entries in pair_new_playlists([*free, *clashes]):
        services = {entry.provider for entry in entries}
        if normalize_text(entries[0].name) in live or len(services) < len(entries):
            # Two of one name on the same service can't be told apart, nor can the ones
            # elsewhere, nor a new one and one that syncs.
            for entry in entries:
                if await has_songs(entry):
                    held += [hold(entry, "same_name") for entry in entries]
                    break
            continue
        if len(entries) == 1:
            (entry,) = entries
            copy = reads.get(entry) or await read(entry)
            if copy.entries:  # Else it is empty or did not read.
                taken.append(_save_new(db, entries, "two_way"))
            continue
        reason = "spotify_name_taken" if "spotify" in services else "same_name"
        copies = {entry.provider: reads[entry] for entry in entries if entry in reads}
        # Spotify's pages count, so it is read only if the others leave it open.
        if all(copy.status == "complete" and copy.entries for copy in copies.values()):
            copies |= {e.provider: await read(e) for e in entries if e not in reads}
        with db.connect() as conn:
            one = services == copies.keys() and _same_playlist(conn, copies)
        if one:
            taken.append(_save_new(db, entries, "two_way"))
            continue
        if services == copies.keys() and not any(copy.entries for copy in copies.values()):
            continue  # Nothing is in any of them yet, or none did read.
        if any(copy.reason in _ENDS_BY_ITSELF for copy in copies.values()):
            reason = "same_name_not_read"
        held += [hold(entry, reason) for entry in entries if entry.provider != "spotify"]
    return [new for new in taken if new], held


def _save_new(db: Database, entries, mode: str) -> dict | None:
    """Save one new playlist with the copies that it has, in the order of PROVIDERS."""
    from music_brain.routine.adoption import group_playlist_id

    first = entries[0]
    pid = group_playlist_id([(entry.provider, entry.remote_id) for entry in entries])
    with db.transaction(immediate=True) as conn:
        if conn.execute("SELECT 1 FROM playlists WHERE playlist_id=?", (pid,)).fetchone():
            return None
        conn.execute(
            "INSERT INTO playlists (playlist_id, name, description, sync_mode, sync_mode_locked) "
            "VALUES (?, ?, ?, ?, ?)",
            (pid, first.name, first.description, mode, int(mode == "from_ytm")),
        )
        for entry in entries:
            # The date is of our last write there, and there was none.
            conn.execute(
                "INSERT INTO playlist_provider_map (playlist_id, provider, provider_playlist_id, "
                "is_collaborative, updated_at) VALUES (?, ?, ?, ?, '1970-01-01T00:00:00Z')",
                (pid, entry.provider, entry.remote_id, int(entry.collaborative)),
            )
    return {
        "playlist_id": pid, "provider": first.provider, "name": first.name,
        "copies": [entry.provider for entry in entries],
    }


async def execute(
    settings, db, store, plans: list[PlaylistPlan], outcome: Outcome, ident: Identity, mode: str
) -> None:
    writers = {p: WRITERS[p](settings, db, store) for p in PROVIDERS}
    stopped: dict[str, str] = {}
    for plan in plans:
        # Every planned removal is owed before the first write is saved, so a
        # crash before a copy is reached cannot lose it. A copy that finishes
        # returns to the debt the planner left, plus any retry it asked for.
        planned_owed = {p: dict(state.owed) for p, state in plan.states.items()}
        for provider, copy in plan.copies.items():
            if copy.removes and provider in plan.states:
                _owe_removals(plan, provider, ident)

        def persist(plan=plan) -> None:
            save_plan(db, plan)

        try:
            for provider in PROVIDERS:
                copy = plan.copies.get(provider)
                if copy is None or not (copy.adds or copy.removes):
                    continue
                if (
                    provider == "spotify" and mode == "routine"
                    and (_spotify_used(db) or 0) >= spotify_budget.TARGET
                ):
                    stopped.setdefault(provider, "spotify_budget")
                if provider in stopped:
                    outcome.skipped.append({
                        "playlist_id": plan.playlist_id, "provider": provider,
                        "action": "all", "reason": stopped[provider],
                    })
                    continue
                state = plan.states[provider]
                retry: list[str] = []
                try:
                    if not state.remote_id:
                        remote = await create_copy(
                            settings, db, store, writers[provider], provider, plan
                        )
                        if remote is None:
                            outcome.skipped.append({
                                "playlist_id": plan.playlist_id, "provider": provider,
                                "action": "create", "reason": "name_taken",
                            })
                            continue
                        outcome.created.append({
                            "playlist_id": plan.playlist_id, "provider": provider,
                            "provider_playlist_id": remote,
                        })
                    writer = writers[provider]
                    if plan.playlist_id == LIKES:
                        writer = likes.LikeWriter(writer)
                    await apply_copy(
                        writer, provider, state.remote_id, copy, state, outcome,
                        plan.playlist_id, persist, retry.extend,
                    )
                except (ProviderAuthExpired, CredentialsChanged) as exc:
                    raise AuthPaused(provider, _generation(exc)) from exc
                except ProviderRequestError as exc:
                    if (auth := _auth_error(exc)) is not None:
                        raise AuthPaused(provider, _generation(auth)) from exc
                    if _rate_limited(db, provider, exc):
                        stopped[provider] = "rate_limited"
                    outcome.errors.append(_write_error(plan.playlist_id, provider, exc))
                except Exception as exc:  # one broken write must not stop the others
                    log.warning("Playlist write failed: %s %s", provider, type(exc).__name__)
                    if _rate_limited(db, provider, exc):
                        stopped[provider] = "rate_limited"
                    outcome.errors.append(_write_error(plan.playlist_id, provider, exc))
                else:
                    state.owed = planned_owed.get(provider, {})
                    if retry:
                        _owe_removals(plan, provider, ident, retry)
        finally:
            save_plan(db, plan)


async def see_writes(
    settings, db, store, plans: list[PlaylistPlan], targets: list[Target], ident: Identity,
    *, spotify_room: int | None, trouble: set[str],
) -> int:
    """Read the copies this run wrote to once more, and save the writes that show.

    YouTube Music can take a like and not keep it. So except on Spotify, a like that we
    sent counts as seen only when the next run finds it. Were it lost before that, it
    would look like an unlike.
    """
    known = {t.playlist_id: t for t in targets}
    sent = [
        (plan, replace(known[plan.playlist_id], states=plan.states, remotes={
            p: plan.states[p].remote_id for p, copy in plan.copies.items()
            if (copy.adds or copy.removes) and plan.states[p].pending
            and (copy.removes or plan.playlist_id != LIKES or p == "spotify")
        }))
        for plan in plans
    ]
    sent = [(plan, target) for plan, target in sent if target.remotes]
    if not sent:
        return 0
    raw, _ = await read_copies(
        settings, db, store, [t for _, t in sent], {}, spotify_room=spotify_room,
        written={
            plan.playlist_id: copy.version for plan, _ in sent
            if (copy := plan.copies.get("spotify"))
        },
    )
    trouble |= {f"{p}_reread_failed" for (_, p), read in raw.items() if read.status == "failed"}
    found = 0
    for plan, target in sent:
        for p in target.remotes:
            read = raw[plan.playlist_id, p]
            if read.status in ("complete", "partial"):
                state = plan.states[p]
                seen = to_copy_read(ident, p, target, read).entries
                found += confirm_writes(
                    state, seen, p, ident, adds=plan.playlist_id != LIKES or p == "spotify",
                )
                state.snapshot_id = None
                if not state.unseen and (
                    Counter(e.handle for e in state.entries) == Counter(e.handle for e in seen)
                ):
                    # Nothing else changed, so the next run need not read this one again.
                    state.snapshot_id = read.snapshot
                    place = {e.handle: i for i, e in enumerate(seen)}
                    state.entries.sort(key=lambda e, place=place: place[e.handle])
        save_plan(db, plan)
    return found


def index_unknown(
    db: Database, targets: list[Target], raw, ident: Identity, plans: list[PlaylistPlan]
) -> dict[str, int]:
    """Create recordings for unknown catalog ids and queue their first lookups.

    A row whose tags name a song this playlist already wants stands in for that
    song. As a recording of its own it would no longer do so, and the song would
    be added beside it. Only a Bind or Link in Review can settle such a row.
    """
    from music_brain.routine.lookup import note_observed
    from music_brain.sync.live_plan import index_fresh_tracks
    from music_brain.sync.live_reads import ScopeTracks

    fresh: dict[str, dict[str, ScopeTracks]] = {}
    wanted = {plan.playlist_id: {ident.key(cid) for cid in plan.desired} for plan in plans}
    for t in targets:
        if t.playlist_id not in wanted:
            continue
        for p in t.remotes:
            read = raw.get((t.playlist_id, p))
            if read is None or read.status == "failed" or (t.mirror and p != "ytm"):
                continue
            tracks = [
                r.track for r in read.entries
                if r.track is not None and ident.identify(p, r) is None
                and r.track.raw_metadata.get("source_type") != "local"
                and ident.hint(r.track) not in wanted[t.playlist_id]
            ]
            if tracks:
                fresh.setdefault(p, {})[f"playlist:{t.playlist_id}"] = ScopeTracks(tracks)
    if not fresh:
        return {}
    with db.transaction(immediate=True) as conn:
        owners = index_fresh_tracks(conn, fresh, added=set(), routine=True)
        rows = []
        for p, scopes in fresh.items():
            for scope, tracks in scopes.items():
                for track in tracks:
                    if cid := owners.get((p, track.catalog_id)):
                        rows.append((cid, p, scope_of(scope.removeprefix("playlist:"))))
        note_observed(conn, rows)
    return dict(Counter(p for _, p, _ in rows))


def queue_lookups(db: Database, plans: list[PlaylistPlan], ident: Identity) -> int:
    """Queue songs that wait for a release on a service where nobody has looked yet.

    ``find`` looks up only what is in the queue, a few songs
    per run. Neither reads these playlists. Songs that were just added go first.
    """
    from music_brain.routine.lookup import note_observed

    waiting = sorted(
        (ident.key(cid) not in plan.gained, cid, provider, plan.playlist_id,
         plan.desired[cid].provider)
        for plan in plans for provider, copy in plan.copies.items() for cid in copy.waiting
    )
    with db.transaction(immediate=True) as conn:
        looked = {tuple(row) for row in conn.execute(
            "SELECT canonical_id, provider FROM track_provider_map"
        )}
        # The routine takes no uploads from its queue.
        skip = {cid for cid, in conn.execute(
            "SELECT canonical_id FROM routine_observed_work UNION "
            "SELECT canonical_id FROM tracks WHERE coalesce(source_type, 'catalog') != 'catalog'"
        )}
        rows = {}
        for _, cid, provider, playlist_id, source in waiting:
            if (cid, provider) not in looked and cid not in skip and len(rows) < LOOKUPS_PER_RUN:
                rows.setdefault(cid, (cid, source, scope_of(playlist_id)))
        note_observed(conn, list(rows.values()))
    return len(rows)


def describe(plans, ident: Identity, targets: list[Target]) -> list[dict]:
    names = {t.playlist_id: t.name for t in targets}
    out = []
    for plan in plans:
        copies = {}
        for provider, copy in plan.copies.items():
            copies[provider] = {
                "status": plan.statuses.get(provider),
                "add": [ident.label(op.cid) for op in copy.adds],
                "remove": [ident.label(op.cid) for op in copy.removes],
                "waiting": [ident.label(cid) for cid in copy.waiting],
                "not_sticking": [ident.label(cid) for cid in copy.exhausted],
                "cannot_remove": [
                    {"song": ident.label(cid), "reason": reason}
                    for cid, reason in copy.unremovable
                ],
            }
        for provider, status in plan.statuses.items():
            copies.setdefault(provider, {"status": status})
        out.append({
            "playlist_id": plan.playlist_id,
            "name": names.get(plan.playlist_id, ""),
            "mirror": plan.mirror,
            "adopting": plan.bootstrap,
            "songs": sum(item.n for item in plan.desired.values()),
            "unidentified": plan.unidentified,
            "removed_since_last_sync": [
                _key_label(ident, plan, key) for key in plan.bootstrap_removed
            ],
            "conflicts": [_key_label(ident, plan, key) for key in plan.conflicts],
            "copies": copies,
        })
    return out


def _key_label(ident: Identity, plan: PlaylistPlan, key: str) -> str:
    if key.startswith("t:"):
        return ident.label(key[2:])
    members = ident.members.get(key[2:], [])
    return ident.label(members[0]) if members else key


def _swipe_unlikes(conn, ident, targets):
    """Apply queued unlikes after the undo window. Keep them queued until sync completes."""
    target = next((t for t in targets if t.playlist_id == LIKES), None)
    if target is None or target.desired is None:
        return {}, []
    removed, requests = {}, []
    for request, cid in conn.execute(
        "SELECT id, canonical_id FROM swipe_unlikes "
        "WHERE datetime(requested_at) <= datetime('now', '-6 minutes')"
    ):
        requests.append((request,))
        # Close Undo in the same transaction that takes this request into the plan.
        conn.execute("UPDATE sorted_likes SET taken_at=? WHERE canonical_id=?", (utcnow(), cid))
        key = ident.key(cid)
        songs = [song for song in target.desired if ident.key(song) == key]
        if not songs:
            continue
        for song in songs:
            del target.desired[song]
        for state in target.states.values():
            state.owed[songs[0]] = 0
            for entry in state.entries:
                if entry.cid is None and entry.hint == key:
                    entry.new = False
        removed[key] = songs[0]
        conn.execute(
            "INSERT OR REPLACE INTO clean_up_answers "
            "(playlist_id, canonical_id, answer, answered_at) VALUES (?, ?, 'remove', ?)",
            (LIKES, songs[0], utcnow()),
        )
    return {LIKES: removed}, requests


def _history(
    plans: list[PlaylistPlan], outcome: Outcome, targets: list[Target], mode: str,
    unliked: dict, fitting: vibes.Sorted,
) -> list[RecordingEvent]:
    """What the user changed or said, and what was sent, as lines of each song's history."""
    names = {t.playlist_id: t.name for t in targets}
    run_id = new_history_run_id("playlist-sync")

    def line(kind: str, playlist_id: str, provider: str | None, action: str, cid: str,
             reason: str, catalog: str | None = None) -> RecordingEvent:
        liked = playlist_id == LIKES
        return RecordingEvent(
            kind=kind, provider=provider, scope=scope_of(playlist_id), action=action,
            canonical_id=cid, playlist_id=None if liked else playlist_id,
            playlist_name="" if liked else names.get(playlist_id, ""), reason=reason,
            catalog_keys=((provider, catalog),) if catalog else (), run_id=run_id,
            run_mode="routine" if mode == "routine" else "live",
        )

    seen = {"add": "seen_present", "remove": "seen_absent"}
    return [
        line("observation", plan.playlist_id, provider, action, cid, seen[action])
        for plan in plans for provider, action, cid in plan.changes
    ] + [
        line("observation", playlist_id, None, "remove", cid, "unliked_on_swipe")
        for playlist_id, songs in unliked.items() for cid in songs.values()
    ] + [
        line("observation", playlist_id, None, "add", cid, why)
        for playlist_id, cid, why in fitting.added
    ] + [
        line("confirmed", playlist_id, provider, op.action, op.cid, "confirmed", op.catalog)
        for playlist_id, provider, op in outcome.done if op.cid
    ]


def totals(plans) -> dict[str, int]:
    found = Counter()
    for plan in plans:
        for provider, copy in plan.copies.items():
            found[f"{provider}_add"] += len(copy.adds)
            found[f"{provider}_remove"] += len(copy.removes)
            found[f"{provider}_waiting"] += len(copy.waiting)
            found[f"{provider}_cannot_remove"] += len(copy.unremovable)
    return dict(sorted(found.items()))


def write_receipt(settings: Settings, mode: str, receipt: dict) -> Path:
    root = settings.data_dir / "playlist-sync"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    folder = root / f"{stamp}-{mode}"
    folder.mkdir(mode=0o700)
    path = folder / "receipt.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(receipt, handle, indent=1, sort_keys=True, ensure_ascii=False)
    runs = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    for old in runs[:-RECEIPTS_KEPT]:
        shutil.rmtree(old, ignore_errors=True)
    return path


def _backup(settings, db, store, plans) -> str:
    destination = snapshot_database(settings, db, store)
    register_routine_backup(settings.backups_dir, db, destination)
    try:
        prune_routine_backups(settings.backups_dir, db, keep=settings.max_live_backups)
    except OSError:
        log.warning("Backup retention could not be completed.")
    reads = {
        plan.playlist_id: {p: [e.dump() for e in state.entries] for p, state in plan.states.items()}
        for plan in plans
    }
    path = destination / PLAYLIST_READS
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(reads, handle, separators=(",", ":"))
    return destination.name


async def run(
    settings: Settings,
    *,
    mode: str,
    adopt: str | set[str] | None = None,
    approve: str | None = None,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """``mode`` is preview, apply (needs the preview's hash) or routine.

    ``only`` leaves every playlist alone that it does not name.
    """
    if mode not in ("preview", "apply", "routine"):
        raise ValueError("mode")
    db = Database(settings.db_path)
    store = SecretsStore(settings.secrets_dir)
    fd = try_acquire_job_lock(settings.data_dir)
    if fd is None:
        return {"status": "busy", "exit_code": 0}
    # Filled in as the run goes, so that a stop halfway still says what was sent.
    result: dict[str, Any] = {"mode": mode, "started_at": utcnow()}
    try:
        async with provider_clients(), spotify_job("routine"):
            await _locked(
                settings, db, store, result, mode=mode, adopt=adopt, approve=approve, only=only,
            )
    except AuthPaused as exc:
        await update_account_if_current(
            provider=exc.provider, store=store, db=db, expected_generation=exc.generation,
            auth_status="expired", last_error="Authentication expired during playlist sync.",
        )
        result.update(status="paused_auth", provider=exc.provider, exit_code=1)
    finally:
        release_job_lock(fd)
    result["receipt_path"] = str(write_receipt(settings, mode, result))
    return result


def _app_allows_writes() -> bool:
    from music_brain.routine import cycle

    return cycle._health_allows_writes(cycle._health())


def _spotify_used(db: Database) -> int | None:
    return spotify_budget.routine_capacity(db).get("used")


def _spotify_room(db: Database, mode: str) -> int | None:
    """What a routine run may read."""
    if mode != "routine":
        return None
    used = _spotify_used(db)
    return 0 if used is None else max(0, spotify_budget.READS - used)


def _generations(store: SecretsStore) -> dict[str, str | None]:
    return {p: generation_of(store.read(p)) for p in PROVIDERS}


def _end_search_pause(
    db: Database, store: SecretsStore, start: spotify_budget.RecoverySnapshot,
    logins: dict[str, str | None], holds: Mapping[str, str], targets: list[Target],
    raw: Mapping[tuple[str, str], RawRead], outcome: Outcome, trouble: set[str],
) -> dict[str, Any]:
    """After Spotify blocked us for long, let searches start again if this whole run went well.

    A copy that an adopted playlist has lost was deleted
    there, which is no trouble. Neither is a clean-up that waits for the owner's answer.
    """
    if start.hold:
        return {"status": "held", "reasons": [start.hold]}
    if start.eligible_generation is None:
        return {"status": "not_needed", "reasons": []}
    adopted = {t.playlist_id for t in targets if t.desired is not None}
    reasons = trouble | {f"{p}_{reason}" for p, reason in holds.items()}
    for (pid, p), read in raw.items():
        if read.status == "failed" and read.reason != "missing":
            reasons.add(f"{p}_read_failed")
        elif read.status == "failed" and pid not in adopted:
            reasons.add("mapped_playlist_missing")
    if not any(p == "spotify" for _, p in raw):
        reasons.add("spotify_not_read")
    if outcome.errors:
        reasons.add("write_failed")
    reasons |= {s["reason"] for s in outcome.skipped} & {"rate_limited", "spotify_budget"}
    if not _WRITE_SCOPES.issubset(granted_scopes(store)):
        reasons.add("spotify_write_scopes")
    if logins != _generations(store):
        reasons.add("credentials_changed")
    with db.connect() as conn:
        for table in ("pending_playlist_writes", "pending_like_writes"):
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                reasons.add(table)
    if not reasons and (
        reason := spotify_budget.try_finish_recovery(db, start.eligible_generation)
    ):
        reasons.add(reason)
    return {"status": "held" if reasons else "released", "reasons": sorted(reasons)}


async def _locked(
    settings, db, store, result: dict[str, Any], *, mode, adopt, approve, only
) -> None:
    writes = mode != "preview" and not settings.read_only
    if writes and not _app_allows_writes():
        # A deploy keeps the app read-only until it is done.
        result.update(status="app_read_only", exit_code=1)
        return
    with db.connect() as conn:
        if mode != "preview" and not has_state_tables(conn):
            result.update(status="needs_migration", exit_code=1)
            return
    if writes:
        with db.transaction(immediate=True) as conn:
            fail_abandoned_runs(conn)
            if mode == "routine":
                _clear_expired_cooldowns(conn)
    pause, logins = spotify_budget.recovery_snapshot(db), _generations(store)
    trouble: set[str] = set()  # what went wrong and shows nowhere else
    with db.connect() as conn:
        holds = provider_holds(conn)
        # A routine run adopts every new playlist it found.
        targets, stale = load_targets(conn, adopt if mode != "routine" else "all")
        if only is not None:
            targets = [t for t in targets if t.playlist_id in only]
        limits = read_sync_settings(conn)
    room = _spotify_room(db, mode)
    raw, info = await read_copies(settings, db, store, targets, holds, spotify_room=room)
    on_spotify, gone = info.pop("on_spotify", ({}, set())), info.pop("gone", set())
    taken_held: list[dict] = []
    if mode == "routine" and writes:
        with db.connect() as conn:
            closed = provider_holds(conn)  # with those that stopped the reads
        result["taken_in"], taken_held = await take_in(
            settings, db, store, closed, spotify_room=_spotify_room(db, mode), trouble=trouble,
            on_spotify=on_spotify, gone=gone,
        )
        new = {item["playlist_id"] for item in result["taken_in"]}
        with db.connect() as conn:
            now = provider_holds(conn)
            found = [
                t for t in load_targets(conn, new)[0]
                if t.playlist_id in new and (only is None or t.playlist_id in only)
            ]
        # A service that has just told take_in to stop gets no writes either.
        just = {p: why for p, why in now.items() if p not in closed}
        holds = holds | just
        raw |= {key: RawRead("failed", [], just[key[1]]) for key in raw if key[1] in just}
        if found:
            targets += found
            raw |= (await read_copies(
                settings, db, store, found, now, spotify_room=_spotify_room(db, mode),
            ))[0]
        _leave_out_deleted(targets, raw, gone)
    closed = {*holds, *(["spotify"] if room == 0 else [])}
    for target in targets:
        target.absent = [p for p in target.absent if p not in closed]
    with db.transaction() as conn:
        ident = Identity(conn)
        decided = clean_ups.decisions(conn, ident, forget=writes)
    for target in targets:
        if target.desired is not None:
            clean_ups.put_back(decided, target.playlist_id, target.desired, target.states, ident)
    unliked, requests = {}, []
    if mode == "routine" and writes:
        with db.transaction(immediate=True) as conn:
            unliked, requests = _swipe_unlikes(conn, ident, targets)
    fitting = vibes.Sorted([], [], [], 0)
    with db.connect() as conn:
        plan = partial(plan_all, conn, ident, raw=raw, unattended=mode == "routine")
        plans, not_adopted = plan([t for t in targets if t.playlist_id == LIKES])
        if mode == "routine" and writes and plans:
            # New likes go onto the vibes in the same run.
            sung = {}
            with db.transaction(immediate=True) as change:
                fitting = vibes.sort(
                    change, ident, targets, raw, plans[0].desired, unliked, sung,
                )
        others, more = plan([t for t in targets if t.playlist_id != LIKES])
        plans, not_adopted = plans + others, taken_held + not_adopted + more
    digest = plan_hash(plans)
    hashes = playlist_hashes(plans)
    changed: list[str] = []
    if mode == "apply" and approve != digest:
        # One playlist that changed, or did not read, must not refuse the others.
        # Only a plan identical to its approved preview is ever written.
        approved = approved_hashes(settings, approve)
        names = {t.playlist_id: t.name for t in targets}
        same = {pid for pid in hashes if hashes[pid] == approved.get(pid)}
        changed = [names[pid] for pid in hashes if pid not in same]
        plans = [plan for plan in plans if plan.playlist_id in same]
    held: list[dict] = []
    if mode == "routine":
        # The limits neither hold nor count what the owner approved in Review or Swipe.
        approved = clean_ups.set_aside(decided, plans, ident) + clean_ups.set_aside(
            {pid: dict.fromkeys(songs, "remove") for pid, songs in unliked.items()},
            plans, ident,
        )
        held = apply_limits(plans, limits, ident)
        for copy, removes in approved:
            copy.removes = removes + copy.removes
    else:
        for plan in plans:
            for p, state in plan.states.items():
                if plan.statuses.get(p) in USABLE:
                    state.parked = {}
    result.update({
        "plan_hash": digest,
        "playlist_hashes": hashes,
        "changed_since_preview": changed,
        "read_only": settings.read_only,
        "provider_holds": holds,
        "reads": {
            "statuses": dict(Counter(
                f"{p}:{r.status}" + (f":{r.reason}" if r.reason else "")
                for (_, p), r in sorted(raw.items())
            )),
            **info,
        },
        "playlists": len(plans),
        "adopting": sum(1 for plan in plans if plan.bootstrap),
        "not_adopted": not_adopted,
        "stale_adoptions": stale,
        "totals": totals(plans),
        "held": held,
        "decided_in_review": {
            pid: dict(Counter(songs.values())) for pid, songs in decided.items()
        },
        "unliked_on_swipe": sum(map(len, unliked.values())),
        "sorted": dict(Counter(why for *_, why in fitting.added)) | {"asking": fitting.asking},
        "details": describe(plans, ident, targets),
    })
    if changed and not plans:
        result.update(status="plan_changed", exit_code=1)
        return
    if not writes:
        result.update(status="preview" if mode == "preview" else "read_only", exit_code=0)
        return
    outcome = Outcome()
    if any(c.adds or c.removes for plan in plans for c in plan.copies.values()):
        result["backup_id"] = _backup(settings, db, store, plans)
    try:
        await execute(settings, db, store, plans, outcome, ident, mode)
        with db.transaction(immediate=True) as conn:
            conn.executemany("DELETE FROM swipe_unlikes WHERE id=?", requests)
        vibes.finish(db, fitting)
    finally:
        result["created"] = outcome.created
        result["sent"] = dict(outcome.sent)
        result["write_skipped"] = outcome.skipped
        result["write_errors"] = outcome.errors
    try:
        result["adds_seen"] = await see_writes(
            settings, db, store, plans, targets, ident, spotify_room=_spotify_room(db, mode),
            trouble=trouble,
        )
        for plan in plans:
            if plan.playlist_id == LIKES:
                likes.mark_in_app(db, plan, ident)
        remember_db(db, _history(plans, outcome, targets, mode, unliked, fitting))
        result["indexed"] = index_unknown(db, targets, raw, ident, plans)
        result["queued_lookups"] = queue_lookups(db, plans, ident)
    except AuthPaused:
        raise
    except Exception as exc:  # everything is written and saved; the next run does the rest
        log.warning("Work after the playlist writes failed: %s", type(exc).__name__)
        result["afterwards_error"] = type(exc).__name__
        trouble.add("after_writes_failed")
    if mode == "routine" and only is None:
        result["spotify_recovery"] = _end_search_pause(
            db, store, pause, logins, holds, targets, raw, outcome, trouble,
        )
    result.update(
        status="applied" if not outcome.errors else "applied_with_errors",
        finished_at=utcnow(),
        exit_code=0,
    )
