"""Read-only cross-service catalog lookup.

Every remote call is a GET.
This module never likes, adds, edits, or deletes anything on a provider.
"""

import asyncio
import hashlib
import json
import math
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import batched, combinations
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from music_brain import spotify_budget
from music_brain.auth import spotify as spotify_auth
from music_brain.auth.guard import CredentialsChanged
from music_brain.auth.spotify import SpotifyAuthError, SpotifyAuthExpired, SpotifyAuthRateLimited
from music_brain.auth.ytm import YtmRedirectError
from music_brain.config import Settings
from music_brain.db import (
    Database,
    cooldown_deadline,
    read_catalog_cooldowns,
    set_catalog_cooldown,
    utcnow,
)
from music_brain.ingest.album_context import album_fields, apple_album_fields, spotify_album_fields
from music_brain.ingest.apple import load_apple_upload_ids
from music_brain.ingest.artwork import (
    apple_artwork_url,
    sanitize_artwork_url,
    spotify_artwork_url,
)
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProgressCb,
    ProviderAuthExpired,
    ProviderRequestError,
    UnsafeUrlError,
    get_response,
    raise_for_status,
    rate_limited,
    report,
    resolve_next,
)
from music_brain.ingest.models import RemoteTrack, apple_audio_traits, apple_content_rating
from music_brain.ingest.playback import apple_playback, playback_fields, spotify_playback
from music_brain.ingest.spotify import HOST as SPOTIFY_HOST
from music_brain.ingest.spotify import ORIGIN as SPOTIFY_ORIGIN
from music_brain.ingest.spotify import refresh_after_401
from music_brain.ingest.ytm import _ytm_track
from music_brain.matching.artwork_similarity import (
    COVER_RANK,
    Verdict,
    compare_artwork_urls,
    load_cached_fingerprints,
    unique_cover_match,
)
from music_brain.matching.audit import connected_providers
from music_brain.matching.exclusions import canonical_pair, load_exclusions, pair_excluded
from music_brain.matching.matcher import metadata_relation
from music_brain.matching.normalize import (
    album_variant_compatible,
    album_versions_compatible,
    catalog_search_terms,
    distinct_albums,
    extract_version_tags,
    normalize_album,
    normalize_isrc,
    normalize_text,
    split_credits,
    versions_differ,
    ytm_expanded_term,
)
from music_brain.matching.recording import recording_conflict, stored_recording
from music_brain.matching.recording_groups import (
    group_exclusions,
    group_track_ids,
    reconcile_provider_fallbacks,
    sibling_identities,
)
from music_brain.matching.tracklist_similarity import (
    TracklistContext,
    blocked_tracklist_tie,
    compare_binding_tracklists,
    compatible_tracks,
    corroborated_ytm_tracklists,
    load_cached_tracklist_context,
    private,
)
from music_brain.matching.uploads import (
    _APPLE_FILE_SLOT,
    APPLE_CLOUD_UPLOAD_OWNER,
    STANDALONE_YTM_INVENTORY,
    YTM_UPLOAD_INVENTORY_ORIGIN,
)
from music_brain.models import CatalogScope
from music_brain.playlist_ownership import not_adopted_sql, owned_playlist_sql, ytm_mirror_sql
from music_brain.secrets_store import SecretsStore, generation_of
from music_brain.spotify_telemetry import TrackedClient
from music_brain.sync.fallback import eligible_fallbacks
from music_brain.sync.known_ids import _catalog_holds, linked_copy
from music_brain.sync.snapshots import scoped_likes

_PLAUSIBLE = frozenset(
    {
        "match",
        "variant",
        "version",
        "artist_mismatch",
        "recording_mismatch",
        "album",
        "missing",
        "duration",
    }
)
_CONFIDENCE = {"isrc": 1.0, "strict_meta": 0.9, "unmatched": None}
_ISRC_CHUNK = 25
_APPLE_ISRC_MISS_TTL_HOURS = 24
NEGATIVE_CACHE_TTL_DAYS = 7
# Both scheduled and interactive lookups use "m" for the provider map.
# A recheck can renew a miss without changing an Undo receipt's updated_at.
LOOKUP_RETRY_DUE_SQL = """
    julianday(m.updated_at) <= julianday('now', :ttl)
    AND COALESCE(CASE WHEN json_valid(m.raw_json)
        THEN julianday(json_extract(m.raw_json, '$.lookup_rechecked_at'))
    END, 0) <= julianday('now', :ttl)
"""
_SCOPE_PRIORITY = {
    "likes_only": 0,
    "likes_and_paired": 1,
    "all_two_way": 2,
    "owned_playlists": 2,
}
_PROVIDER_BASE_DELAY = {"spotify": 1.5, "apple": 1.0, "ytm": 0.3}
_MAX_ADAPTIVE_DELAY = 5.0
# A normal 30–60s Spotify Retry-After should pause and resume, not drop the provider.
_CATALOG_RETRY_WAIT_BUDGET = 65.0
_ALBUM_TRACK_PAGES = 4
_ALBUM_PAGE_SIZE = 50
# ISRC siblings may reuse an album page only when duration agrees this closely.
_ISRC_ALBUM_DURATION_MS = 1500
# Store songs that proved to be one performance under two labels were at most 4.1 s apart.
_SAME_VERSION_MS = 5000


class BudgetExhausted(Exception):
    """Another attempt would exceed the request or estimated quota allowance."""

    unverified_auth = False


class _ItunesRateLimited(ProviderRequestError):
    """Rate limit from ``itunes.apple.com``. Independent of the account connector."""


@dataclass
class OperationUsage:
    requests: int = 0
    estimated_quota_units: int = 0
    retries: int = 0
    holds: int = 0
    resolved: int = 0
    reviewed: int = 0
    unavailable: int = 0
    misses: int = 0
    skipped: int = 0


@dataclass
class LookupProgress:
    scope: CatalogScope
    total: int = 0
    resolved: int = 0
    reviewed: int = 0
    unavailable: int = 0
    warnings: list[str] = field(default_factory=list)
    blocked: int = 0
    usage: dict[str, dict[str, OperationUsage]] = field(default_factory=dict)

    def operation(self, provider: str, name: str) -> OperationUsage:
        return self.usage.setdefault(provider, {}).setdefault(name, OperationUsage())

    def counts(self) -> dict[str, Any]:
        done = self.resolved + self.reviewed + self.unavailable
        remaining = self.total - done
        return {
            **asdict(self),
            "done": done,
            "remaining": remaining,
            "deferred": remaining - self.blocked,
        }

    def persist(self, conn: sqlite3.Connection, run_id: str | None) -> None:
        if run_id:
            conn.execute(
                "UPDATE sync_runs SET summary_json = ? WHERE run_id = ? AND status = 'running'",
                (json.dumps({"catalog_lookup": self.counts()}), run_id),
            )


def _parse_cooldown_until(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _catalog_hold(
    db: Database,
    provider: str,
    exc: ProviderRequestError,
    store: SecretsStore,
) -> tuple[str | None, str]:
    """Persist the full retry deadline, preserving a longer hold from another reader."""
    with db.transaction(immediate=True) as conn:
        if (
            not exc.request_generation
            or generation_of(store.read(provider)) != exc.request_generation
        ):
            return None, f"{provider}: credentials changed during lookup."
        proposed = cooldown_deadline(exc.retry_after)
        set_catalog_cooldown(conn, provider, proposed)
        deadline = read_catalog_cooldowns(conn).get(provider) or proposed
    until = _parse_cooldown_until(deadline) or datetime.fromisoformat(proposed)
    seconds = max(0.0, (until - datetime.now(UTC)).total_seconds())
    warning = (
        f"{provider}: rate limited. Cooling down until {deadline} (~{_remaining_label(seconds)})."
    )
    return deadline, warning


def _clear_expired_hold(db: Database, provider: str) -> None:
    with db.transaction(immediate=True) as conn:
        saved = read_catalog_cooldowns(conn).get(provider)
        until = _parse_cooldown_until(saved) if saved else None
        if provider == "spotify" and until is None:
            return
        if saved and (until is None or until <= datetime.now(UTC)):
            set_catalog_cooldown(conn, provider, None)


def _remaining_label(seconds: float) -> str:
    if seconds < 60:
        return f"{math.ceil(seconds)}s"
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    if not hours:
        return f"{minutes}m"
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


type CatalogAttempts = dict[str, set[str]]
_catalog_attempts: ContextVar[CatalogAttempts | None] = ContextVar("catalog_attempts", default=None)


async def resolve_missing_catalog_mappings(
    settings: Settings,
    db: Database,
    store: SecretsStore,
    progress_cb: ProgressCb = None,
    *,
    scope: CatalogScope = "likes_and_paired",
    force_retry_unavailable: bool = False,
    run_id: str | None = None,
    request_budget: int | dict[str, int] | None = None,
    only_canonical_ids: Collection[str] | None = None,
    requests_out: dict[str, int] | None = None,
    spotify_budget_job: str = "review",
    spotify_budget_db: Database | None = None,
) -> dict[str, Any]:
    """Resolve scoped mappings in priority order, checkpointing after each decision.

    ``request_budget`` is applied to each provider client separately. It counts
    every catalog GET and YouTube Music search attempt including retries
    and authenticated replays. One Spotify album fetch can still resolve every
    strict sibling without spending a search per track. A dictionary supplies
    independent allowances. Omitted providers get zero, and None removes the
    local limit. Spotify discovery also uses the shared budget. Rehearsals
    must supply the persistent database even when resolving on a clone.

    ``only_canonical_ids``, when set, searches that set and nothing else. An empty
    set performs no lookups. ``None`` keeps the full scoped backlog for the
    one-time historical backfill. A track still waiting when the budget runs out
    is not marked unavailable.

    ``requests_out``, when set, receives the requests each opened provider spent.
    """
    providers = connected_providers(db, store)
    budgets = {
        name: request_budget.get(name, 0) if isinstance(request_budget, dict) else request_budget
        for name in providers
    }
    if any(value is not None and value < 0 for value in budgets.values()):
        raise ValueError("request_budget must be non-negative.")
    work = await asyncio.to_thread(
        _missing_work,
        db,
        providers,
        scope,
        force_retry_unavailable,
        only_canonical_ids,
    )
    if attempts := _catalog_attempts.get():
        for provider, rows in work.items():
            work[provider] = [
                row for row in rows if provider not in attempts.get(row["canonical_id"], ())
            ]
    progress = LookupProgress(scope, sum(map(len, work.values())))
    stopped: set[str] = set()
    unverified_auth: list[str] = []
    with db.transaction(immediate=True) as conn:
        now = datetime.now(UTC)
        for provider, until_iso in read_catalog_cooldowns(conn).items():
            if until_iso is None:
                continue
            parsed = _parse_cooldown_until(until_iso)
            if provider == "spotify" and parsed is None:
                # An unreadable deadline must keep optional work paused, even on a clone.
                if provider in providers:
                    stopped.add(provider)
                    progress.warnings.append("spotify: invalid cooldown. Deferring catalog lookup.")
                continue
            remaining = (parsed - now).total_seconds() if parsed is not None else 0.0
            if remaining <= 0:
                set_catalog_cooldown(conn, provider, None)
            elif provider in providers:
                stopped.add(provider)
                progress.blocked += len(work[provider])
                progress.operation(provider, "cooldown").holds += 1
                progress.warnings.append(
                    f"{provider}: cooling down until {until_iso} (~{_remaining_label(remaining)}). "
                    "Skipping to avoid rate limits."
                )
        progress.persist(conn, run_id)
    await report(progress_cb, "catalog", f"Resolving {progress.total} missing catalog mappings")

    def record_hold(provider: str, exc: ProviderRequestError) -> str:
        # Record the full Retry-After before another provider can delay publication
        # of the rehearsal. Mirror the actual accepted deadline for cycle reporting.
        target = spotify_budget_db if provider == "spotify" and spotify_budget_db else db
        deadline, warning = _catalog_hold(target, provider, exc, store)
        if deadline and target.db_path != db.db_path:
            with db.transaction() as conn:
                set_catalog_cooldown(conn, provider, deadline)
        return warning

    async def resolve(provider: str, tasks: list[dict[str, Any]]) -> None:
        if not tasks or provider in stopped:
            return
        budget = budgets[provider]
        usage = progress.usage.setdefault(provider, {})
        budget_hit = False
        try:
            if budget == 0:
                raise BudgetExhausted(f"{provider}: catalog request budget of 0 reached.")
            if provider == "spotify":
                # Check before open(), which may refresh credentials over the network.
                available = spotify_budget.remaining(spotify_budget_db or db, spotify_budget_job)
                if available <= 0:
                    raise BudgetExhausted("spotify: shared catalog budget exhausted or paused.")
                budget = available if budget is None else min(budget, available)
            async with AsyncExitStack() as clients:
                query = await CatalogQueries.open(
                    provider,
                    clients,
                    db,
                    store,
                    settings.catalog_search_delay_seconds,
                    request_budget=budget,
                    usage=usage,
                )
                if provider == "spotify":
                    query.spotify_budget_job = spotify_budget_job
                    query.spotify_budget_db = spotify_budget_db
                rows = tasks
                if provider == "apple":
                    # Finish ISRCs before a text-search 429 can stop Apple.
                    rows = await _resolve_apple_isrcs(
                        query,
                        rows,
                        db,
                        progress,
                        run_id,
                        progress_cb,
                        force_retry=force_retry_unavailable,
                    )
                for priority in range(_SCOPE_PRIORITY[scope] + 1):
                    batch = [row for row in rows if row["priority"] == priority]
                    await _resolve_rows(query, batch, db, progress, run_id, progress_cb)
        except ProviderAuthExpired as exc:
            exc.provider = provider
            if exc.status == 429:
                record_hold(provider, exc)
            raise
        except CredentialsChanged:
            warning = f"{provider}: credentials changed during lookup."
        except YtmRedirectError:
            warning = f"{provider}: rejected an off-origin or redirected request."
        except BudgetExhausted as exc:
            budget_hit = True
            if exc.unverified_auth:
                unverified_auth.append(provider)
            warning = str(exc)
        except ProviderRequestError as exc:
            if exc.status == 429:
                warning = record_hold(provider, exc)
            else:
                warning = f"{provider}: read-only lookup failed."
        else:
            _clear_expired_hold(db, provider)
            return
        if not budget_hit:
            progress.blocked += len(tasks) - sum(
                item.resolved + item.reviewed + item.unavailable + item.skipped
                for item in usage.values()
            )
        progress.warnings.append(warning)
        with db.transaction() as conn:
            progress.persist(conn, run_id)

    try:
        await _run_catalog_providers(db, work, resolve)
        await report(progress_cb, "catalog", "Catalog lookup finished")
        result = {"read_only": bool(settings.read_only), **progress.counts()}
        if unverified_auth:
            result["unverified_auth"] = sorted(unverified_auth)
        return result
    finally:
        if requests_out is not None:
            requests_out.update(
                {
                    provider: sum(item.requests for item in usage.values())
                    for provider, usage in progress.usage.items()
                    if provider not in stopped
                }
            )


# A retired Apple file can leave a catalog-labelled track with no public
# identity. Its display metadata and ISRC alone cannot authorize a search.
_HAS_APPLE_FILE = f"""EXISTS (
    SELECT 1 FROM track_provider_map m WHERE m.canonical_id=t.canonical_id AND {_APPLE_FILE_SLOT}
)"""


def _public_peers(conn: sqlite3.Connection, owners: set[str]) -> set[str]:
    """Only an independent, active catalog copy can outlive the Apple file."""
    from music_brain.sync.catalog_disappearance import _trusted_id

    public = set()
    for cid, provider, catalog, raw in conn.execute(
        """SELECT b.canonical_id, b.provider, b.catalog_id, b.raw_json
           FROM track_provider_bindings b JOIN tracks t USING(canonical_id)
           WHERE b.canonical_id IN (SELECT value FROM json_each(?))
             AND b.provider IN ('spotify','ytm') AND b.status='active'
             AND coalesce(t.source_type,'catalog')='catalog' AND t.local_file_path IS NULL""",
        (json.dumps(sorted(owners)),),
    ):
        if not catalog or not _trusted_id(provider, catalog):
            continue
        try:
            meta = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict) or _ytm_private(meta):
            continue
        if all(
            isinstance(part, dict) and part.get("provider", provider) == provider
            and part.get("catalog_id", catalog) == catalog
            and not part.get("is_local") and part.get("source_type") in (None, "catalog")
            and part.get("source_kind") in (None, "catalog")
            and part.get("origin") != YTM_UPLOAD_INVENTORY_ORIGIN
            for part in (meta, meta.get("raw_metadata", {}))
        ):
            public.add(cid)
    return public


# Check again under the write lock. An upload search is a one-time
# suggestion, never a retry of a negative or a replacement for a link.
_UPLOAD_LOOKUP = f"""
    t.source_type='upload' AND m.id IS NULL
    AND NOT {STANDALONE_YTM_INVENTORY}
    AND NOT EXISTS (
        SELECT 1 FROM track_provider_map a
        WHERE a.canonical_id=t.canonical_id AND a.provider='apple' AND a.status='active'
        AND (a.catalog_id IN (SELECT value FROM json_each(:upload_ids))
             OR a.library_item_id IN (SELECT value FROM json_each(:upload_ids)))
    )
    AND EXISTS (
        SELECT 1 FROM track_provider_map src WHERE src.canonical_id=t.canonical_id
        AND src.provider IN ('apple','ytm') AND src.status='active' AND src.catalog_id!=''
    )
    AND NOT EXISTS (
        SELECT 1 FROM recording_group_members a JOIN recording_group_members b USING(group_id)
        JOIN tracks dst ON dst.canonical_id=b.canonical_id
        WHERE a.canonical_id=t.canonical_id AND COALESCE(dst.source_type,'catalog')='catalog'
    )
    AND NOT EXISTS (
        SELECT 1 FROM review_queue q WHERE q.canonical_id=t.canonical_id AND q.status='pending'
    )
    AND NOT EXISTS (
        SELECT 1 FROM track_provider_bindings b JOIN manual_exclusions e ON
            (e.provider_a=b.provider AND e.catalog_id_a=b.catalog_id AND e.provider_b='spotify')
         OR (e.provider_b=b.provider AND e.catalog_id_b=b.catalog_id AND e.provider_a='spotify')
        WHERE b.canonical_id=t.canonical_id AND b.status='active'
    )
"""


def _covered_slots(
    conn: sqlite3.Connection, slot: tuple[str, str] | None = None
) -> set[tuple[str, str]]:
    """Link and split fill-ins cover just their configured service, in either direction.

    A temporary review block still gates sync. It doesn't revoke the user's choice
    or authorize another search to replace it. Private playlist copies don't cover
    a streaming catalog lookup.
    """
    covered = set()
    for edge in eligible_fallbacks(conn, allow_upload_targets=False, slot=slot):
        metadata = _stored_metadata(edge["raw_json"])
        raw = metadata.get("raw_metadata")
        if isinstance(raw, dict) and raw.get("playable") is False:
            continue
        if not private(metadata) and metadata.get("playable") is not False:
            covered.add((edge["provider"], edge["canonical_id"]))
    return covered


def _missing_work(
    db: Database,
    providers: list[str],
    scope: CatalogScope,
    force_retry_unavailable: bool,
    only_canonical_ids: Collection[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    with db.connect() as conn:
        return lookup_work(conn, providers, scope, force_retry_unavailable, only_canonical_ids)


def lookup_work(
    conn: sqlite3.Connection,
    providers: Sequence[str],
    scope: CatalogScope,
    force_retry_unavailable: bool,
    only_canonical_ids: Collection[str] | None = None,
    *,
    select_only: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Use the same slot, coverage and miss checks for routine work and backfill."""
    found: dict[str, list[dict[str, Any]]] = {provider: [] for provider in providers}
    if not providers or (only_canonical_ids is not None and not only_canonical_ids):
        return found
    params = {
        "providers": json.dumps(providers),
        "upload_ids": json.dumps(sorted(load_apple_upload_ids()))
        if "spotify" in providers else "[]",
        "ttl": f"-{NEGATIVE_CACHE_TTL_DAYS} days",
        "force": force_retry_unavailable,
    }
    if only_canonical_ids is not None:
        # An explicit selection already gives every recording priority zero.
        scoped = "SELECT value AS canonical_id, 0 AS priority FROM json_each(:only_ids)"
        params["only_ids"] = json.dumps(sorted(set(only_canonical_ids)))
    else:
        params.update(
            likes=json.dumps(sorted(scoped_likes(conn))),
            include_likes=scope != "owned_playlists",
            priority=_SCOPE_PRIORITY[scope],
        )
        scoped = f"""
            WITH paired AS (
                SELECT playlist_id FROM playlist_provider_map
                GROUP BY playlist_id HAVING COUNT(DISTINCT provider) >= 2
            ), membership AS (
                SELECT value AS canonical_id, 0 AS priority FROM json_each(:likes)
                WHERE :include_likes = 1
                UNION ALL
                SELECT i.canonical_id, CASE WHEN paired.playlist_id IS NULL THEN 2 ELSE 1 END
                FROM playlists p JOIN playlist_items i USING (playlist_id)
                LEFT JOIN paired USING (playlist_id)
                WHERE :priority > 0
                    AND p.deleted_at IS NULL AND i.deleted_at IS NULL
                    AND {not_adopted_sql("p.playlist_id")}
                    AND json_extract(i.provider_item_meta_json, '$.local_to') IS NULL
                    AND (
                        (p.sync_mode = 'two_way' AND {owned_playlist_sql("p.playlist_id")})
                        OR (p.sync_mode = 'from_ytm' AND {ytm_mirror_sql("p.playlist_id")}
                            AND EXISTS (
                                SELECT 1 FROM playlist_item_provider_map src
                                WHERE src.playlist_item_id = i.id AND src.provider = 'ytm'
                            ))
                    )
                UNION ALL
                -- The per-song sync keeps its songs here. It owns only full trios.
                SELECT song.key, 1
                FROM playlists p JOIN playlist_sync_state state USING (playlist_id),
                    json_each(state.desired_json) AS song
                WHERE :priority > 0 AND p.deleted_at IS NULL AND p.sync_mode != 'ignored'
            )
            SELECT canonical_id, MIN(priority) AS priority FROM membership
            GROUP BY canonical_id HAVING MIN(priority) <= :priority
        """
    covered = _covered_slots(conn)
    rows = conn.execute(
        f"""
        WITH scoped AS ({scoped})
        SELECT t.canonical_id, t.display_artist AS artist, t.display_title AS title,
               t.display_album AS album, t.duration_ms, t.isrc, t.artwork_url,
               s.priority, target.value AS provider, m.status AS target_status,
               {_HAS_APPLE_FILE} AS apple_file,
               m.id IS NULL OR :force OR ({LOOKUP_RETRY_DUE_SQL}) AS due,
               CASE WHEN m.match_tier='unmatched' AND m.catalog_id IS NULL
                          AND m.library_item_id IS NULL THEN m.raw_json END AS miss
        FROM scoped s JOIN tracks t USING (canonical_id)
        CROSS JOIN json_each(:providers) AS target
        LEFT JOIN track_provider_map m
            ON m.canonical_id = t.canonical_id AND m.provider = target.value
        WHERE (COALESCE(t.source_type, 'catalog') = 'catalog'
               OR (target.value='spotify' AND {_UPLOAD_LOOKUP}))
            AND (m.id IS NULL OR (m.status = 'unavailable' AND m.match_tier != 'manual'))
            AND NOT {APPLE_CLOUD_UPLOAD_OWNER} AND NOT {_APPLE_FILE_SLOT}
        ORDER BY s.priority, COALESCE(t.source_type,'catalog')='upload', t.canonical_id
        """,
        params,
    )
    pending = []
    files = set()
    gone = _catalog_holds(conn)
    for result in rows:
        if (result["provider"], result["canonical_id"]) in covered:
            continue
        # A playlist can use any linked release. A like needs one of its own or a fill-in.
        if result["priority"] and linked_copy(
            conn, result["canonical_id"], result["provider"], gone
        ):
            continue
        row = dict(result)
        miss = row.pop("miss")
        if not row.pop("due"):
            previous = _stored_metadata(miss)
            if previous.get("origin") != "catalog_lookup":
                continue
            row["_recent_miss"] = previous
        row["retry_unavailable"] = row.pop("target_status") == "unavailable"
        row["artwork_url"] = sanitize_artwork_url(row["artwork_url"])
        if row.pop("apple_file"):
            files.add(row["canonical_id"])
        pending.append(row)
    if files:
        unsupported = files - _public_peers(conn, files)
        pending = [row for row in pending if row["canonical_id"] not in unsupported]
    if select_only:
        # Routine preselection only needs evidence for unexpired negatives.
        recent_rows = [r for r in pending if "_recent_miss" in r]
        _refresh_evidence(conn, recent_rows, candidates=[])
    else:
        _refresh_evidence(conn, pending)
    for row in pending:
        recent = row.pop("_recent_miss", None)
        if recent is not None and not _miss_changed(row, recent):
            continue
        found[row.pop("provider")].append(row)
    return found


def _refresh_evidence(
    conn: sqlite3.Connection,
    rows: Sequence[dict[str, Any]],
    *,
    candidates: list[RemoteTrack] | None = None,
) -> None:
    """Read active owners, ratings and the current ISRC in bulk for the requested IDs."""
    if not rows:
        return
    ids = {row["canonical_id"] for row in rows}
    recording_codes = defaultdict(set)
    artwork = defaultdict(set)
    albums = defaultdict(set)
    recordings = defaultdict(list)
    bindings = defaultdict(list)
    evidence = {cid: {"identities": [], "ratings": set(), "isrc": None} for cid in ids}
    for result in conn.execute(
        """
        -- Probe both owner indexes directly. A LEFT JOIN to the union view
        -- materializes the entire library at every individual lookup checkpoint.
        SELECT t.canonical_id, t.isrc, t.source_type, m.provider, m.catalog_id, m.raw_json,
               0 AS is_alias,
               CASE WHEN json_valid(m.raw_json) THEN json_extract(m.raw_json,'$.isrc') END
                   AS recording_isrc,
               CASE WHEN json_valid(m.raw_json) THEN json_extract(m.raw_json,'$.artwork_url') END
                   AS artwork_url,
               CASE WHEN json_valid(m.raw_json) THEN json_extract(m.raw_json,'$.album') END AS album
        FROM json_each(:ids) ids CROSS JOIN tracks t ON t.canonical_id = ids.value
        LEFT JOIN track_provider_map m ON m.canonical_id = t.canonical_id AND m.status = 'active'
        UNION ALL
        SELECT t.canonical_id, t.isrc, t.source_type, a.provider, a.catalog_id, a.raw_json, 1,
               CASE WHEN json_valid(a.raw_json) THEN json_extract(a.raw_json,'$.isrc') END,
               CASE WHEN json_valid(a.raw_json) THEN json_extract(a.raw_json,'$.artwork_url') END,
               NULL
        FROM json_each(:ids) ids CROSS JOIN tracks t ON t.canonical_id = ids.value
        CROSS JOIN track_provider_aliases a ON a.canonical_id = t.canonical_id
        """,
        {"ids": json.dumps(list(ids))},
    ):
        item = evidence[result["canonical_id"]]
        item["isrc"] = normalize_isrc(result["isrc"])
        item["source_type"] = result["source_type"] or "catalog"
        if isinstance(album := result["album"], str) and album.strip():
            albums[result["canonical_id"]].add(album)
        if url := sanitize_artwork_url(result["artwork_url"]):
            artwork[result["canonical_id"]].add(url)
        if code := normalize_isrc(result["recording_isrc"]):
            recording_codes[result["canonical_id"]].add(code)
        if result["catalog_id"]:
            item["identities"].append((result["provider"], result["catalog_id"]))
        payload = _stored_metadata(result["raw_json"])
        if result["catalog_id"]:
            bindings[result["canonical_id"]].append(
                dict(
                    payload, provider=result["provider"], catalog_id=result["catalog_id"],
                    _alias=bool(result["is_alias"]),
                )
            )
        item["ratings"].add(_rating_kind_from_payload(payload))
        if payload:
            recordings[result["canonical_id"]].append(stored_recording(payload))
    # Sibling identities constrain exclusions only. They must never supply this
    # release's ISRC, ratings, provider coverage or review source.
    siblings = defaultdict(list)
    for cid, provider, catalog in sibling_identities(conn, ids):
        siblings[cid].append((provider, catalog))
    if candidates is None:
        exclusions = load_exclusions(conn)
    else:
        # At checkpoint, probe the indexed pairs under BEGIN IMMEDIATE. An owner
        # or a keep-separate decision may have changed during the provider read.
        pairs = {
            canonical_pair(provider, catalog_id, candidate.provider, candidate.catalog_id)
            for cid, item in evidence.items()
            for provider, catalog_id in item["identities"] + siblings[cid]
            for candidate in candidates
        }
        exclusions = set()
        if pairs:
            exclusions = {
                ((item[0], item[1]), (item[2], item[3]))
                for item in conn.execute(
                    """SELECT e.provider_a, e.catalog_id_a, e.provider_b, e.catalog_id_b
                       FROM json_each(?) p CROSS JOIN manual_exclusions e
                       WHERE e.provider_a = json_extract(p.value, '$[0][0]')
                         AND e.catalog_id_a = json_extract(p.value, '$[0][1]')
                         AND e.provider_b = json_extract(p.value, '$[1][0]')
                         AND e.catalog_id_b = json_extract(p.value, '$[1][1]')""",
                    (json.dumps(list(pairs)),),
                )
            }
    context = load_cached_tracklist_context(
        conn, [*(t for group in bindings.values() for t in group), *(candidates or ())]
        if candidates is not None else None,
    )
    for row in rows:
        row["_tracklists"] = context
        row["_bindings"] = bindings[row["canonical_id"]]
        item = evidence[row["canonical_id"]]
        row["isrc"] = item["isrc"]
        row["identities"] = item["identities"]
        row["exclusions"] = exclusions
        row["_sibling_identities"] = siblings[row["canonical_id"]]
        row["source_type"] = item.get("source_type")
        row["_active_recordings"] = recordings[row["canonical_id"]]
        row["_active_albums"] = sorted(albums[row["canonical_id"]])
        row["_active_artwork"] = sorted(artwork[row["canonical_id"]])
        row["_active_rating"] = _combined_rating(item["ratings"])
        row["_active_isrcs"] = sorted(recording_codes[row["canonical_id"]])


async def _run_catalog_providers[T](
    db: Database,
    work: dict[str, list[dict[str, Any]]],
    run: Callable[[str, list[dict[str, Any]]], Awaitable[T]],
) -> list[T]:
    """Overlap independent providers. A shared recording needs the earlier provider's evidence."""
    jobs: dict[str, asyncio.Task[T]] = {}
    pending: dict[str, set[str]] = {}

    async def resolve(provider: str, rows: list[dict[str, Any]], dependencies: list[str]) -> T:
        if dependencies:
            # Only the outer gather owns cancellation. A dependent task must
            # not interrupt a provider a second time while it drains a worker.
            for name in dependencies:
                await asyncio.shield(jobs[name])
            changed = {
                row["canonical_id"]
                for name in dependencies
                for row in work[name]
                if row.get("_bound")
            }
            if changed:
                with db.connect() as conn:
                    _refresh_evidence(conn, [r for r in rows if r["canonical_id"] in changed])
        return await run(provider, rows)

    for provider, rows in work.items():
        ids = {row["canonical_id"] for row in rows}
        dependencies = [name for name, earlier in pending.items() if not ids.isdisjoint(earlier)]
        jobs[provider] = asyncio.create_task(resolve(provider, rows, dependencies))
        pending[provider] = ids
    try:
        return await asyncio.gather(*jobs.values())
    except BaseException:
        for job in jobs.values():
            if not job.cancelling():
                job.cancel()
        await asyncio.gather(*jobs.values(), return_exceptions=True)
        raise


def _can_refresh_spotify(stored: dict[str, Any]) -> bool:
    return all(
        isinstance(stored.get(key), str) and bool(stored.get(key))
        for key in ("client_id", "client_secret", "refresh_token")
    )


type AlbumObserver = Callable[[RemoteTrack, list[RemoteTrack] | None], bool | None]


@dataclass
class CatalogQueries:
    provider: str
    store: SecretsStore
    expected: str | None
    headers: dict[str, str] = field(repr=False)
    delay_seconds: float
    db: Database | None = None
    client: Any = None
    storefront: str = "us"
    # True only when storefront came from a verified account.
    # The "us" search fallback does not set this.
    storefront_proven: bool = False
    search_cache: dict[str, list[RemoteTrack]] = field(default_factory=dict)
    isrc_cache: dict[str, list[RemoteTrack]] = field(default_factory=dict)
    last_request: float | None = None
    rate_limit_hits: int = 0
    max_delay_seconds: float = _MAX_ADAPTIVE_DELAY
    request_budget: int | None = None
    requests_made: int = 0
    quota_budget: int | None = None
    estimated_quota_units: int = 0
    usage: dict[str, OperationUsage] = field(default_factory=dict)
    stop_on_limit_or_auth: bool = False
    album_cache: dict[str, list[RemoteTrack]] = field(default_factory=dict)
    # A cache can veto a previously rejected anchor or page. Passive observers return None.
    spotify_album_observer: AlbumObserver | None = None
    # Optional discovery opts in. Essential live verification uses the same HTTP client.
    spotify_budget_job: str | None = None
    spotify_budget_db: Database | None = None

    @classmethod
    async def open(
        cls,
        provider: str,
        clients: AsyncExitStack,
        db: Database,
        store: SecretsStore,
        delay_seconds: float,
        *,
        request_budget: int | None = None,
        quota_budget: int | None = None,
        usage: dict[str, OperationUsage] | None = None,
    ) -> "CatalogQueries":
        if request_budget is not None and request_budget < 0:
            raise ValueError("request_budget must be non-negative.")
        if quota_budget is not None and quota_budget < 0:
            raise ValueError("quota_budget must be non-negative.")
        if provider != "spotify":
            raise ConnectorNotIncluded()
        stored = store.read(provider) or {}
        expected = generation_of(stored)
        if _can_refresh_spotify(stored):
            try:
                token = await spotify_auth.ensure_access_token(store, db)
            except SpotifyAuthRateLimited as exc:
                if usage is not None:
                    usage.setdefault("authentication", OperationUsage()).holds += 1
                limited = rate_limited(exc.retry_after)
                limited.request_generation = expected
                raise limited from exc
            except SpotifyAuthExpired as exc:
                raise ProviderAuthExpired(generation=expected) from exc
            except SpotifyAuthError as exc:
                raise ProviderRequestError("Spotify read-only lookup failed.") from exc
        else:
            token = stored.get("access_token")
        if not isinstance(token, str) or not token:
            raise ProviderAuthExpired(generation=expected)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        effective_delay = delay_seconds
        if delay_seconds > 0:
            baseline = _PROVIDER_BASE_DELAY.get(provider, delay_seconds)
            effective_delay = max(delay_seconds, baseline)
        query = cls(
            provider,
            store,
            expected,
            headers,
            effective_delay,
            db=db,
            max_delay_seconds=max(_MAX_ADAPTIVE_DELAY, effective_delay),
            request_budget=request_budget,
            quota_budget=quota_budget,
            usage=usage if usage is not None else {},
        )
        query.client = await clients.enter_async_context(spotify_auth.client_factory())
        return query

    def guard(self) -> None:
        _ensure_generation(self.store, self.provider, self.expected)

    async def pace(self) -> None:
        if self.last_request is not None:
            delay = self.last_request + self.delay_seconds - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        self.guard()
        self.last_request = time.monotonic()

    def note_rate_limit(self, retry_after: float) -> None:
        """Count a polite 429 and widen the gap before the next catalog request."""
        self.rate_limit_hits += 1
        if self.delay_seconds > 0:
            self.delay_seconds = min(
                max(self.delay_seconds * 2.0, 0.5),
                max(self.max_delay_seconds, self.delay_seconds),
            )

    @property
    def quota_remaining(self) -> int | None:
        budget = self.quota_budget
        if budget is None and self.provider == "spotify":
            budget = self.request_budget
        return None if budget is None else budget - self.estimated_quota_units

    async def _before_request(self, operation: OperationUsage, units: int, *, retry: bool) -> None:
        """Run for each attempt, including retries inside get_response."""
        if self.request_budget is not None and self.requests_made >= self.request_budget:
            raise BudgetExhausted(
                f"{self.provider}: catalog request budget of {self.request_budget} reached."
            )
        if self.quota_remaining is not None and self.quota_remaining < units:
            raise BudgetExhausted(f"{self.provider}: estimated catalog quota budget reached.")
        await self.pace()
        if self.provider == "spotify" and self.spotify_budget_job is not None:
            db = self.spotify_budget_db or self.db
            if db is None or not spotify_budget.charge(db, self.spotify_budget_job, units):
                raise BudgetExhausted("spotify: shared catalog budget exhausted or paused.")
        self.requests_made += 1
        self.estimated_quota_units += units
        operation.requests += 1
        operation.estimated_quota_units += units
        operation.retries += int(retry)

    async def get(self, url: str) -> dict[str, Any]:
        target = httpx.URL(url)
        units = 1
        if self.provider == "spotify" and target.path == "/v1/tracks":
            name = "verification"
            units = len(target.params.get("ids", "").split(","))
        elif target.path.endswith("/tracks"):
            name = "album"
        elif target.params.get("q", "").startswith("isrc:"):
            name = "isrc"
        elif "ids" in target.params:
            name = "hydrate"
        else:
            name = "search"
        operation = self.usage.setdefault(name, OperationUsage())
        attempted = False

        async def before() -> None:
            nonlocal attempted
            await self._before_request(operation, units, retry=attempted)
            attempted = True

        try:
            return await self._get(url, before)
        except ProviderRequestError as exc:
            if exc.status == 429:
                operation.holds += 1
                exc.request_generation = self.expected
            raise

    async def _get(self, url: str, before: Callable[[], Awaitable[None]]) -> dict[str, Any]:
        if self.provider != "spotify":
            raise ConnectorNotIncluded()
        host = SPOTIFY_HOST

        async def request():
            return await get_response(
                TrackedClient(self.client, self.store)
                if self.provider == "spotify"
                else self.client,
                url,
                headers=self.headers,
                host=host,
                before_request=before,
                max_wait_budget=_CATALOG_RETRY_WAIT_BUDGET,
                on_rate_limit=self.note_rate_limit,
                retry_rate_limits=not self.stop_on_limit_or_auth,
            )

        response = await request()
        if (
            response.status_code == 401
            and not self.stop_on_limit_or_auth
            and self.provider == "spotify"
            and self.db is not None
            and _can_refresh_spotify(self.store.read("spotify") or {})
        ):
            self.guard()
            try:
                token = await refresh_after_401(self.store, self.db, self.expected)
                self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
                response = await request()
                self.guard()
                return raise_for_status(response)
            except ProviderAuthExpired:
                raise
            except BudgetExhausted as exc:
                # A read-only lookup stays resumable. A routine cannot authorize
                # a write until a replay has actually succeeded.
                exc.unverified_auth = True
                raise
            except ProviderRequestError as exc:
                raise ProviderAuthExpired.after_401(self.expected, exc) from exc
        if response.status_code in (401, 403):
            raise ProviderAuthExpired(generation=self.expected, status=response.status_code)
        self.guard()
        return raise_for_status(response)

    async def search(self, term: str) -> list[RemoteTrack]:
        key = normalize_text(term)
        if key not in self.search_cache:
            if self.provider != "spotify":
                raise ConnectorNotIncluded()
            self.search_cache[key] = await self.spotify_search(term, 5)
        return self.search_cache[key]

    async def spotify_search(self, term: str, limit: int) -> list[RemoteTrack]:
        query = urlencode({"type": "track", "q": term, "limit": limit})
        return _spotify_tracks(await self.get(f"{SPOTIFY_ORIGIN}/v1/search?{query}"))

    async def spotify_album_tracks(
        self, album_id: str, album_name: str, artwork_url: str | None
    ) -> list[RemoteTrack]:
        """Cache only complete track lists. Even one omitted item can hide a duplicate."""
        if self.provider != "spotify":
            raise ProviderRequestError("Album track batching is only available for Spotify.")
        if album_id in self.album_cache:
            return self.album_cache[album_id]
        tracks: list[RemoteTrack] = []
        path = f"/v1/albums/{quote(album_id, safe='')}/tracks"
        url = f"{SPOTIFY_ORIGIN}{path}?limit={_ALBUM_PAGE_SIZE}"
        total = None
        seen = set()
        for _page in range(_ALBUM_TRACK_PAGES):
            body = await self.get(url)
            items = body.get("items")
            offset = body.get("offset", len(tracks))
            page_total = body.get("total")
            if (
                not isinstance(items, list)
                or not items
                or len(items) > _ALBUM_PAGE_SIZE
                or type(offset) is not int
                or offset != len(tracks)
                or type(page_total) is not int
                or page_total < offset + len(items)
                or (total is not None and page_total != total)
                or "next" not in body
            ):
                raise ProviderRequestError("Spotify returned an invalid album tracks response.")
            total = page_total
            for item in items:
                track = _spotify_album_track(item, album_id, album_name, artwork_url)
                if track is None or track.catalog_id in seen:
                    raise ProviderRequestError("Spotify returned an invalid album track.")
                seen.add(track.catalog_id)
                tracks.append(track)
            if body["next"] is None:
                if len(tracks) != total:
                    raise ProviderRequestError("Spotify returned an incomplete album.")
                self.album_cache[album_id] = tracks
                return tracks
            try:
                nxt = resolve_next(url, body["next"], SPOTIFY_HOST)
                target = httpx.URL(nxt) if nxt else None
            except httpx.InvalidURL as exc:
                raise UnsafeUrlError("Invalid Spotify album pagination URL.") from exc
            if (
                target is None
                or target.path != httpx.URL(url).path
                or target.params.get_list("offset") != [str(len(tracks))]
                or len(tracks) >= total
            ):
                raise ProviderRequestError("Spotify returned inconsistent album pagination.")
            url = nxt
        # Do not repeatedly read an album beyond the pagination cap.
        self.album_cache[album_id] = []
        return []

    async def ytm_search(self, term: str) -> list[RemoteTrack]:
        raise ConnectorNotIncluded()

    async def ytm_player(self, video_id: str) -> dict[str, Any]:
        raise ConnectorNotIncluded()

    async def fetch_isrcs(self, rows: Sequence[dict[str, Any]]) -> None:
        wanted = list(
            dict.fromkeys(
                row["isrc"] for row in rows if row["isrc"] and row["isrc"] not in self.isrc_cache
            )
        )
        if self.provider != "spotify":
            raise ConnectorNotIncluded()
        if not wanted:
            return
        tracks = await self.spotify_search(f"isrc:{wanted[0]}", 3)
        by_isrc: dict[str, list[RemoteTrack]] = {isrc: [] for isrc in wanted}
        for track in tracks:
            isrc = normalize_isrc(track.isrc)
            if isrc in by_isrc:
                by_isrc[isrc].append(track)
        self.isrc_cache.update(by_isrc)
        self.usage.setdefault("isrc", OperationUsage()).misses += sum(
            not hits for hits in by_isrc.values()
        )


def prune_apple_isrc_misses(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM apple_isrc_misses WHERE julianday(checked_at) < julianday('now', ?)",
        (f"-{_APPLE_ISRC_MISS_TTL_HOURS} hours",),
    )


@contextmanager
def _track_search(queries: CatalogQueries, rows: Sequence[dict[str, Any]]):
    """Count a cached answer or an attempted request, even if the response failed."""
    attempts = _catalog_attempts.get()
    if attempts is None:
        yield
        return
    before = queries.requests_made
    completed = False
    try:
        yield
        completed = True
    finally:
        # An exhausted budget can reject a request before it leaves the client.
        if completed or queries.requests_made > before:
            for row in rows:
                attempts.setdefault(row["canonical_id"], set()).add(queries.provider)


async def _resolve_apple_isrcs(
    queries: CatalogQueries,
    rows: list[dict[str, Any]],
    db: Database,
    progress: LookupProgress,
    run_id: str | None,
    progress_cb: ProgressCb,
    *,
    force_retry: bool = False,
) -> list[dict[str, Any]]:
    codes = {row["isrc"] for row in rows if row["isrc"]}
    if not codes:
        return rows
    ttl = f"-{_APPLE_ISRC_MISS_TTL_HOURS} hours"
    with db.connect() as conn:
        recent = {
            result[0]
            for result in conn.execute(
                """SELECT isrc FROM apple_isrc_misses
                   WHERE storefront = ? AND isrc IN (SELECT value FROM json_each(?))
                   AND julianday(checked_at) BETWEEN julianday('now', ?) AND julianday('now')
                """,
                (queries.storefront, json.dumps(list(codes)), ttl),
            )
        }
    if force_retry:
        recent.difference_update(row["isrc"] for row in rows if row.get("retry_unavailable"))
    checkpointed = set()
    pending = (row for row in rows if row["isrc"] and row["isrc"] not in recent)
    pruned = False
    for batch in batched(pending, _ISRC_CHUNK):
        await asyncio.sleep(0)
        requested = {row["isrc"] for row in batch} - queries.isrc_cache.keys()
        with _track_search(queries, batch):
            await queries.fetch_isrcs(batch)
        # Persist only a completed, empty provider result. A returned recording
        # filtered by one owner's exclusion can still match a different owner.
        misses = [code for code in requested if not queries.isrc_cache[code]]
        if misses:
            queries.guard()
            checked_at = utcnow()
            with db.transaction(immediate=True) as conn:
                if not pruned:
                    prune_apple_isrc_misses(conn)
                    pruned = True
                conn.executemany(
                    """INSERT INTO apple_isrc_misses(storefront, isrc, checked_at)
                       VALUES (?, ?, ?) ON CONFLICT(storefront, isrc)
                       DO UPDATE SET checked_at = excluded.checked_at""",
                    [(queries.storefront, code, checked_at) for code in misses],
                )
        for row in batch:
            hits = _filter_isrc(row, queries.isrc_cache[row["isrc"]])
            if hits:
                _checkpoint(db, queries, row, hits, "isrc", progress, run_id)
                checkpointed.add(row["canonical_id"])
        await report(progress_cb, "catalog", f"apple {progress.counts()['done']}/{progress.total}")
    return [row for row in rows if row["canonical_id"] not in checkpointed]


def _album_key(row: dict[str, Any]) -> tuple[str, str]:
    """Only probe a Spotify release shared by the same credited artist."""
    return normalize_text(row.get("artist")), normalize_text(row.get("album"))


def _merge_ytm_results(found: dict[str, RemoteTrack], page: list[RemoteTrack]) -> None:
    """Keep the first observation, flagging inconsistent editions across search pages."""
    for track in page:
        first = found.setdefault(track.catalog_id, track)
        if first.explicit is not track.explicit:
            # Search results can be cached and reused by a different recording.
            found[track.catalog_id] = first.model_copy(
                update={"raw_metadata": {**first.raw_metadata, "rating_conflict": True}}
            )


async def _expand_ytm_search(
    queries: CatalogQueries,
    row: dict[str, Any],
    terms: list[str],
    found: dict[str, RemoteTrack],
) -> None:
    """Try one more song search when the requested edition is absent."""
    rating = _source_rating(None, row)
    term = ytm_expanded_term(
        terms[0],
        row["artist"],
        row["title"],
        row["album"],
        # Avoid doubling the cost of every empty, unrated solo search.
        allow_album_only=bool(found) or rating in {"clean", "explicit", "unmarked"},
    )
    if not term or normalize_text(term) in {normalize_text(t) for t in terms}:
        return
    # A page of wrong versions can itself classify as multiple_candidates.
    # Conversely, keep genuine ties for review without searching for a winner.
    # YTM reports non-explicit songs as False, including clean edits.
    for track in found.values():
        if _candidate_blocked(row, track) or _catalog_relation(row, track) != "match":
            continue
        if rating in {"unknown", "conflict"} or track.explicit is (rating == "explicit"):
            return
    before = queries.requests_made
    try:
        extra = await queries.search(term)
    except BudgetExhausted:
        if queries.requests_made != before:
            raise  # An interrupted 429 retry must leave the row open.
        # This enrichment is optional. Checkpoint the completed base search
        # even on a one-request cycle, or the same row could consume every cycle.
        return
    _merge_ytm_results(found, extra)


async def _resolve_rows(
    queries: CatalogQueries,
    rows: list[dict[str, Any]],
    db: Database,
    progress: LookupProgress,
    run_id: str | None,
    progress_cb: ProgressCb,
) -> None:
    album_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if queries.provider == "spotify":
        for row in rows:
            album_key = _album_key(row)
            if all(album_key):
                album_groups.setdefault(album_key, []).append(row)
    completed: set[str] = set()
    expanded: set[tuple[str, str, str]] = set()
    for row in rows:
        await asyncio.sleep(0)  # Cached lookups also yield to cancellation and status polling.
        if row["canonical_id"] in completed:
            await report(
                progress_cb,
                "catalog",
                f"{queries.provider} {progress.counts()['done']}/{progress.total}",
            )
            continue
        hits: list[RemoteTrack] = []
        if queries.provider == "spotify" and row["isrc"]:
            with _track_search(queries, [row]):
                await queries.fetch_isrcs([row])
            hits = _filter_isrc(row, queries.isrc_cache.get(row["isrc"], []))
        if hits:
            found_list = hits
            tier = "isrc"
        else:
            found: dict[str, RemoteTrack] = {}
            terms = catalog_search_terms(row["artist"], row["title"])
            for index, term in enumerate(terms):
                with _track_search(queries, [row]):
                    page = await queries.search(term)
                if queries.provider == "ytm":
                    _merge_ytm_results(found, page)
                else:
                    found.update((track.catalog_id, track) for track in page)
                if (
                    index == 0
                    and len(terms) > 1
                    and not _needs_alternate(row, list(found.values()))
                ):
                    break
            if queries.provider == "ytm" and terms:
                await _expand_ytm_search(queries, row, terms, found)
            found_list = list(found.values())
            tier = "strict_meta"
        chosen = _checkpoint(db, queries, row, found_list, tier, progress, run_id)
        completed.add(row["canonical_id"])
        if queries.provider == "spotify" and chosen is not None:
            observer = queries.spotify_album_observer
            if observer is not None and observer(chosen, None) is False:
                chosen = None
            await _bind_spotify_album_siblings(
                queries,
                db,
                row,
                chosen,
                album_groups,
                completed,
                expanded,
                progress,
                run_id,
                tier,
            )
        await report(
            progress_cb,
            "catalog",
            f"{queries.provider} {progress.counts()['done']}/{progress.total}",
        )


async def _bind_spotify_album_siblings(
    queries: CatalogQueries,
    db: Database,
    row: dict[str, Any],
    chosen: RemoteTrack | None,
    album_groups: dict[tuple[str, str], list[dict[str, Any]]],
    completed: set[str],
    expanded: set[tuple[str, str, str]],
    progress: LookupProgress,
    run_id: str | None,
    anchor_tier: str,
) -> None:
    """Bind strict album siblings from one album-tracks page, never from a weak hit."""
    if chosen is None:
        return
    raw = chosen.raw_metadata if isinstance(chosen.raw_metadata, dict) else {}
    album_id = raw.get("album_id")
    total = raw.get("total_tracks")
    if (
        not _text(album_id)
        or not chosen.album
        or _text(raw.get("album_type")).casefold() == "compilation"
        or (
            total is not None
            and (type(total) is not int or not 2 <= total <= _ALBUM_TRACK_PAGES * _ALBUM_PAGE_SIZE)
        )
    ):
        return
    album_key = _album_key(row)
    release = normalize_album(chosen.album)
    if not all(album_key) or not release:
        return
    expand_key = (*album_key, album_id)
    if expand_key in expanded:
        return
    # Apply all guards that don't require individual candidates before spending a GET.
    siblings = [
        sibling
        for sibling in album_groups.get(album_key, [])
        if sibling["canonical_id"] not in completed
        and _known_duration_ms(sibling.get("duration_ms")) is not None
        and normalize_text(sibling.get("title"))
        and normalize_album(sibling.get("album")) == release
        and editions_compatible(chosen.album, sibling.get("album") or "")
        and _isrc_sibling_album_ok(sibling, chosen, anchor_tier)
    ]
    if not siblings:
        return
    expanded.add(expand_key)
    try:
        album_tracks = await queries.spotify_album_tracks(
            album_id, chosen.album, chosen.artwork_url
        )
    except UnsafeUrlError:
        return
    except ProviderRequestError as exc:
        if exc.status == 429 or exc.auth:
            raise
        return
    if not album_tracks:
        return
    # The runner can also supply a previously saved page through album_cache.
    catalog_ids = {track.catalog_id for track in album_tracks}
    if (
        chosen.catalog_id not in catalog_ids
        or len(catalog_ids) != len(album_tracks)
        or len(album_tracks) > _ALBUM_TRACK_PAGES * _ALBUM_PAGE_SIZE
        or (total is not None and len(album_tracks) != total)
        or any(
            track.provider != "spotify"
            or track.raw_metadata.get("album_id") != album_id
            or _text(track.raw_metadata.get("album_type")).casefold() == "compilation"
            or normalize_album(track.album) != release
            or not editions_compatible(track.album, chosen.album)
            or (
                track.album != chosen.album and not _album_versions_match(track.album, chosen.album)
            )
            or not track.catalog_id.strip()
            or not track.artist.strip()
            or not track.title.strip()
            or _known_duration_ms(track.duration_ms) is None
            or track.explicit is None
            for track in album_tracks
        )
    ):
        queries.album_cache.pop(album_id, None)
        return
    observer = queries.spotify_album_observer
    if observer is not None and observer(chosen, album_tracks) is False:
        return
    eligible: list[tuple[dict[str, Any], RemoteTrack]] = []
    for sibling in siblings:
        decision, sibling_chosen, _, _ = _catalog_decision(sibling, album_tracks, "strict_meta")
        # Review and unavailable stay unresolved so the per-track search can run.
        if decision != "active" or sibling_chosen is None:
            continue
        if not _is_explicit_compatible(_source_rating(db, sibling), sibling_chosen):
            continue
        if not _isrc_album_duration_ok(sibling, sibling_chosen):
            continue
        eligible.append((sibling, sibling_chosen))
    claims: dict[str, int] = {}
    for _sibling, sibling_chosen in eligible:
        claims[sibling_chosen.catalog_id] = claims.get(sibling_chosen.catalog_id, 0) + 1
    for sibling, sibling_chosen in eligible:
        # Two siblings claiming one Spotify id must both take the per-track path.
        if claims[sibling_chosen.catalog_id] > 1:
            continue
        if _spotify_catalog_actively_owned(
            db, sibling_chosen.catalog_id, str(sibling["canonical_id"])
        ):
            continue
        active = _checkpoint(
            db,
            queries,
            sibling,
            album_tracks,
            "strict_meta",
            progress,
            run_id,
            operation="album",
            expected_catalog_id=sibling_chosen.catalog_id,
        )
        if active or sibling.get("_occupied"):
            completed.add(sibling["canonical_id"])


def _row_has_isrc(row: dict[str, Any]) -> bool:
    isrc = row.get("isrc")
    return isinstance(isrc, str) and bool(isrc.strip())


def _album_versions_match(left: str | None, right: str | None) -> bool:
    """Edition tags and residual album text must agree before an ISRC sibling binds."""
    return extract_version_tags(left, left) == extract_version_tags(right or "", right or "")


def editions_compatible(spotify_album: str, canonical_album: str) -> bool:
    """Edition tags must agree. Punctuation and case still count as the same release."""
    # Tag extraction collapses year-specific remasters into the same tag.
    years = r"(?<!\d)(?:19|20)\d{2}(?!\d)"
    if re.findall(years, spotify_album or "") != re.findall(years, canonical_album or ""):
        return False
    left_base, left_tags = extract_version_tags(spotify_album, spotify_album)
    right_base, right_tags = extract_version_tags(canonical_album, canonical_album)
    return left_tags == right_tags and normalize_text(left_base) == normalize_text(right_base)


def _known_duration_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _isrc_sibling_album_ok(sibling: dict[str, Any], chosen: RemoteTrack, anchor_tier: str) -> bool:
    """ISRC siblings reuse the album page only for an exact ISRC-verified release."""
    if not _row_has_isrc(sibling):
        return True
    if anchor_tier != "isrc":
        return False
    sibling_album = sibling.get("album") if isinstance(sibling.get("album"), str) else ""
    return _album_versions_match(chosen.album, sibling_album)


def _isrc_album_duration_ok(sibling: dict[str, Any], candidate: RemoteTrack) -> bool:
    """Unknown duration falls back to a per-track ISRC search instead of guessing."""
    if not _row_has_isrc(sibling):
        return True
    sibling_dur = _known_duration_ms(sibling.get("duration_ms"))
    cand_dur = _known_duration_ms(candidate.duration_ms)
    if sibling_dur is None or cand_dur is None:
        return False
    return abs(sibling_dur - cand_dur) <= _ISRC_ALBUM_DURATION_MS


def _spotify_catalog_actively_owned(db: Database, catalog_id: str, canonical_id: str) -> bool:
    with db.connect() as conn:
        owner = conn.execute(
            """
            SELECT 1 FROM track_provider_bindings
            WHERE provider = 'spotify' AND catalog_id = ?
                AND canonical_id != ?
            """,
            (catalog_id, canonical_id),
        ).fetchone()
    return owner is not None


def _rating_kind(explicit: Any, rating: Any) -> str:
    """Classify a recording as explicit, clean, unmarked, or unknown."""
    if isinstance(rating, str):
        lowered = rating.strip().lower()
        if lowered == "explicit":
            return "explicit"
        if lowered in {"clean", "cleaned"}:
            return "clean"
    if explicit is True:
        return "explicit"
    if explicit is False:
        return "unmarked"
    return "unknown"


def _rating_kind_from_payload(payload: dict[str, Any]) -> str:
    rating = payload.get("content_rating")
    if not isinstance(rating, str):
        raw_rating = payload.get("contentRating")
        rating = raw_rating if isinstance(raw_rating, str) else None
    explicit = payload.get("explicit") if isinstance(payload.get("explicit"), bool) else None
    kind = _rating_kind(explicit, rating)
    if kind != "unknown":
        return kind
    attributes = payload.get("attributes")
    if not isinstance(attributes, dict):
        return "unknown"
    attr_rating = attributes.get("contentRating")
    attr_explicit = (
        attributes.get("explicit") if isinstance(attributes.get("explicit"), bool) else None
    )
    return _rating_kind(attr_explicit, attr_rating if isinstance(attr_rating, str) else None)


def _stored_metadata(raw: Any) -> dict:
    try:
        payload = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _stored_rating(raw: Any) -> str:
    return _rating_kind_from_payload(_stored_metadata(raw))


def _combined_rating(kinds: set[str]) -> str:
    if "conflict" in kinds or ("explicit" in kinds and {"clean", "unmarked"} & kinds):
        return "conflict"
    for kind in ("clean", "explicit", "unmarked"):
        if kind in kinds:
            return kind
    return "unknown"


def _source_rating(db: Database | None, row: dict[str, Any]) -> str:
    """Combine supplied recording evidence with active mappings, ignoring tentative IDs."""
    kinds = {_rating_kind_from_payload(row)}
    if "_active_rating" in row:
        kinds.add(row["_active_rating"])
    elif db is not None and row.get("canonical_id"):
        with db.connect() as conn:
            kinds.update(
                _stored_rating(item["raw_json"])
                for item in conn.execute(
                    """SELECT raw_json FROM track_provider_bindings
                       WHERE canonical_id = ? AND status = 'active'""",
                    (row["canonical_id"],),
                )
            )
    return _combined_rating(kinds)


def _recording_conflict(
    row: dict[str, Any], candidate: RemoteTrack, *, same_isrc: bool = False
) -> str | None:
    codes = {
        code
        for value in (*row.get("_active_isrcs", ()), row.get("isrc"), candidate.isrc)
        if (code := normalize_isrc(value))
    }
    if len(codes) > 1:
        return "recording"
    rating = _source_rating(None, row)
    if rating == "conflict":
        return "explicitness"
    provider, catalog_id = next(iter(row.get("identities") or []), ("", ""))
    source = RemoteTrack(
        provider=row.get("provider") or provider,
        catalog_id=row.get("catalog_id") or catalog_id,
        artist=row.get("artist") or "",
        title=row.get("title") or "",
        album=row.get("album") or "",
        duration_ms=_known_duration_ms(row.get("duration_ms")),
        isrc=row.get("isrc"),
        explicit=None if rating == "unknown" else rating == "explicit",
        content_rating=rating if rating in {"clean", "explicit"} else None,
    )
    if recording_conflict(source, candidate) == "explicitness":
        return "explicitness"
    verdict = _tracklist(row, candidate)
    if verdict == "different":
        return "album"
    if verdict == "same":
        if not _compatible(row, candidate):
            return "recording"
        if _cover(row, candidate) == "same":
            return None
    conflict = recording_conflict(source, candidate, same_isrc=same_isrc)
    if (not conflict and same_isrc and distinct_albums(source.album, candidate.album)
            and not _cover_release(row, candidate)):
        return "album"
    return conflict


def _is_explicit_compatible(source: str, candidate: RemoteTrack) -> bool:
    """Reject clean/explicit disagreements. Unknown markings do not invent a match."""
    if source == "conflict":
        return False
    candidate_kind = _rating_kind(candidate.explicit, candidate.content_rating)
    if source == "unknown":
        return True
    if source == "unmarked" and candidate_kind in {"unknown", "unmarked", "clean"}:
        return True
    if source == "explicit":
        return candidate_kind == "explicit"
    if source == "clean":
        return candidate_kind == "clean"
    return False


@dataclass
class _ItunesClock:
    delay: float
    last_request: float | None = None

    async def wait(self) -> None:
        if self.last_request is not None and self.delay > 0:
            remain = self.last_request + self.delay - time.monotonic()
            if remain > 0:
                await asyncio.sleep(remain)
        self.last_request = time.monotonic()


def _itunes_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30.0, trust_env=False, follow_redirects=False)


def _checkpoint(
    db: Database,
    queries: CatalogQueries,
    row: dict[str, Any],
    found: list[RemoteTrack],
    tier: str,
    progress: LookupProgress,
    run_id: str | None,
    *,
    operation: str | None = None,
    expected_catalog_id: str | None = None,
) -> RemoteTrack | None:
    """Return only the active recording successfully committed by this lookup."""
    queries.guard()
    active = None
    provider = queries.provider
    usage = progress.operation(provider, operation or ("isrc" if tier == "isrc" else "search"))
    with db.transaction(immediate=True) as conn:
        if not _lookup_slot_free(conn, row["canonical_id"], provider) or _covered_slots(
            conn, (provider, row["canonical_id"])
        ):
            # A manual review can win the slot while the catalog request is in flight.
            row["_occupied"] = True
            progress.total -= 1
            usage.skipped += 1
            progress.persist(conn, run_id)
            return None
        pending = row
        row = dict(pending)
        # A correction during the request must still make a miss eligible.
        # Classify with up-to-date evidence, but remember what we searched.
        if "_bindings" in pending:
            row["_searched_evidence"] = _lookup_evidence(pending)
        _refresh_evidence(conn, [row], candidates=found)
        # The display recording may also have changed during the search.
        current = conn.execute(
            """SELECT display_artist AS artist, display_title AS title,
                      display_album AS album, duration_ms, artwork_url
               FROM tracks WHERE canonical_id=?""",
            (row["canonical_id"],),
        ).fetchone()
        row.update(current)
        row["_covers"] = load_cached_fingerprints(
            conn, [*_source_artwork(row), *(track.artwork_url for track in found)]
        )
        if tier == "isrc":
            found = _filter_isrc(row, found)
            if not found:
                # The ID or an exclusion changed in flight. No fallback search
                # has completed, so leave this slot open for another attempt.
                progress.blocked += 1
                usage.skipped += 1
                progress.persist(conn, run_id)
                return None
        if operation == "album":
            _, chosen, candidates, reason = _classify(row, found, require_rating_match=True)
            if not chosen or chosen.catalog_id != expected_catalog_id:
                # Duration and competing claims were checked only for this sibling.
                return None
        else:
            _, chosen, candidates, reason = _catalog_decision(row, found, tier)
        if chosen and _write_map_conn(
            conn, row, provider, chosen, tier, "active", chosen.catalog_id
        ):
            progress.resolved += 1
            usage.resolved += 1
            active = chosen
        elif operation == "album":
            # A newly claimed ID must still allow ordinary per-track search.
            return None
        elif (queued := _save_review_conn(
            conn, row, provider, [chosen] if chosen else candidates, reason or "multiple_candidates"
        )):
            progress.reviewed += 1
            usage.reviewed += 1
        elif queued is None:
            progress.total -= 1
            usage.skipped += 1
        else:
            progress.unavailable += 1
            usage.unavailable += 1
        progress.persist(conn, run_id)
    if active is not None:
        # Only successful commits can add evidence for subsequent providers.
        pending["_bound"] = True
    return active


def _catalog_relation(row: dict[str, Any], candidate: RemoteTrack) -> str:
    if (_tracklist(row, candidate) == "same" and _cover(row, candidate) == "same"
            and _compatible(row, candidate)):
        return "match"
    source_providers = {p for p, _ in row.get("identities", [])}
    relation = metadata_relation(
        artist=row["artist"],
        title=row["title"],
        album=row["album"],
        duration_ms=row["duration_ms"] if isinstance(row["duration_ms"], int) else None,
        provider="ytm" if source_providers == {"ytm"} else "",
        other_provider=candidate.provider,
        other_artist=candidate.artist,
        other_title=candidate.title,
        other_album=candidate.album,
        other_duration_ms=candidate.duration_ms,
    )
    if relation in {"album", "repackage"} and _cover_release(row, candidate):
        return "match"
    # A truncated search page cannot establish uniqueness for a cross-release join.
    return "album" if relation == "repackage" else relation


def _isrc_single_sane(row: dict[str, Any], candidate: RemoteTrack) -> bool:
    """Use the same collision checks as audit, adoption and live indexing."""
    return _recording_conflict(row, candidate, same_isrc=True) is None


type CatalogDecision = tuple[str, RemoteTrack | None, list[RemoteTrack], str | None]


def _source_artwork(row: dict[str, Any]) -> list[str | None]:
    return [row.get("artwork_url"), *row.get("_active_artwork", [])]


def _cover(row: dict[str, Any], candidate: RemoteTrack) -> Verdict:
    return compare_artwork_urls(
        _source_artwork(row), [candidate.artwork_url], row.get("_covers", {})
    )[0]


def _tracklist(row, candidate):
    sources = row.get("_bindings") or [
        dict(row, provider=p, catalog_id=i) for p, i in row.get("identities", ())
    ]
    return compare_binding_tracklists(
        [row, *sources], [candidate], row.get("_tracklists") or TracklistContext()
    ).verdict


def _compatible(row, candidate):
    return compatible_tracks(
        [row, *row.get("_active_recordings", ())], [candidate], *row.get("_active_isrcs", ())
    )


def _uncertain_tie(row, tracks):
    if len(tracks) < 2:
        return False
    verdicts = [_tracklist(row, t) for t in tracks]
    if "same" not in verdicts:
        return False
    return blocked_tracklist_tie(
        verdicts,
        [_cover(row, t) for t in tracks],
        [row, *row.get("_active_recordings", ())],
        tracks,
        *row.get("_active_isrcs", ()),
    )


def _cover_release(row: dict[str, Any], candidate: RemoteTrack) -> bool:
    code = normalize_isrc(row.get("isrc"))
    if (
        not code or code != normalize_isrc(candidate.isrc)
        or (row.get("source_type") or "catalog") != "catalog"
        or (row.get("raw_metadata") or {}).get("source_type") in {"upload", "local"}
        or (candidate.raw_metadata.get("source_type") or "catalog") != "catalog"
        or not normalize_album(candidate.album) or _cover(row, candidate) != "same"
    ):
        return False
    for active in row.get("_active_recordings", ()):
        if (
            (active.raw_metadata.get("source_type") or "catalog") != "catalog"
            or normalize_isrc(active.isrc) not in (None, code)
            or recording_conflict(active, candidate, same_isrc=True)
            or (active.album and not album_versions_compatible(active.album, candidate.album))
        ):
            return False
    albums = [a for a in (row.get("album"), *row.get("_active_albums", ())) if normalize_album(a)]
    return all(album_versions_compatible(a, candidate.album) for a in albums) and (
        any(not distinct_albums(a, candidate.album) for a in albums)
        or album_variant_compatible(row.get("album"), candidate.album)
    )


def _competing_ratings(tracks: list[RemoteTrack]) -> bool:
    ratings = {_rating_kind(t.explicit, t.content_rating) for t in tracks}
    return _combined_rating(ratings) == "conflict"


def _cover_choice(row: dict[str, Any], matches: list[RemoteTrack]) -> RemoteTrack | None:
    album = normalize_album(row.get("album"))
    if not album or any(normalize_album(track.album) != album for track in matches):
        return None
    return unique_cover_match(matches, [_cover(row, track) for track in matches])


def _multiple(row: dict[str, Any], tracks: list[RemoteTrack]) -> CatalogDecision:
    ranked = sorted(tracks, key=lambda track: (
        COVER_RANK[_tracklist(row, track)], COVER_RANK[_cover(row, track)]
    ))
    return "review", None, ranked, "multiple_candidates"


def _select_isrc(row: dict[str, Any], found: list[RemoteTrack]) -> RemoteTrack | None:
    """Select from non-excluded candidates already verified to share the source ISRC."""
    if not found:
        return None
    if len(found) == 1:
        return found[0] if _isrc_single_sane(row, found[0]) else None
    matches = [
        track
        for track in found
        if _catalog_relation(row, track) == "match" and _isrc_single_sane(row, track)
    ]
    if _uncertain_tie(row, found):
        return None
    if len(matches) == 1:
        return matches[0]
    # With no source rating, competing explicit and clean copies are not interchangeable.
    if _competing_ratings(matches):
        return None
    duration = row["duration_ms"]
    within_duration = duration is None or all(
        t.duration_ms is not None and abs(t.duration_ms - duration) <= 1000 for t in matches
    )
    if within_duration and (chosen := _cover_choice(row, matches)):
        return chosen
    if len(matches) != len(found):
        return None
    releases = {
        (normalize_text(t.artist), normalize_text(t.title), normalize_text(t.album)) for t in found
    }
    if len(releases) != 1:
        return None
    if duration is None:
        return min(found, key=lambda track: track.catalog_id)
    if any(t.duration_ms is None or abs(t.duration_ms - duration) > 1000 for t in found):
        return None
    return min(found, key=lambda t: (abs(t.duration_ms - duration), t.catalog_id))


def _catalog_decision(row: dict[str, Any], found: list[RemoteTrack], tier: str) -> CatalogDecision:
    if tier == "strict_meta":
        return _classify(row, found)
    if tier != "isrc":
        raise ValueError("Unknown catalog lookup tier")
    chosen = _select_isrc(row, found)
    if chosen:
        return "active", chosen, [], None
    if found:
        if len(found) > 1:
            return _multiple(row, found)
        reason = _recording_conflict(row, found[0], same_isrc=True) or "version"
        return "review", None, found, reason
    return "unavailable", None, [], None


def _needs_alternate(
    row: dict[str, Any], found: list[RemoteTrack], *, require_rating_match: bool = False
) -> bool:
    decision, _, _, reason = _classify(row, found, require_rating_match=require_rating_match)
    return decision == "unavailable" or reason in {"explicitness", "version"}


def _ytm_recording_key(track: RemoteTrack):
    # A featured artist can move between the title and the artist field. Keep
    # every credit and version, including the lead performer's position.
    title, credits = split_credits(track.artist, track.title)
    return normalize_text(title), tuple(dict.fromkeys(credits.performers)), credits.producers


def _corroborated_ytm(
    row: dict[str, Any], plausible: list[RemoteTrack]
) -> RemoteTrack | None:
    """Fill only an empty YTM slot. Neither source ISRC becomes an alias for the other."""
    sources = row.get("_bindings", [])
    codes = {normalize_isrc(s.get("isrc")) for s in sources}
    rating = _source_rating(None, row)
    if (
        len(sources) != 2 or {s["provider"] for s in sources} != {"spotify", "apple"}
        or len(row.get("_active_recordings", sources)) != 2
        or any(s.get("_alias") or private(s) for s in sources)
        or codes != set(row["_active_isrcs"])
        or (row.get("isrc") and normalize_isrc(row["isrc"]) not in codes)
        or private(row) or rating not in {"explicit", "clean"} or not row.get("_tracklists")
    ):
        return None
    # YTM reports badge presence, not a "clean" label. Require Apple to actually
    # label the clean edit, plus known and agreeing Spotify and YTM flags.
    explicit = rating == "explicit"
    for source in sources:
        kind = _rating_kind_from_payload(source)
        if kind != rating and not (
            source["provider"] == "spotify" and not explicit and kind == "unmarked"
        ):
            return None
        if source.get("explicit") is not None and source["explicit"] is not explicit:
            return None
    # Missing ratings and missing cache entries cannot break a tie. Only a
    # known opposite rating rules out a second plausible search result.
    choices = []
    for track in plausible:
        label = _rating_kind(None, track.content_rating)
        if track.explicit is None or (
            label != "unknown" and track.explicit is not (label == "explicit")
        ):
            return None
        if track.explicit is explicit:
            choices.append(track)
    if len(choices) != 1:
        return None
    candidate = choices[0]
    if (
        candidate.isrc or candidate.raw_metadata.get("isrc")
        or candidate.raw_metadata.get("videoType") not in (None, "MUSIC_VIDEO_TYPE_ATV")
        or not normalize_text(candidate.artist) or not normalize_album(candidate.album)
        or not _known_duration_ms(candidate.duration_ms)
        or _catalog_relation(row, candidate) != "match"
    ):
        return None
    key = _ytm_recording_key(candidate)
    if not key[0] or not key[1]:
        return None
    clocks = [candidate.duration_ms]
    for item in [row, *sources]:
        track = stored_recording(item)
        if (
            not _known_duration_ms(track.duration_ms) or not track.artist
            or _ytm_recording_key(track) != key
            or normalize_album(track.album) != normalize_album(candidate.album)
            or not album_versions_compatible(track.album, candidate.album)
            or recording_conflict(track, candidate, same_isrc=True)
        ):
            return None
        clocks.append(track.duration_ms)
    if max(clocks) - min(clocks) > _ISRC_ALBUM_DURATION_MS:
        return None
    covers = row.get("_covers", {})
    urls = [s.get("artwork_url") for s in sources] + [candidate.artwork_url]
    canonical_cover, _ = compare_artwork_urls(
        [row.get("artwork_url")], [candidate.artwork_url], covers
    )
    if canonical_cover == "different" or any(
        compare_artwork_urls([a], [b], covers)[0] != "same" for a, b in combinations(urls, 2)
    ):
        return None
    if not corroborated_ytm_tracklists(sources, candidate, row["_tracklists"]):
        return None
    return candidate


def _classify(
    row: dict[str, Any], found: list[RemoteTrack], *, require_rating_match: bool = False
) -> CatalogDecision:
    usable: list[tuple[RemoteTrack, str]] = []
    isrc = normalize_isrc(row.get("isrc"))
    for candidate in found:
        if _candidate_blocked(row, candidate):
            continue
        relation = _catalog_relation(row, candidate)
        same_isrc = bool(isrc and isrc == normalize_isrc(candidate.isrc))
        if relation not in _PLAUSIBLE and not same_isrc:
            continue
        conflict = _recording_conflict(row, candidate, same_isrc=same_isrc)
        if relation not in _PLAUSIBLE and not conflict:
            continue
        if require_rating_match and not _is_explicit_compatible(
            _source_rating(None, row), candidate
        ):
            conflict = "explicitness"
        usable.append((candidate, conflict or relation))
    strict = [candidate for candidate, relation in usable if relation == "match"]
    plausible = [candidate for candidate, _relation in usable]
    if any(
        t.provider == "ytm"
        and (
            t.raw_metadata.get("rating_conflict")
            or (t.explicit is None and _source_rating(None, row) in {"clean", "explicit"})
        )
        for t in plausible
    ):
        return _ask(row, usable, "explicitness")
    if (
        len(row.get("_active_isrcs", ())) == 2
        and not require_rating_match
        and usable
        and all(t.provider == "ytm" and reason == "recording" for t, reason in usable)
        and (chosen := _corroborated_ytm(row, plausible))
    ):
        return "active", chosen, [], None
    contenders = [t for t, kind in usable if kind in {"match", "album"}]
    if strict and _uncertain_tie(row, contenders):
        return _multiple(row, contenders)
    if len(strict) == 1 and all(relation != "variant" for _, relation in usable):
        track = strict[0]
        if (
            not (isrc and isrc == normalize_isrc(track.isrc))
            and not distinct_albums(row["album"], track.album)
            and _cover(row, track) == "different"
        ):
            return "review", None, strict, "album"
        return "active", track, [], None
    if len(strict) > 1:
        known_isrcs = {code for t in strict if (code := normalize_isrc(t.isrc))}
        if isrc:
            known_isrcs.add(isrc)
        if (
            len(known_isrcs) <= 1
            and not _competing_ratings(strict)
            and (chosen := _cover_choice(row, strict))
        ):
            return "active", chosen, [], None
        return _multiple(row, strict)
    return _ask(row, usable)


def _ask(
    row: dict[str, Any], usable: list[tuple[RemoteTrack, str]], reason: str | None = None
) -> CatalogDecision:
    """Make a question of the songs that are left, without clearly other versions."""
    shown = [(t, kind) for t, kind in usable if not _other_version(row, t)]
    if not shown:
        return "unavailable", None, [], None
    if len(shown) > 1:
        return _multiple(row, [t for t, _ in shown])
    return "review", None, [shown[0][0]], reason or shown[0][1]


def _other_version(row: dict[str, Any], candidate: RemoteTrack) -> bool:
    """Whether both the label in the title and the length say it is another version.

    The label alone says little. One performance can be an "Alternate Take" on one
    edition and "Take 3" on the next, but its length hardly changes. An own file keeps
    every doubt: its title often lacks the label, and it is looked up only once.
    """
    if (row.get("source_type") or "catalog") != "catalog":
        return False
    code = normalize_isrc(candidate.isrc)
    if code and code in map(normalize_isrc, (row.get("isrc"), *row.get("_active_isrcs", ()))):
        return False
    length = _known_duration_ms(row.get("duration_ms"))
    other = _known_duration_ms(candidate.duration_ms)
    if not length or not other or abs(length - other) <= _SAME_VERSION_MS:
        return False
    return versions_differ(row["title"], row["album"], candidate.title, candidate.album)


def _filter_isrc(row: dict[str, Any], tracks: list[RemoteTrack]) -> list[RemoteTrack]:
    wanted = row.get("isrc")
    if not isinstance(wanted, str) or not wanted:
        return []
    found: list[RemoteTrack] = []
    for track in tracks:
        if normalize_isrc(track.isrc) != wanted:
            continue
        if _candidate_blocked(row, track):
            continue
        found.append(track)
    return found


def _candidate_blocked(row: dict[str, Any], candidate: RemoteTrack) -> bool:
    exclusions = row.get("exclusions")
    if not isinstance(exclusions, set):
        return False
    identities = row.get("identities")
    if not isinstance(identities, list):
        return False
    for provider, catalog_id in identities + row.get("_sibling_identities", []):
        if pair_excluded(
            exclusions, provider, catalog_id, candidate.provider, candidate.catalog_id
        ):
            return True
    return False


def _recording_key(item: dict[str, Any]) -> dict[str, Any]:
    # Preserve punctuation and accents that can change search terms and version tags.
    def text(field: str) -> str:
        value = item.get(field)
        return " ".join(value.casefold().split()) if isinstance(value, str) else ""

    return {
        "artist": text("artist"),
        "title": text("title"),
        "album": text("album"),
        "duration_ms": _known_duration_ms(item.get("duration_ms")),
        "isrc": normalize_isrc(item.get("isrc")),
    }


def _lookup_evidence(row: dict[str, Any]) -> str:
    """Fingerprint search and matching inputs, excluding volatile provider metadata."""
    bindings = [
        (
            item["provider"],
            item["catalog_id"],
            item.get("_alias", False),
            _recording_key(item),
            _rating_kind_from_payload(item),
        )
        for item in row.get("_bindings", ())
    ]
    evidence = (
        _recording_key(row),
        _source_rating(None, row),
        sorted(bindings, key=lambda binding: binding[:2]),
    )
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def _miss_changed(row: dict[str, Any], miss: dict[str, Any]) -> bool:
    if "lookup_evidence_v1" in miss:
        return miss["lookup_evidence_v1"] != _lookup_evidence(row)
    # Older local placeholders retained the source fields but not binding IDs.
    # Retired single-candidate reviews instead describe the remote candidate.
    if miss.get("catalog_id") is not None:
        return False
    current = _recording_key(row)
    previous = _recording_key(miss)
    if any(previous[key] != current[key] for key in previous if key in miss):
        return True
    if "explicit" not in miss and "content_rating" not in miss:
        # Only full local receipts imply an omitted rating. _public_local
        # omitted both conflicting and unknown ratings, so compare like for like.
        if not previous.keys() <= miss.keys():
            return False
    current_rating = _source_rating(None, row)
    return _rating_kind_from_payload(miss) != (
        "unknown" if current_rating == "conflict" else current_rating
    )


def _renew_miss(
    conn: sqlite3.Connection, row: dict[str, Any], provider: str, *, duplicate: bool = False
) -> bool:
    """Renew a negative result without disturbing a review Undo's slot ID or timestamp."""
    slot = conn.execute(
        f"""
        SELECT m.id, m.raw_json, ({LOOKUP_RETRY_DUE_SQL}) AS expired
        FROM track_provider_map m
        WHERE canonical_id=:cid AND provider=:provider AND status='unavailable'
          AND match_tier='unmatched' AND catalog_id IS NULL AND library_item_id IS NULL
        """,
        {
            "cid": row["canonical_id"],
            "provider": provider,
            "ttl": f"-{NEGATIVE_CACHE_TTL_DAYS} days",
        },
    ).fetchone()
    if slot is None:
        return False
    miss = _stored_metadata(slot["raw_json"])
    if miss.get("origin") != "catalog_lookup":
        return False
    if duplicate and not slot["expired"] and not _miss_changed(row, miss):
        return True
    if not duplicate and miss.get("catalog_id") is None:
        miss = dict(_public_local(row, provider), origin="catalog_lookup")
    miss["lookup_rechecked_at"] = utcnow()
    miss["lookup_evidence_v1"] = row.get("_searched_evidence") or _lookup_evidence(row)
    conn.execute(
        "UPDATE track_provider_map SET raw_json=? WHERE id=?",
        (json.dumps(miss, sort_keys=True), slot["id"]),
    )
    return True


def _active_catalogs(conn: sqlite3.Connection, canonical_id: str) -> dict[str, str]:
    return dict(
        conn.execute(
            "SELECT provider, catalog_id FROM track_provider_map "
            "WHERE canonical_id = ? AND status = 'active' AND catalog_id IS NOT NULL",
            (canonical_id,),
        )
    )


def _save_review_conn(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    provider: str,
    candidates: list[RemoteTrack],
    reason: str,
) -> bool | None:
    """True for a new review, False for unavailable, None for a prior decision."""
    source = row["canonical_id"]
    if linked_copy(conn, source, provider):
        # A linked release has this song here already, so there is nothing to ask.
        _write_map_conn(conn, row, provider, None, "unmatched", "unavailable", None)
        return False
    src_active = _active_catalogs(conn, source)
    actionable: list[tuple[RemoteTrack, str | None]] = []
    for candidate in candidates:
        owners = conn.execute(
            "SELECT DISTINCT canonical_id FROM track_provider_bindings "
            "WHERE provider = ? AND catalog_id = ?",
            (candidate.provider, candidate.catalog_id),
        ).fetchall()
        if len(owners) > 1:
            continue
        owner = owners[0]["canonical_id"] if owners else None
        if owner == source:
            owner = None
        if owner is not None:
            if reason == "album" and conn.execute("""
                SELECT 1 FROM recording_group_members a
                JOIN recording_group_members b USING(group_id)
                WHERE a.canonical_id=? AND b.canonical_id=?
            """, (source, owner)).fetchone():
                continue
            # A provider collision requires explicit alias consent in Review.
            if not src_active or not conn.execute(
                "SELECT 1 FROM track_provider_bindings "
                "WHERE provider=? AND catalog_id=? AND canonical_id=? AND status='active'",
                (candidate.provider, candidate.catalog_id, owner),
            ).fetchone():
                continue
            # The lookup filters the candidate ID itself. Its owner can also
            # have an excluded alias or a linked release on another service.
            if group_exclusions(conn, group_track_ids(conn, source, owner)):
                continue
        elif src_active.get(candidate.provider, candidate.catalog_id) != candidate.catalog_id:
            continue
        actionable.append((candidate, owner))
        if len(actionable) == 20:
            break

    if not actionable:
        _write_map_conn(conn, row, provider, None, "unmatched", "unavailable", None)
        return False
    source_provider, source_catalog = next(iter(src_active.items()), (provider, ""))
    payload = [_public_remote(candidate, owner) for candidate, owner in actionable]
    review_id = _lookup_review_id(
        conn, source, provider, reason, source_provider, source_catalog, payload
    )
    if review_id is None:
        _renew_miss(conn, row, provider, duplicate=True)
        return None
    primary, owner = actionable[0]
    provisional_track = primary if len(actionable) == 1 and owner is None else None
    if not _write_map_conn(
        conn,
        row,
        provider,
        provisional_track,
        "unmatched",
        "needs_review",
        provisional_track.catalog_id if provisional_track else None,
    ):
        return False
    _enqueue_review_conn(
        conn, row, provider, payload, reason, source_provider, source_catalog, review_id
    )
    return True


def _write_map_conn(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    provider: str,
    track: RemoteTrack | None,
    tier: str,
    status: str,
    catalog_id: str | None,
) -> bool:
    now = utcnow()
    canonical_id = str(row["canonical_id"])
    if not _lookup_slot_free(conn, canonical_id, provider, active=status == "active"):
        return False
    if catalog_id:
        owner = conn.execute(
            """
            SELECT canonical_id FROM track_provider_bindings
            WHERE provider = ? AND catalog_id = ? AND canonical_id != ?
            """,
            (provider, catalog_id, canonical_id),
        ).fetchone()
        if owner is not None:
            return False
    if status != "active" and "_bindings" not in row:
        row = dict(row)
        _refresh_evidence(conn, [row], candidates=[])
    if status == "unavailable" and _renew_miss(conn, row, provider):
        return True
    public = _public_remote(track, canonical_id) if track else _public_local(row, provider)
    public["origin"] = "catalog_lookup"
    if status != "active":
        # Reviews can become unavailable when their provisional slot is retired.
        public["lookup_evidence_v1"] = row.get("_searched_evidence") or _lookup_evidence(row)
    payload = json.dumps(public, sort_keys=True)
    conn.execute(
        """
        DELETE FROM track_provider_map
        WHERE canonical_id = ? AND provider = ? AND match_tier != 'manual'
        """,
        (canonical_id, provider),
    )
    conn.execute(
        """
        INSERT INTO track_provider_map (
            canonical_id, provider, catalog_id, library_item_id, match_tier,
            match_confidence, status, raw_json, updated_at
        ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?)
        """,
        (
            canonical_id,
            provider,
            catalog_id,
            tier,
            _CONFIDENCE.get(tier),
            status,
            payload,
            now,
        ),
    )
    if status == "active":
        reconcile_provider_fallbacks(conn, canonical_id, provider, now)
    if status == "active" and track is not None and (track.artwork_url or track.isrc):
        conn.execute(
            """
            UPDATE tracks
            SET artwork_url = COALESCE(artwork_url, ?),
                isrc = COALESCE(NULLIF(isrc, ''), ?),
                updated_at = ?
            WHERE canonical_id = ?
            """,
            (
                sanitize_artwork_url(track.artwork_url),
                normalize_isrc(track.isrc),
                now,
                canonical_id,
            ),
        )
    return True


def _lookup_slot_free(
    conn: sqlite3.Connection, canonical_id: str, provider: str, *, active: bool = False
) -> bool:
    """Never commit a streaming binding onto an upload, even for exact album or ISRC hits."""
    suggest = provider == "spotify" and not active
    slot = conn.execute(
        f"""
        SELECT {_HAS_APPLE_FILE} FROM tracks t LEFT JOIN track_provider_map m
          ON m.canonical_id=t.canonical_id AND m.provider=:provider
        WHERE t.canonical_id=:cid AND NOT {APPLE_CLOUD_UPLOAD_OWNER}
          AND NOT {_APPLE_FILE_SLOT} AND (
            (COALESCE(t.source_type,'catalog')='catalog' AND
             (m.id IS NULL OR (m.match_tier!='manual' AND m.status='unavailable')))
            OR (:suggest AND {_UPLOAD_LOOKUP})
        )
        """,
        dict(
            cid=canonical_id, provider=provider, suggest=suggest,
            upload_ids=json.dumps(sorted(load_apple_upload_ids())) if suggest else "[]",
        ),
    ).fetchone()
    return slot is not None and (not slot[0] or bool(_public_peers(conn, {canonical_id})))


def _lookup_review_id(
    conn: sqlite3.Connection,
    source: str,
    provider: str,
    reason: str,
    source_provider: str,
    source_catalog: str,
    payload: list[dict[str, Any]],
) -> str | None:
    """Reserve the old ID scheme for the first offer. It omitted all candidate IDs."""
    key = f"lookup:{source}:{provider}:{reason}:{source_catalog}"
    review_id = "rev_" + hashlib.sha256(key.encode()).hexdigest()[:20]
    prior = conn.execute(
        "SELECT status, source_provider, candidates_json FROM review_queue WHERE review_id=?",
        (review_id,),
    ).fetchone()
    if not prior:
        return review_id
    if prior["status"] == "pending":
        return None
    # A previously unowned ID can now collide with a different release.
    offered = {(c["catalog_id"], c.get("canonical_id") or "") for c in payload}
    previous = {
        (c.get("catalog_id"), c.get("canonical_id") or "")
        for c in json.loads(prior["candidates_json"]) if isinstance(c, dict)
    }
    if prior["source_provider"] == source_provider and offered <= previous:
        return None
    # A genuinely different offer needs its own row. Never overwrite history
    # or leave a needs_review map pointing at a closed review.
    key = json.dumps([key, source_provider, sorted(offered)])
    review_id = "rev_" + hashlib.sha256(key.encode()).hexdigest()[:20]
    if conn.execute("SELECT 1 FROM review_queue WHERE review_id=?", (review_id,)).fetchone():
        return None
    return review_id


def _enqueue_review_conn(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    provider: str,
    payload: list[dict[str, Any]],
    reason: str,
    source_provider: str,
    source_catalog: str,
    review_id: str,
) -> None:
    source = _public_local(row, source_provider, source_catalog)
    source["origin"] = "catalog_lookup"
    raw_row = conn.execute(
        "SELECT raw_json FROM track_provider_map WHERE canonical_id = ? AND provider = ?",
        (row["canonical_id"], source_provider),
    ).fetchone()
    if raw_row and isinstance(raw_row["raw_json"], str):
        try:
            raw_meta = json.loads(raw_row["raw_json"])
        except json.JSONDecodeError:
            raw_meta = None
        if isinstance(raw_meta, dict):
            for key in ("explicit", "content_rating", "audio_traits"):
                if key in raw_meta and raw_meta[key] is not None:
                    source[key] = raw_meta[key]
    now = utcnow()
    conn.execute(
        """
        INSERT INTO review_queue (
            review_id, source_provider, target_provider, canonical_id,
            source_track_json, candidates_json, reason, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            review_id,
            source_provider,
            provider,
            row["canonical_id"],
            json.dumps(source, sort_keys=True),
            json.dumps(payload, sort_keys=True),
            reason,
            now,
        ),
    )


def _public_remote(track: RemoteTrack | None, canonical_id: str | None) -> dict[str, Any]:
    if track is None:
        return {}
    payload: dict[str, Any] = {
        **album_fields(track.raw_metadata),
        **playback_fields(track.raw_metadata),
        "canonical_id": canonical_id,
        "provider": track.provider,
        "catalog_id": track.catalog_id,
        "artist": track.artist,
        "title": track.title,
        "album": track.album,
        "duration_ms": track.duration_ms,
        "isrc": normalize_isrc(track.isrc),
        "artwork_url": sanitize_artwork_url(track.artwork_url),
    }
    if track.explicit is not None:
        payload["explicit"] = track.explicit
    if track.content_rating is not None:
        payload["content_rating"] = track.content_rating
    if track.raw_metadata.get("rating_conflict"):
        payload["rating_conflict"] = True
    if track.audio_traits:
        payload["audio_traits"] = list(track.audio_traits)
    return payload


def _public_local(
    row: dict[str, Any], provider: str, catalog_id: str | None = None
) -> dict[str, Any]:
    public = {
        "canonical_id": row["canonical_id"],
        "provider": provider,
        "catalog_id": catalog_id,
        "artist": row["artist"],
        "title": row["title"],
        "album": row["album"],
        "duration_ms": row["duration_ms"] if isinstance(row["duration_ms"], int) else None,
        "isrc": row.get("isrc"),
        "artwork_url": row.get("artwork_url"),
    }
    for source in row.get("_bindings", ()):
        if source["provider"] == provider and source["catalog_id"] == catalog_id:
            public.update(album_fields(source))
            break
    rating = _source_rating(None, row)
    if rating in {"clean", "explicit", "unmarked"}:
        public["explicit"] = rating == "explicit"
    if rating in {"clean", "explicit"}:
        public["content_rating"] = rating
    return public


def _apple_search_tracks(body: dict[str, Any]) -> list[RemoteTrack]:
    results = body.get("results")
    if not isinstance(results, dict):
        raise ProviderRequestError("Apple Music returned an invalid search response.")
    if "songs" not in results:
        return []
    songs = results["songs"]
    return _apple_song_list(songs.get("data") if isinstance(songs, dict) else None)


def _apple_song_list(data: Any) -> list[RemoteTrack]:
    if not isinstance(data, list):
        raise ProviderRequestError("Apple Music returned an invalid catalog response.")
    tracks: list[RemoteTrack] = []
    for row in data:
        track = _apple_song(row)
        if track is not None:
            tracks.append(track)
    return tracks


def _apple_song(row: Any) -> RemoteTrack | None:
    if not isinstance(row, dict):
        return None
    catalog_id = row.get("id")
    if not isinstance(catalog_id, str) or not catalog_id.strip():
        return None
    attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    duration = attributes.get("durationInMillis")
    isrc = attributes.get("isrc") if isinstance(attributes.get("isrc"), str) else None
    explicit, content_rating = apple_content_rating(attributes)
    return RemoteTrack(
        provider="apple",
        catalog_id=catalog_id.strip(),
        isrc=isrc,
        artist=_text(attributes.get("artistName")),
        title=_text(attributes.get("name")),
        album=_text(attributes.get("albumName")),
        duration_ms=_millis(duration),
        artwork_url=apple_artwork_url(attributes),
        explicit=explicit,
        content_rating=content_rating,
        audio_traits=apple_audio_traits(attributes),
        raw_metadata={**apple_album_fields(row, attributes), **apple_playback(row, catalog_id)},
    )


def _spotify_tracks(body: dict[str, Any]) -> list[RemoteTrack]:
    tracks = body.get("tracks")
    items = tracks.get("items") if isinstance(tracks, dict) else None
    if not isinstance(items, list):
        raise ProviderRequestError("Spotify returned an invalid search response.")
    parsed: list[RemoteTrack] = []
    for item in items:
        track = _spotify_track(item)
        if track is not None:
            parsed.append(track)
    return parsed


def _spotify_track(item: Any) -> RemoteTrack | None:
    if not isinstance(item, dict) or item.get("is_local") is True:
        return None
    if item.get("type") not in (None, "track"):
        return None
    catalog_id = item.get("id")
    if not isinstance(catalog_id, str) or not catalog_id:
        return None
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    external = item.get("external_ids") if isinstance(item.get("external_ids"), dict) else {}
    isrc = external.get("isrc") if isinstance(external.get("isrc"), str) else None
    duration = item.get("duration_ms")
    artists = item.get("artists") if isinstance(item.get("artists"), list) else []
    names = [
        artist["name"].strip()
        for artist in artists
        if isinstance(artist, dict)
        and isinstance(artist.get("name"), str)
        and artist["name"].strip()
    ]
    explicit = item.get("explicit") if isinstance(item.get("explicit"), bool) else None
    artist = ", ".join(names)
    title = _text(item.get("name"))
    album_name = _text(album.get("name"))
    duration_ms = _millis(duration)
    raw_metadata: dict[str, Any] = {
        **spotify_album_fields(item, album),
        **spotify_playback(item),
        "explicit": explicit,
        "duration_ms": duration_ms,
        "album": album_name,
        "artist": artist,
        "title": title,
    }
    return RemoteTrack(
        provider="spotify",
        catalog_id=catalog_id,
        isrc=isrc,
        artist=artist,
        title=title,
        album=album_name,
        duration_ms=duration_ms,
        artwork_url=spotify_artwork_url(album),
        explicit=explicit,
        content_rating="explicit" if explicit is True else None,
        raw_metadata=raw_metadata,
    )


def _spotify_album_track(
    item: Any, album_id: str, album_name: str, artwork_url: str | None
) -> RemoteTrack | None:
    # A market replacement cannot prove the original release's tracklist.
    if (
        not isinstance(item, dict)
        or item.get("is_local") is True
        or item.get("linked_from") is not None
    ):
        return None
    if item.get("type") not in (None, "track"):
        return None
    catalog_id = item.get("id")
    if not isinstance(catalog_id, str) or not catalog_id.strip():
        return None
    artists = item.get("artists") if isinstance(item.get("artists"), list) else []
    names = [
        artist["name"].strip()
        for artist in artists
        if isinstance(artist, dict)
        and isinstance(artist.get("name"), str)
        and artist["name"].strip()
    ]
    explicit = item.get("explicit") if isinstance(item.get("explicit"), bool) else None
    artist = ", ".join(names)
    title = _text(item.get("name"))
    duration_ms = _millis(item.get("duration_ms"))
    if (
        not title
        or not names
        or len(names) != len(artists)
        or _known_duration_ms(duration_ms) is None
        or explicit is None
    ):
        return None
    return RemoteTrack(
        provider="spotify",
        catalog_id=catalog_id,
        isrc=None,
        artist=artist,
        title=title,
        album=album_name,
        duration_ms=duration_ms,
        artwork_url=artwork_url,
        explicit=explicit,
        content_rating="explicit" if explicit is True else None,
        raw_metadata={
            **spotify_album_fields(item, {}),
            **spotify_playback(item),
            "album_id": album_id,
            "explicit": explicit,
            "duration_ms": duration_ms,
            "album": album_name,
            "artist": artist,
            "title": title,
        },
    )


def _ytm_private(item: dict[str, Any]) -> bool:
    # A public normalized ID must not mask a private raw reference, or vice versa.
    for part in (item, item.get("raw_metadata")):
        if not isinstance(part, dict):
            continue
        artists = part.get("artists")
        refs = [part.get("album"), *(artists if isinstance(artists, list) else [])]
        if (
            private(part)
            or part.get("ytm_private_disputed")
            or part.get("isPrivate")
            or part.get("local_file_path")
            or part.get("musicVideoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
            or "FEmusic_library_privately_owned_" in str(part.get("album_id"))
            or any(
                isinstance(ref, dict) and "FEmusic_library_privately_owned_" in str(ref.get("id"))
                for ref in refs
            )
        ):
            return True
    return False


def _ytm_tracks(payload: Any) -> list[RemoteTrack]:
    if not isinstance(payload, list):
        raise ProviderRequestError("YouTube Music returned an invalid search response.")
    # Normalization drops privacy flags. A single private occurrence vetoes
    # every spelling of the same video on this page, in either order.
    private_ids = {
        _text(item.get("videoId"))
        for item in payload
        if isinstance(item, dict) and _ytm_private(item)
    }
    skipped = {"uploads_skipped": 0, "unavailable_skipped": 0}
    tracks: list[RemoteTrack] = []
    for item in payload:
        if isinstance(item, dict) and (
            item.get("isAvailable") is False
            or item.get("resultType") not in (None, "song")
            or item.get("videoType") not in (None, "MUSIC_VIDEO_TYPE_ATV")
            or _text(item.get("videoId")) in private_ids
        ):
            continue
        track = _ytm_track(item, skipped)
        if track is not None and track.raw_metadata.get("source_type") != "upload":
            # Search normally has no code. Retain any unexpected ISRC as a
            # veto for the two-source exception, never as an ISRC search hit.
            if code := normalize_isrc(item.get("isrc")):
                track.raw_metadata["isrc"] = code
            tracks.append(track)
    return tracks


def _millis(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _ensure_generation(store: SecretsStore, provider: str, expected: str | None) -> None:
    if not expected or generation_of(store.read(provider)) != expected:
        raise CredentialsChanged()
