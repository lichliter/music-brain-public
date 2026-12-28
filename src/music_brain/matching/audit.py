"""One read-only audit: fetch, back up, match, and summarize."""

import asyncio
import json
import sqlite3
import uuid
from contextlib import AsyncExitStack
from typing import Any

from music_brain.auth.apple import AppleAuthExpired
from music_brain.auth.guard import CredentialsChanged, run_if_current, update_account_if_current
from music_brain.auth.spotify import SpotifyAuthExpired
from music_brain.auth.ytm import YtmAuthExpired
from music_brain.config import Settings
from music_brain.constants import PROVIDERS
from music_brain.db import (
    Database,
    cooldown_deadline,
    fail_abandoned_runs,
    set_catalog_cooldown,
    utcnow,
)
from music_brain.ingest.apple import fetch_apple_dump
from music_brain.ingest.backup import (
    prune_old_backups,
    write_audit_summary,
    write_provider_backups,
)
from music_brain.ingest.http import (
    ProviderRequestError,
    UnsafeUrlError,
    read_providers,
    request_error_details,
    run_blocking,
)
from music_brain.ingest.models import ProviderDump
from music_brain.ingest.sanitize import (
    AUDIT_FAILED,
    collect_secret_strings,
    provider_failure_message,
    scrub,
)
from music_brain.ingest.spotify import fetch_spotify_dump
from music_brain.ingest.ytm import fetch_ytm_dump
from music_brain.locks import provider_lock, release_job_lock, try_acquire_job_lock
from music_brain.matching.matcher import ApplyResult, apply_dumps
from music_brain.matching.queries import (
    active_provider_sets,
    overlap_counts,
    playlist_audit,
    review_reason_counts,
)
from music_brain.secrets_store import SecretsStore, generation_of
from music_brain.spotify_jobs import spotify_job

_FETCHERS = {
    "spotify": fetch_spotify_dump,
    "apple": fetch_apple_dump,
    "ytm": fetch_ytm_dump,
}
_progress: dict[str, dict[str, str]] = {}
_active_lock_fds: dict[str, int] = {}
_lock = asyncio.Lock()


def _try_acquire_audit_lock(db: Database) -> int | None:
    """Acquire the shared audit/dry-run advisory lock."""
    return try_acquire_job_lock(db.db_path.parent)


def _release_audit_lock(fd: int | None) -> None:
    release_job_lock(fd)


def _release_run_lock(run_id: str) -> None:
    _release_audit_lock(_active_lock_fds.pop(run_id, None))


class AuditInProgress(Exception):
    """An audit row is already running."""


class NoProviderConnected(Exception):
    """None of the providers are connected."""


def connected_providers(db: Database, store: SecretsStore) -> list[str]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT provider, auth_status FROM provider_accounts ORDER BY provider"
        ).fetchall()
    found: list[str] = []
    for row in rows:
        provider = str(row["provider"])
        if row["auth_status"] != "connected" or provider not in _FETCHERS:
            continue
        if store.read(provider):
            found.append(provider)
    return [provider for provider in PROVIDERS if provider in found]


async def begin_audit(db: Database, store: SecretsStore) -> str:
    async with _lock:
        providers = connected_providers(db, store)
        if not providers:
            if _running(db):
                raise AuditInProgress()
            raise NoProviderConnected()
        lock_fd = _try_acquire_audit_lock(db)
        if lock_fd is None:
            raise AuditInProgress()
        run_id = str(uuid.uuid4())
        try:
            _insert_run(db, run_id)
        except sqlite3.IntegrityError as exc:
            _release_audit_lock(lock_fd)
            raise AuditInProgress() from exc
        except Exception:
            _release_audit_lock(lock_fd)
            raise
        _active_lock_fds[run_id] = lock_fd
        _progress[run_id] = {"stage": "starting", "detail": "Starting read-only audit"}
        return run_id


def recover_abandoned_audits(db: Database) -> None:
    """Mark audits left ``running`` by a crash or restart as failed.

    Only recovers when the process-wide advisory audit lock can be acquired,
    so a second process starting against the same DB will never release a live
    audit claim held by another active process.
    """
    lock_fd = _try_acquire_audit_lock(db)
    if lock_fd is None:
        return
    try:
        with db.transaction(immediate=True) as conn:
            fail_abandoned_runs(conn)
    finally:
        _release_audit_lock(lock_fd)


@spotify_job("audit")
async def execute_audit(settings: Settings, db: Database, store: SecretsStore, run_id: str) -> None:
    try:
        secrets = _secret_values(store)
        await _execute(settings, db, store, run_id, secrets)
    except asyncio.CancelledError:
        _finish(
            db,
            run_id,
            status="failed",
            summary={"has_audit": False, "stage": "failed"},
            backup_path=None,
            error="Audit interrupted.",
        )
        raise
    except Exception:
        _finish(
            db,
            run_id,
            status="failed",
            summary={"has_audit": False, "stage": "failed"},
            backup_path=None,
            error=AUDIT_FAILED,
        )
    finally:
        _release_run_lock(run_id)


def audit_status(db: Database, run_id: str | None = None) -> dict[str, Any] | None:
    with db.connect() as conn:
        if run_id is not None:
            row = conn.execute(
                """
                SELECT run_id, status, started_at, finished_at, summary_json
                FROM sync_runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT run_id, status, started_at, finished_at, summary_json
                FROM sync_runs
                WHERE mode = 'audit'
                ORDER BY rowid DESC
                LIMIT 1
                """
            ).fetchone()
    if row is None and run_id is not None:
        return None
    if row is None:
        return {
            "running": False,
            "run_id": None,
            "stage": None,
            "detail": None,
            "started_at": None,
            "finished_at": None,
            "status": None,
        }
    summary = _load_json(row["summary_json"])
    progress = _progress.get(str(row["run_id"]), {})
    stage = progress.get("stage")
    detail = progress.get("detail")
    if not stage and isinstance(summary, dict):
        stage = summary.get("stage") if isinstance(summary.get("stage"), str) else None
        detail = summary.get("detail") if isinstance(summary.get("detail"), str) else None
    return {
        "running": row["status"] == "running",
        "run_id": row["run_id"],
        "stage": stage,
        "detail": detail,
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": row["status"],
    }


def latest_summary(db: Database) -> dict[str, Any]:
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT summary_json
            FROM sync_runs
            WHERE mode = 'audit' AND status = 'succeeded' AND summary_json IS NOT NULL
            ORDER BY rowid DESC
            LIMIT 1
            """
        ).fetchone()
    if row is None:
        return {"has_audit": False}
    summary = _load_json(row["summary_json"])
    if not isinstance(summary, dict) or "total_canonical_tracks" not in summary:
        return {"has_audit": False}
    payload = dict(summary)
    payload["has_audit"] = True
    payload.pop("stage", None)
    payload.pop("detail", None)
    return payload


async def _execute(
    settings: Settings,
    db: Database,
    store: SecretsStore,
    run_id: str,
    secrets: list[str],
) -> None:
    dumps: dict[str, ProviderDump] = {}
    warnings: dict[str, list[str]] = {provider: [] for provider in PROVIDERS}
    providers = connected_providers(db, store)
    generations = {provider: generation_of(store.read(provider)) for provider in providers}
    with db.connect() as conn:
        held = {
            row[0]
            for row in conn.execute(
                "SELECT provider FROM provider_accounts "
                "WHERE julianday(catalog_cooldown_until) > julianday('now')"
            )
        }
        apple_pairings = dict(
            conn.execute(
                "SELECT provider_playlist_id,playlist_id FROM playlist_provider_map "
                "WHERE provider='apple'"
            )
        )
    auth_paused = False
    failed = False
    for provider in providers:
        if provider in held:
            failed = True
            warnings[provider].append("Provider is on cooldown. Audit deferred.")

    def report(stage: str, detail: str) -> None:
        _note(db, run_id, stage, scrub(detail, secrets))

    async def read(provider: str) -> ProviderDump:
        report(provider, f"Reading {provider}")
        try:
            return await _fetcher(provider)(store, db, report)
        except Exception as exc:
            status, delay = request_error_details(exc)
            if status == 429:
                # Persist the hold even if another provider fails or the audit is cancelled.
                until = cooldown_deadline(delay)

                def remember(_current):
                    with db.transaction() as conn:
                        set_catalog_cooldown(conn, provider, until)

                await run_if_current(
                    provider=provider,
                    store=store,
                    expected_generation=generations[provider],
                    commit=remember,
                )
            raise

    results = await read_providers((p for p in providers if p not in held), read)
    # Token refresh may have changed which strings must be excluded from persisted data.
    secrets = list(dict.fromkeys([*secrets, *_secret_values(store)]))
    for provider, result in results.items():
        if not isinstance(result, Exception):
            dumps[provider] = result
        elif isinstance(result, CredentialsChanged):
            failed = True
            warnings[provider].append("Credentials changed during the audit.")
        elif isinstance(result, UnsafeUrlError):
            failed = True
            warnings[provider].append("Rejected an off-origin pagination URL.")
        elif _is_auth(result):
            auth_paused = True
            warnings[provider].append("Authentication expired.")
            generation = getattr(result, "generation", generations[provider])
            await _mark_expired(store, db, provider, generation)
        elif request_error_details(result)[0] == 429:
            failed = True
            warnings[provider].append("Provider rate limited. Audit deferred.")
        else:
            failed = True
            warnings[provider].append(provider_failure_message(provider))
    if auth_paused:
        status = "paused_auth"
    elif failed:
        status = "failed"
    else:
        status = "succeeded"
    facts = ApplyResult(likes={provider: set() for provider in PROVIDERS}, apple_library=set())
    if status != "succeeded":
        await _finish_without_canonical_changes(
            settings, db, run_id, dumps, warnings, facts, secrets, status
        )
        return
    _note(db, run_id, "backup", "Writing raw JSON backup")
    try:
        backup_dir = await run_blocking(
            write_provider_backups, settings.backups_dir, run_id, dumps, secrets
        )
    except Exception:
        _finish(
            db,
            run_id,
            status="failed",
            summary={"has_audit": False, "stage": "failed"},
            backup_path=None,
            error=AUDIT_FAILED,
        )
        return
    _note(db, run_id, "matching", "Matching tracks across services")
    built_summary: dict[str, Any] = {}

    def _stage_summary_before_commit(conn: sqlite3.Connection, result: ApplyResult) -> None:
        nonlocal built_summary
        built_summary = _build_summary(
            db,
            run_id=run_id,
            dumps=dumps,
            warnings=warnings,
            facts=result,
            backup_path=str(backup_dir),
            matched=True,
            conn=conn,
        )
        write_audit_summary(backup_dir, built_summary, secrets)

    try:
        # The other reads and the backup can outlast a credential rotation. Acquire
        # locks in provider order, then verify every generation before publishing.
        async with AsyncExitStack() as locks:
            for provider in dumps:
                await locks.enter_async_context(provider_lock(provider))
            for provider in dumps:
                if generation_of(store.read(provider)) != generations[provider]:
                    raise CredentialsChanged()
            options = {"apple_pairings": apple_pairings} if "apple" in dumps else {}
            facts = await run_blocking(
                apply_dumps, db, dumps, before_commit=_stage_summary_before_commit, **options
            )
    except Exception:
        _finish(
            db,
            run_id,
            status="failed",
            summary={"has_audit": False, "stage": "failed"},
            backup_path=str(backup_dir),
            error=AUDIT_FAILED,
        )
        return
    summary = built_summary or _build_summary(
        db,
        run_id=run_id,
        dumps=dumps,
        warnings=warnings,
        facts=facts,
        backup_path=str(backup_dir),
        matched=True,
    )
    _note(db, run_id, "done", "Audit finished")
    _finish(
        db,
        run_id,
        status="succeeded",
        summary=scrub(summary, secrets),
        backup_path=str(backup_dir),
        error=None,
    )
    try:
        await run_blocking(
            prune_old_backups,
            settings.backups_dir,
            db,
            keep_live=settings.max_live_backups,
            keep_audit=settings.max_audit_backups,
        )
    except Exception:
        pass


def _build_summary(
    db: Database,
    *,
    run_id: str,
    dumps: dict[str, ProviderDump],
    warnings: dict[str, list[str]],
    facts: ApplyResult,
    backup_path: str | None,
    matched: bool,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    if matched:
        sets = active_provider_sets(db, conn=conn)
        reasons = review_reason_counts(db, conn=conn)
        playlists = playlist_audit(db, conn=conn)
    else:
        sets = {provider: set() for provider in PROVIDERS}
        reasons = {}
        playlists = {
            "total": 0,
            "two_way": 0,
            "ignored": 0,
            "drifted": 0,
            "playlists": [],
        }
    if conn is not None:
        total = int(conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]) if matched else 0
        started = conn.execute(
            "SELECT started_at FROM sync_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    else:
        with db.connect() as owned:
            total = (
                int(owned.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]) if matched else 0
            )
            started = owned.execute(
                "SELECT started_at FROM sync_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
    skipped = {provider: dict(dump.skipped_counts) for provider, dump in dumps.items()}
    merged_warnings = {
        provider: [*warnings.get(provider, []), *dumps[provider].warnings] for provider in dumps
    }
    for provider, messages in warnings.items():
        merged_warnings.setdefault(provider, [])
        for message in messages:
            if message not in merged_warnings[provider]:
                merged_warnings[provider].append(message)
    return {
        "has_audit": True,
        "run_id": run_id,
        "started_at": started["started_at"] if started is not None else None,
        "finished_at": utcnow(),
        "total_canonical_tracks": total,
        "provider_track_counts": {provider: len(sets.get(provider, ())) for provider in PROVIDERS},
        "overlap_counts": overlap_counts(sets),
        "likes_audit": _likes_audit(facts),
        "playlists_audit": playlists,
        "review_queue_count": sum(reasons.values()),
        "review_reasons": reasons,
        "skipped_counts": skipped,
        "warnings": {
            provider: messages for provider, messages in merged_warnings.items() if messages
        },
        "backup_path": backup_path,
    }


def _likes_audit(facts: ApplyResult) -> dict[str, Any]:
    spotify = facts.likes.get("spotify", set())
    apple = facts.likes.get("apple", set())
    ytm = facts.likes.get("ytm", set())
    library = facts.apple_library
    return {
        "spotify_likes": len(spotify),
        "ytm_likes": len(ytm),
        "apple_favorites": len(apple),
        "apple_library_songs": len(library),
        "overlap": {
            "spotify_ytm": len(spotify & ytm),
            "spotify_apple_favorites": len(spotify & apple),
            "spotify_apple_library": len(spotify & library),
            "ytm_apple_favorites": len(ytm & apple),
            "ytm_apple_library": len(ytm & library),
            "apple_favorites_and_library": len(apple & library),
            "all_three_favorites": len(spotify & ytm & apple),
            "all_three_library": len(spotify & ytm & library),
        },
    }


def _insert_run(db: Database, run_id: str) -> None:
    with db.transaction(immediate=True) as conn:
        fail_abandoned_runs(conn)
        running = conn.execute(
            "SELECT 1 FROM sync_runs WHERE status = 'running' LIMIT 1"
        ).fetchone()
        if running is not None:
            raise AuditInProgress()
        conn.execute(
            """
            INSERT INTO sync_runs (run_id, mode, status, started_at, summary_json)
            VALUES (?, 'audit', 'running', ?, ?)
            """,
            (
                run_id,
                utcnow(),
                json.dumps({"stage": "starting", "detail": "Starting read-only audit"}),
            ),
        )


def _finish(
    db: Database,
    run_id: str,
    *,
    status: str,
    summary: dict[str, Any] | None,
    backup_path: str | None,
    error: str | None,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = ?, finished_at = ?, backup_path = ?, summary_json = ?, error_message = ?
            WHERE run_id = ?
            """,
            (
                status,
                utcnow(),
                backup_path,
                json.dumps(summary) if summary is not None else None,
                error,
                run_id,
            ),
        )


def _note(db: Database, run_id: str, stage: str, detail: str) -> None:
    safe_detail = " ".join(detail.split())[:200]
    _progress[run_id] = {"stage": stage, "detail": safe_detail}
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET summary_json = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (json.dumps({"stage": stage, "detail": safe_detail}), run_id),
        )


def _running(db: Database) -> bool:
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM sync_runs
            WHERE status = 'running'
            LIMIT 1
            """
        ).fetchone()
    return row is not None


async def _finish_without_canonical_changes(
    settings: Settings,
    db: Database,
    run_id: str,
    dumps: dict[str, ProviderDump],
    warnings: dict[str, list[str]],
    facts: ApplyResult,
    secrets: list[str],
    status: str,
) -> None:
    summary = _build_summary(
        db,
        run_id=run_id,
        dumps=dumps,
        warnings=warnings,
        facts=facts,
        backup_path=None,
        matched=False,
    )
    backup_path = None
    try:
        backup_dir = await run_blocking(
            write_provider_backups, settings.backups_dir, run_id, dumps, secrets
        )
        summary["backup_path"] = str(backup_dir)
        await run_blocking(write_audit_summary, backup_dir, summary, secrets)
        backup_path = str(backup_dir)
    except Exception:
        backup_path = None
        summary["backup_path"] = None
    if status == "paused_auth":
        error = "A provider rejected the read-only credentials."
    else:
        error = "One or more providers could not be read."
    _finish(
        db,
        run_id,
        status=status,
        summary=scrub(summary, secrets),
        backup_path=backup_path,
        error=error,
    )


async def _mark_expired(
    store: SecretsStore,
    db: Database,
    provider: str,
    generation: str | None,
) -> None:
    """Expire only the generation that made the failed request."""
    await update_account_if_current(
        provider=provider,
        store=store,
        db=db,
        expected_generation=generation,
        auth_status="expired",
        last_error="Authentication expired during the read-only audit.",
    )


def _secret_values(store: SecretsStore) -> list[str]:
    payloads = []
    for provider in PROVIDERS:
        data = store.read(provider)
        if isinstance(data, dict):
            payloads.append(data)
    return collect_secret_strings(payloads)


def _fetcher(provider: str):
    return {
        "spotify": fetch_spotify_dump,
        "apple": fetch_apple_dump,
        "ytm": fetch_ytm_dump,
    }[provider]


def _is_auth(exc: BaseException) -> bool:
    if request_error_details(exc)[0] in (401, 403):
        return True
    if isinstance(exc, ProviderRequestError):
        return exc.auth
    return isinstance(exc, SpotifyAuthExpired | AppleAuthExpired | YtmAuthExpired)


def _load_json(raw: object) -> Any:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
