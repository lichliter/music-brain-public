"""Queue newly observed songs for the first catalog lookup in playlist_sync find."""

from __future__ import annotations

from music_brain.config import Settings
from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow
from music_brain.ingest.http import ProviderAuthExpired
from music_brain.secrets_store import SecretsStore
from music_brain.sync.catalog_lookup import (
    lookup_work,
    prune_apple_isrc_misses,
    resolve_missing_catalog_mappings,
)
from music_brain.sync.live_plan import _record_routine_changes

# Each provider may spend this many catalog requests in one cycle.
ROUTINE_LOOKUP_BUDGET = 20
_COUNT_KEYS = ("total", "resolved", "reviewed", "unavailable", "blocked", "deferred")
type CatalogUsage = dict[str, dict[str, dict[str, int]]]


def note_observed(conn, rows: list[tuple[str, str, str]]) -> None:
    """Remember canonical ids so a later cycle can retry them. Existing rows stay."""
    if not rows:
        return
    _record_routine_changes(conn, {cid for cid, _, _ in rows})
    now = utcnow()
    conn.executemany(
        """
        INSERT INTO routine_observed_work (
            canonical_id, source_provider, source_scope, observed_at
        ) VALUES (?, ?, ?, ?)
        ON CONFLICT(canonical_id) DO NOTHING
        """,
        [(canonical, provider, scope, now) for canonical, provider, scope in rows],
    )


def selected_canonical_ids(conn, *, due_only: bool = False) -> list[str]:
    """Keep future retries in the queue, but don't send them through the resolver."""
    ids = [
        row[0]
        for row in conn.execute("""
            SELECT w.canonical_id
            FROM routine_observed_work w JOIN tracks t USING (canonical_id)
            WHERE coalesce(t.source_type, 'catalog') = 'catalog'
            ORDER BY w.canonical_id
        """)
    ]
    if not due_only:
        return ids
    work = lookup_work(conn, PROVIDERS, "all_two_way", False, ids, select_only=True)
    return sorted({row["canonical_id"] for rows in work.values() for row in rows})


async def lookup_selected(
    settings: Settings,
    db: Database,
    store: SecretsStore,
    *,
    request_budget: int | dict[str, int] = ROUTINE_LOOKUP_BUDGET,
    newly_observed: set[str] | None = None,
    spotify_budget_db: Database | None = None,
) -> tuple[dict[str, int] | None, dict[str, int], CatalogUsage]:
    """Return results and provider costs. Let auth expiry pause the whole cycle."""
    limits = request_budget.values() if isinstance(request_budget, dict) else [request_budget]
    if not any(limit > 0 for limit in limits):
        return None, {}, {}
    with db.connect() as conn:
        ids = selected_canonical_ids(conn, due_only=True)
    if newly_observed is not None:
        ids = [cid for cid in ids if cid in newly_observed]
    if not ids:
        return None, {}, {}
    # Also bound direct rehearsal callers that supply their own request budgets.
    if isinstance(request_budget, int) and request_budget > ROUTINE_LOOKUP_BUDGET:
        request_budget = dict.fromkeys(PROVIDERS, request_budget)
    if (
        isinstance(request_budget, dict)
        and request_budget.get("spotify", 0) > ROUTINE_LOOKUP_BUDGET
    ):
        request_budget = {**request_budget, "spotify": ROUTINE_LOOKUP_BUDGET}
    usage: dict[str, int] = {}
    counts = await resolve_missing_catalog_mappings(
        settings,
        db,
        store,
        scope="all_two_way",
        request_budget=request_budget,
        only_canonical_ids=ids,
        requests_out=usage,
        spotify_budget_job="routine",
        spotify_budget_db=spotify_budget_db or Database(settings.db_path),
    )
    if unverified := counts.get("unverified_auth"):
        exc = ProviderAuthExpired(generation=None)
        exc.provider = unverified[0]
        raise exc
    brief = {key: int(counts.get(key) or 0) for key in _COUNT_KEYS}
    return brief, usage, counts.get("usage", {})


def prune_lookup_queue(conn) -> None:
    """Drop songs that every service has, and codes that Apple may know by now."""
    prune_apple_isrc_misses(conn)
    conn.execute(
        """
        DELETE FROM routine_observed_work AS w
        WHERE NOT EXISTS (
            SELECT 1 FROM tracks t WHERE t.canonical_id = w.canonical_id
                AND coalesce(t.source_type, 'catalog') = 'catalog'
        ) OR (
            SELECT count(*) FROM track_provider_map m WHERE m.canonical_id = w.canonical_id
                AND m.status = 'active' AND m.catalog_id IS NOT NULL
        ) = ?
        """,
        (len(PROVIDERS),),
    )
