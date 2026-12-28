"""SQLite connection, idempotent migrations, and small account helpers.

Each unit of work opens its own connection. A connection is never shared across
requests or threads.
"""

import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from music_brain.constants import PROVIDERS

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_ACCOUNT_FIELDS = {
    "account_label",
    "storefront",
    "apple_likes_mapping",
    "auth_status",
    "last_verified_at",
    "last_error",
}

_PLAYLIST_ITEM_PROVIDER_MAP_SQL = """
CREATE TABLE IF NOT EXISTS playlist_item_provider_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_item_id INTEGER NOT NULL REFERENCES playlist_items (id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    provider_item_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (playlist_item_id, provider),
    UNIQUE (provider, provider_item_id)
)
"""

_PLAYLISTS_SQL = """
CREATE TABLE playlists__new (
    playlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sync_mode TEXT NOT NULL DEFAULT 'two_way' CHECK (
        sync_mode IN ('two_way', 'ignored', 'from_ytm')
    ),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT,
    sync_mode_locked INTEGER NOT NULL DEFAULT 0 CHECK (sync_mode_locked IN (0, 1))
)
"""

_PLAYLIST_ITEMS_SQL = """
CREATE TABLE playlist_items__new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL REFERENCES playlists (playlist_id) ON DELETE CASCADE,
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    added_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT,
    provider_item_meta_json TEXT
)
"""


def utcnow() -> str:
    """UTC timestamp with microseconds so same-second rows still order stably."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Database:
    """Lightweight handle. ``connect`` and ``transaction`` open a private connection."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = _open_connection(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Commit one unit of work.

        ``immediate=True`` starts ``BEGIN IMMEDIATE`` before any statement so
        concurrent writers block instead of both observing ``pending``.
        """
        if not immediate:
            with self.connect() as conn:
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return
        conn = _open_connection(self.db_path)
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def _open_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    apply_connection_pragmas(conn)
    return conn


def apply_connection_pragmas(conn: sqlite3.Connection) -> None:
    """Per-connection pragmas. ``journal_mode`` is persistent; the others are not."""
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")


def apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    apply_connection_pragmas(conn)


def load_migrations() -> list[tuple[int, str, str | None]]:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    start22 = sql.index("-- Migration 22.")
    start23 = sql.index("-- Migration 23.")
    start24 = sql.index("-- Migration 24.")
    start26 = sql.index("-- Migration 26.")
    start27 = sql.index("-- Migration 27.")
    return [
        (1, "initial_schema", sql[:start22]),
        (2, "playlist_item_occurrences", None),
        (3, "single_running_audit", None),
        (4, "phase2_artwork_reviews_settings", None),
        (5, "single_running_job_and_exclusion_reviews", None),
        (6, "provider_catalog_cooldown", None),
        (
            7,
            "audit_track_order",
            "CREATE INDEX IF NOT EXISTS idx_tracks_display_order "
            "ON tracks (display_artist, display_title, canonical_id)",
        ),
        (8, "playlist_two_way_or_ignored", None),
        (
            9,
            "unconfirmed_playlist_writes",
            """
            CREATE TABLE IF NOT EXISTS pending_playlist_writes (
                provider TEXT NOT NULL,
                scope TEXT NOT NULL,
                remote_id TEXT,
                entries_json TEXT NOT NULL,
                PRIMARY KEY (provider, scope)
            )
        """,
        ),
        (10, "snapshot_read_completeness", None),
        (11, "review_research", None),
        (
            12,
            "routine_observed_work",
            """
            CREATE TABLE IF NOT EXISTS routine_observed_work (
                canonical_id TEXT PRIMARY KEY,
                source_provider TEXT NOT NULL,
                source_scope TEXT NOT NULL,
                observed_at TEXT NOT NULL
            )
        """,
        ),
        (
            13,
            "pending_removal_evidence",
            """
            CREATE TABLE IF NOT EXISTS pending_removal_evidence (
                source TEXT NOT NULL, source_scope TEXT NOT NULL, source_remote TEXT,
                destination TEXT NOT NULL, destination_scope TEXT NOT NULL, destination_remote TEXT,
                canonical_id TEXT NOT NULL, prior_json TEXT NOT NULL,
                observed_key TEXT NOT NULL, target_key TEXT NOT NULL,
                PRIMARY KEY(source, source_scope, destination, destination_scope, target_key)
            )
        """,
        ),
        (
            14,
            "catalog_misses_and_routine_backups",
            """
            CREATE TABLE IF NOT EXISTS apple_isrc_misses (
                storefront TEXT NOT NULL,
                isrc TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                PRIMARY KEY (storefront, isrc)
            );
            CREATE TABLE IF NOT EXISTS routine_backups (
                backup_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            );
        """,
        ),
        (
            15,
            "contradicted_like_receipts",
            """
            CREATE TABLE IF NOT EXISTS contradicted_like_receipts (
                snapshot_id INTEGER NOT NULL REFERENCES sync_snapshots(id) ON DELETE CASCADE,
                canonical_id TEXT NOT NULL,
                observed_absent INTEGER NOT NULL CHECK (observed_absent IN (0, 1)),
                PRIMARY KEY (snapshot_id, canonical_id)
            );
            -- A checkpoint upsert reuses its row id, even for a new receipt.
            CREATE TRIGGER IF NOT EXISTS replace_like_receipts
            AFTER UPDATE OF snapshot_hash, captured_at ON sync_snapshots
            WHEN OLD.scope IN ('live:likes', 'live:apple_library')
                AND (OLD.snapshot_hash != NEW.snapshot_hash OR OLD.captured_at != NEW.captured_at)
            BEGIN
                DELETE FROM contradicted_like_receipts WHERE snapshot_id=OLD.id;
            END;
        """,
        ),
        (
            16,
            "pending_like_writes",
            """
            -- One serial writer. Never cascade away an unresolved request on a rebind.
            CREATE TABLE IF NOT EXISTS pending_like_writes (
                canonical_id TEXT PRIMARY KEY NOT NULL,
                provider TEXT NOT NULL,
                scope TEXT NOT NULL CHECK (scope IN ('likes', 'apple_library')),
                action TEXT NOT NULL CHECK (action IN ('add', 'remove')),
                catalog_id TEXT NOT NULL,
                library_item_id TEXT,
                run_id TEXT NOT NULL
            );
            -- A partial read can expose another owner of a requested handle
            -- without being allowed to advance a checkpoint.
            CREATE TABLE IF NOT EXISTS pending_like_aliases (
                canonical_id TEXT NOT NULL REFERENCES pending_like_writes ON DELETE CASCADE,
                alias_id TEXT NOT NULL,
                PRIMARY KEY (canonical_id, alias_id)
            );
            -- A partial read may identify a catalog item before it has an owner.
            CREATE TABLE IF NOT EXISTS pending_like_catalogs (
                canonical_id TEXT NOT NULL REFERENCES pending_like_writes ON DELETE CASCADE,
                catalog_hash TEXT NOT NULL,
                PRIMARY KEY (canonical_id, catalog_hash)
            );
        """,
        ),
        (
            17,
            "routine_like_conflicts",
            """
            -- These observations only veto changes. They are independent
            -- of the verified receipts needed to retry a provider removal.
            CREATE TABLE IF NOT EXISTS routine_like_absences (
                snapshot_id INTEGER NOT NULL REFERENCES sync_snapshots(id) ON DELETE CASCADE,
                canonical_id TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, canonical_id)
            );
            INSERT OR IGNORE INTO routine_like_absences
            SELECT snapshot_id, canonical_id FROM contradicted_like_receipts WHERE observed_absent;
            -- A positive against a negative checkpoint can still win the
            -- ordinary diff, but only while that same delta remains visible.
            -- A return against a positive checkpoint needs full agreement.
            CREATE TABLE IF NOT EXISTS routine_like_conflicts (
                canonical_id TEXT PRIMARY KEY REFERENCES tracks(canonical_id) ON DELETE CASCADE,
                gain_snapshot_id INTEGER REFERENCES sync_snapshots(id) ON DELETE SET NULL
            );
            CREATE TRIGGER IF NOT EXISTS replace_routine_like_absences
            AFTER UPDATE OF snapshot_hash, captured_at ON sync_snapshots
            WHEN OLD.snapshot_hash != NEW.snapshot_hash OR OLD.captured_at != NEW.captured_at
            BEGIN
                DELETE FROM routine_like_absences WHERE snapshot_id=OLD.id;
                UPDATE routine_like_conflicts SET gain_snapshot_id=NULL
                WHERE gain_snapshot_id=OLD.id;
            END;
        """,
        ),
        (
            18,
            "recording_change_history",
            """
            -- Local, append-only explanations of recording changes. No provider
            -- payloads, secrets, or web addresses. Nothing else references this
            -- table, so dropping it rolls the feature back without touching
            -- the library.
            CREATE TABLE IF NOT EXISTS recording_events (
                event_id TEXT PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                canonical_id TEXT,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                album TEXT NOT NULL DEFAULT '',
                provider TEXT,
                scope TEXT,
                playlist_id TEXT,
                playlist_name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL CHECK (kind IN (
                    'observation', 'plan', 'preview', 'attempt',
                    'confirmed', 'uncertain', 'blocker'
                )),
                action TEXT CHECK (action IS NULL OR action IN ('add', 'remove')),
                reason TEXT,
                hold_origin TEXT CHECK (
                    hold_origin IS NULL OR hold_origin IN ('direct', 'other_scope')
                ),
                caused_by_provider TEXT,
                caused_by_scope TEXT,
                run_id TEXT,
                run_mode TEXT CHECK (
                    run_mode IS NULL OR run_mode IN ('dry_run', 'live', 'routine')
                )
            );
            CREATE TABLE IF NOT EXISTS recording_event_keys (
                event_id TEXT NOT NULL REFERENCES recording_events(event_id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                catalog_id TEXT NOT NULL,
                PRIMARY KEY (event_id, provider, catalog_id)
            );
            CREATE INDEX IF NOT EXISTS idx_recording_events_song
                ON recording_events (canonical_id, recorded_at, event_id);
            CREATE INDEX IF NOT EXISTS idx_recording_events_when
                ON recording_events (recorded_at, event_id);
            CREATE INDEX IF NOT EXISTS idx_recording_event_keys_catalog
                ON recording_event_keys (provider, catalog_id);
        """,
        ),
        (19, "playlist_from_ytm", None),
        (20, "track_provider_aliases", sql[sql.index("-- Migration 20."):start22]),
        (21, "split_membership_guards", None),
        (22, "recording_groups_and_fallbacks", sql[start22:start23]),
        (23, "shared_like_resolutions", sql[start23:start24]),
        (24, "concerts_discovery", sql[start24:start26]),
        (25, "concert_venue_visibility", None),
        (26, "artwork_fingerprints", sql[start26:start27]),
        (27, "album_tracklists", sql[start27:]),
        (
            28,
            "spotify_optional_budget",
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS spotify_optional_charges (
                charged_at TEXT NOT NULL,
                job TEXT NOT NULL CHECK (job IN ('backfill','album','routine','review')),
                units INTEGER NOT NULL CHECK (units BETWEEN 1 AND 240)
            );
            CREATE TABLE IF NOT EXISTS spotify_budget_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                generation INTEGER NOT NULL DEFAULT 0,
                gate_until TEXT
            );
            -- A later auth update can overwrite the start of a legacy hold.
            -- Conservatively gate every active deadline on upgrade.
            INSERT OR IGNORE INTO spotify_budget_state(id, gate_until)
            VALUES (1, (
                SELECT catalog_cooldown_until FROM provider_accounts
                WHERE provider='spotify'
                  AND julianday(catalog_cooldown_until) > julianday('now')
            ));
            -- Changing a deadline invalidates any recovery already in flight,
            -- even for a short hold that expires before the cycle finishes.
            -- Ordinary cleanup must never remove the post-cooldown gate.
            CREATE TRIGGER IF NOT EXISTS spotify_budget_cooldown
            AFTER UPDATE OF catalog_cooldown_until ON provider_accounts
            WHEN NEW.provider='spotify' AND NEW.catalog_cooldown_until IS NOT NULL
              AND NEW.catalog_cooldown_until IS NOT OLD.catalog_cooldown_until
            BEGIN
                UPDATE spotify_budget_state
                SET generation = generation + 1,
                    gate_until = CASE
                        WHEN julianday(gate_until) > julianday(NEW.catalog_cooldown_until)
                            THEN gate_until
                        -- The setter stamps the request before waiting on a
                        -- writer. Round to whole Retry-After seconds so a
                        -- 3600-second response survives timestamp conversion.
                        WHEN gate_until IS NOT NULL OR round((
                            julianday(NEW.catalog_cooldown_until) - CASE
                                WHEN NEW.updated_at IS NOT OLD.updated_at
                                    THEN julianday(NEW.updated_at)
                                ELSE julianday('now')
                            END
                        ) * 86400) >= 3600 THEN NEW.catalog_cooldown_until
                    END
                WHERE id = 1;
            END;
            """,
        ),
        (
            29,
            "playlist_sync_v2",
            """
            -- Playlists adopted by the per-song playlist sync. The older live
            -- engine skips every playlist listed here. Deleting a row hands the
            -- playlist back to it.
            CREATE TABLE IF NOT EXISTS playlist_sync_state (
                playlist_id TEXT PRIMARY KEY
                    REFERENCES playlists (playlist_id) ON DELETE CASCADE,
                desired_json TEXT NOT NULL,
                adopted_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            -- One checkpoint per provider copy: the physical entries seen on the
            -- last usable read and the writes sent after it.
            CREATE TABLE IF NOT EXISTS playlist_sync_copies (
                playlist_id TEXT NOT NULL
                    REFERENCES playlist_sync_state (playlist_id) ON DELETE CASCADE,
                provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
                remote_id TEXT NOT NULL,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (playlist_id, provider)
            );
            """,
        ),
        (30, "concert_cities", None),
        (
            31,
            "likes_sync",
            """
            -- Liked songs in the per-song sync. 'desired' has the songs that should be
            -- liked everywhere, and each service its last checkpoint. The older live
            -- engine leaves likes alone while the row 'desired' exists.
            CREATE TABLE IF NOT EXISTS likes_sync (
                part TEXT PRIMARY KEY CHECK (part IN ('desired', 'spotify', 'apple', 'ytm')),
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """,
        ),
        (
            32,
            "clean_up_answers",
            """
            -- The owner's answer in Review about each removal that the per-song sync holds
            -- back. The list is a playlist or 'likes'. The sync deletes an answer once the
            -- song is settled on every service.
            CREATE TABLE IF NOT EXISTS clean_up_answers (
                playlist_id TEXT NOT NULL,
                canonical_id TEXT NOT NULL,
                answer TEXT NOT NULL CHECK (answer IN ('remove', 'keep')),
                answered_at TEXT NOT NULL,
                PRIMARY KEY (playlist_id, canonical_id)
            );
            """,
        ),
        (
            33,
            "swipe_unlikes",
            """
            CREATE TABLE IF NOT EXISTS swipe_unlikes (
                id INTEGER PRIMARY KEY,
                canonical_id TEXT NOT NULL,
                requested_at TEXT NOT NULL
            );
            """,
        ),
        (
            34,
            "sorted_likes",
            """
            -- Playlists for a mood, that new likes are sorted into, in the order of the Swipe page.
            CREATE TABLE IF NOT EXISTS vibes (
                playlist_id TEXT PRIMARY KEY,
                place INTEGER NOT NULL
            );
            -- What became of a new like. guess_json has the vibes that are lit on its card,
            -- lists_json those that it goes onto. That is NULL while the card waits for an
            -- answer. taken_at is set when a sync acts on it, and done_at once it has gone through.
            CREATE TABLE IF NOT EXISTS sorted_likes (
                canonical_id TEXT PRIMARY KEY,
                found_at TEXT NOT NULL,
                guess_json TEXT NOT NULL,
                lists_json TEXT,
                answered_at TEXT,
                taken_at TEXT,
                done_at TEXT
            );
            """,
        ),
        (35, "vibe_tags_and_languages", None),
    ]


# Version 16 on this lineage installs the pending Like writer. A draft reused
# version 16 for the conflict tables that migration 17 installs here.
_V16_NAME = "pending_like_writes"
_V16_COLUMNS = {
    "pending_like_writes": {
        "canonical_id",
        "provider",
        "scope",
        "action",
        "catalog_id",
        "library_item_id",
        "run_id",
    },
    "pending_like_aliases": {"canonical_id", "alias_id"},
    "pending_like_catalogs": {"canonical_id", "catalog_hash"},
}
_DRAFT_V16_TABLES = (
    "routine_like_absences",
    "routine_like_conflicts",
)
_V17_COLUMNS = {
    "routine_like_absences": {"snapshot_id", "canonical_id"},
    "routine_like_conflicts": {"canonical_id", "gain_snapshot_id"},
}


def _like_tables_match(
    conn: sqlite3.Connection,
    present: set[str],
    expected: dict[str, set[str]],
) -> bool:
    return all(
        table in present and _column_names(conn, table) == columns
        for table, columns in expected.items()
    )


def _guard_v16_ledger(conn: sqlite3.Connection) -> None:
    """Refuse a draft version 16 before any later migration writes.

    The check only reads ``schema_migrations`` and the table catalog. It does
    not rename a ledger row, drop or recreate tables, or copy draft rows onto
    the main version numbers.
    """
    recorded = {
        int(row["version"]): str(row["name"])
        for row in conn.execute("SELECT version, name FROM schema_migrations")
    }
    present = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    v16_name = recorded.get(16)
    if v16_name is None:
        # Conflict tables with no version 16 are a draft only when the main
        # pending-write schema is not already installed. A normal legacy
        # database can rewind the ledger and still have both table sets.
        draft = [table for table in _DRAFT_V16_TABLES if table in present]
        if draft and not _like_tables_match(conn, present, {**_V16_COLUMNS, **_V17_COLUMNS}):
            raise RuntimeError(
                "Ambiguous unversioned draft layout: "
                f"{', '.join(draft)} exist, but schema version 16 is not recorded "
                "as pending_like_writes and the pending_like_writes tables are "
                "not already installed. Migration stopped before version 16 or 17 "
                "could adopt those tables. Existing rows were left in place. "
                "Reconcile this file manually; do not drop the tables or insert a "
                "schema_migrations row to force the upgrade."
            )
        return

    if v16_name != _V16_NAME:
        raise RuntimeError(
            "Incompatible schema version 16 is recorded as "
            f"{v16_name!r}. This build requires pending_like_writes before any "
            "later migration, including a database that already has version 17 "
            "from upgrading past the routine_like_conflicts draft. No tables or "
            "schema_migrations rows were changed. Restore a backup taken before "
            "that draft. Do not rename version 16 or drop routine_like_conflicts "
            "to force the upgrade."
        )

    missing = [
        table
        for table, columns in _V16_COLUMNS.items()
        if table not in present or _column_names(conn, table) != columns
    ]
    if missing:
        raise RuntimeError(
            "Schema version 16 is recorded as pending_like_writes but required "
            f"tables are missing or incomplete: {', '.join(missing)}. "
            "Migration stopped before any later version. Existing rows were left "
            "in place and the missing tables were not recreated. Restore them "
            "from backup before upgrading."
        )

    if 17 in recorded:
        return
    mismatched = [
        table
        for table, columns in _V17_COLUMNS.items()
        if table in present and _column_names(conn, table) != columns
    ]
    if mismatched:
        raise RuntimeError(
            "Ambiguous draft layout on legitimate version 16: "
            f"{', '.join(mismatched)} do not match migration 17 "
            "(routine_like_absences: snapshot_id, canonical_id; "
            "routine_like_conflicts: canonical_id, gain_snapshot_id). "
            "An interrupted install of that migration is continued only when "
            "those columns already match. Migration stopped without altering "
            "the tables. Reconcile them before upgrading."
        )


def apply_migrations(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """
    )
    conn.commit()
    # Stop before the loop so a draft version 16 cannot skip its replacement
    # or stamp version 17 onto tables the draft already created.
    _guard_v16_ledger(conn)
    applied = {int(row["version"]) for row in conn.execute("SELECT version FROM schema_migrations")}
    for version, name, sql in load_migrations():
        if version in applied:
            continue
        try:
            if version == 2:
                _migrate_playlist_item_occurrences(conn)
            elif version == 3:
                _migrate_single_running_audit(conn)
            elif version == 4:
                _migrate_phase2(conn)
            elif version == 5:
                _migrate_single_running_job(conn)
            elif version == 6:
                if "catalog_cooldown_until" not in _column_names(conn, "provider_accounts"):
                    conn.execute(
                        "ALTER TABLE provider_accounts ADD COLUMN catalog_cooldown_until TEXT"
                    )
            elif version in (8, 19):
                _migrate_playlist_sync_mode(conn)
            elif version == 10:
                if "latest_read_complete" not in _column_names(conn, "sync_snapshots"):
                    conn.execute(
                        "ALTER TABLE sync_snapshots ADD COLUMN latest_read_complete "
                        "INTEGER NOT NULL DEFAULT 1 CHECK (latest_read_complete IN (0, 1))"
                    )
                # Older builds kept the last good Apple payload even when a later
                # read was incomplete. Require one complete read before reusing it.
                conn.execute(
                    "UPDATE sync_snapshots SET latest_read_complete=0 "
                    "WHERE provider='apple' AND scope NOT LIKE 'live:%'"
                )
            elif version == 11:
                if "research_json" not in _column_names(conn, "review_queue"):
                    conn.execute("ALTER TABLE review_queue ADD COLUMN research_json TEXT")
            elif version == 21:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                _migrate_split_membership_guards(conn)
            elif version == 25:
                if "enabled" not in _column_names(conn, "concert_favorite_venues"):
                    conn.execute(
                        "ALTER TABLE concert_favorite_venues "
                        "ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))"
                    )
            elif version == 30:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                _migrate_concert_cities(conn)
            elif version == 35:
                _migrate_vibe_tags(conn)
            elif sql is not None:
                conn.executescript(sql)
                if version == 15:
                    from music_brain.ingest.snapshots import revoke_audited_likes

                    # Don't lose a schema 14 audit when the next one replaces it.
                    revoke_audited_likes(conn)
            else:
                raise RuntimeError(f"Migration {version} has no implementation.")
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                (version, name),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    apply_pragmas(conn)


def _migrate_concert_cities(conn: sqlite3.Connection) -> None:
    """Give each city its own area, listings and refresh watermarks.

    The first city takes over the area in concert_settings, whose matching
    columns are no longer read.
    """
    if _column_names(conn, "concert_cities"):
        return
    conn.execute(
        """
        CREATE TABLE concert_cities (
            city_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            radius_miles INTEGER NOT NULL DEFAULT 45,
            jambase_metro_id TEXT NOT NULL DEFAULT '',
            last_refresh_at TEXT,
            jambase_since TEXT,
            jambase_through TEXT,
            jambase_full_at TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO concert_cities (name,latitude,longitude,radius_miles,jambase_metro_id,
            last_refresh_at,jambase_since,jambase_through,jambase_full_at)
        SELECT location_name,
               latitude,longitude,radius_miles,jambase_metro_id,
               last_refresh_at,jambase_since,jambase_through,jambase_full_at
        FROM concert_settings
        """
    )
    conn.execute(
        """
        ALTER TABLE concert_feeds ADD COLUMN city_id INTEGER
            REFERENCES concert_cities(city_id) ON DELETE CASCADE
        """
    )
    conn.execute(
        """
        UPDATE concert_feeds SET city_id=(SELECT city_id FROM concert_cities)
        """
    )
    # The city being fetched while a run is in progress.
    conn.execute(
        """
        ALTER TABLE concert_runs ADD COLUMN city_id INTEGER
        """
    )
    # Nearby cities can list the same show, so the key includes the city.
    conn.execute(
        """
        CREATE TABLE concert_city_events (
            city_id INTEGER NOT NULL REFERENCES concert_cities(city_id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            source_event_id TEXT NOT NULL,
            feed_id INTEGER REFERENCES concert_feeds(feed_id) ON DELETE CASCADE,
            start_date TEXT NOT NULL,
            event_json TEXT NOT NULL,
            PRIMARY KEY(city_id, source, source_event_id)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO concert_city_events
        SELECT c.city_id,e.source,e.source_event_id,e.feed_id,e.start_date,e.event_json
        FROM concert_events e CROSS JOIN concert_cities c
        """
    )
    conn.execute(
        """
        DROP TABLE concert_events
        """
    )
    conn.execute(
        """
        ALTER TABLE concert_city_events RENAME TO concert_events
        """
    )
    conn.execute(
        """
        CREATE INDEX concert_dates ON concert_events(city_id, start_date)
        """
    )


def _migrate_split_membership_guards(conn: sqlite3.Connection) -> None:
    """Install split-guard tables and rebind trigger atomically within one transaction."""
    conn.execute("DROP TRIGGER IF EXISTS split_capture_insert")
    conn.execute("DROP TRIGGER IF EXISTS split_capture_update")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS split_guards (
            provider TEXT NOT NULL,
            canonical_id TEXT NOT NULL REFERENCES tracks(canonical_id) ON DELETE CASCADE,
            PRIMARY KEY (provider, canonical_id)
        )
        """
    )
    # Older split receipts do not say which bindings existed at capture.
    # Require new evidence for both surviving sides on upgrade.
    conn.execute(
        """
        WITH splits AS (
            SELECT canonical_id, json_extract(resolution_json,'$.new_canonical_id') AS detached
            FROM review_queue WHERE reason='binding_conflict' AND status='resolved'
              AND json_valid(resolution_json)
              AND json_extract(resolution_json,'$.action')='split_provider'
        ), affected(cid) AS (
            SELECT canonical_id FROM splits UNION SELECT detached FROM splits
        )
        INSERT OR IGNORE INTO split_guards(provider, canonical_id)
        SELECT p.provider, t.canonical_id FROM affected a
        JOIN tracks t ON t.canonical_id=a.cid CROSS JOIN provider_accounts p
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS split_checkpoints (
            binding_id INTEGER NOT NULL REFERENCES track_provider_map(id) ON DELETE CASCADE,
            snapshot_id INTEGER NOT NULL REFERENCES sync_snapshots(id) ON DELETE CASCADE,
            PRIMARY KEY (binding_id, snapshot_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_split_snapshot ON split_checkpoints(snapshot_id)"
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS split_rebind AFTER UPDATE OF
            canonical_id, provider, catalog_id, status ON track_provider_map
        WHEN OLD.canonical_id != NEW.canonical_id OR OLD.provider != NEW.provider
          OR OLD.catalog_id IS NOT NEW.catalog_id OR OLD.status != NEW.status
        BEGIN
            DELETE FROM split_checkpoints WHERE binding_id=OLD.id;
        END
        """
    )


def _migrate_playlist_item_occurrences(conn: sqlite3.Connection) -> None:
    """Allow repeated recordings and keep provider item ids per occurrence."""
    if _playlist_items_has_canonical_unique(conn):
        conn.execute("DROP TABLE IF EXISTS playlist_item_provider_map")
        _rebuild_playlist_items(conn)
    conn.execute(_PLAYLIST_ITEM_PROVIDER_MAP_SQL)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_playlist_items_playlist
            ON playlist_items (playlist_id, position)
        """
    )


def _migrate_phase2(conn: sqlite3.Connection) -> None:
    """Artwork, locked playlist modes, manual exclusions, and reconciliation settings.

    Safe to re-run: new columns are added only when missing, and the settings row
    is inserted with ``ON CONFLICT DO NOTHING``.
    """
    if "artwork_url" not in _column_names(conn, "tracks"):
        conn.execute("ALTER TABLE tracks ADD COLUMN artwork_url TEXT")
    if "sync_mode_locked" not in _column_names(conn, "playlists"):
        conn.execute(
            """
            ALTER TABLE playlists ADD COLUMN sync_mode_locked INTEGER NOT NULL DEFAULT 0
            CHECK (sync_mode_locked IN (0, 1))
            """
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_exclusions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider_a TEXT NOT NULL CHECK (provider_a IN ('spotify', 'apple', 'ytm')),
            catalog_id_a TEXT NOT NULL,
            provider_b TEXT NOT NULL CHECK (provider_b IN ('spotify', 'apple', 'ytm')),
            catalog_id_b TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (provider_a, catalog_id_a, provider_b, catalog_id_b)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            initial_drift_policy TEXT NOT NULL DEFAULT 'union' CHECK (
                initial_drift_policy IN ('union', 'prefer_spotify', 'prefer_apple', 'prefer_ytm')
            ),
            apple_likes_mapping TEXT NOT NULL DEFAULT 'favorites' CHECK (
                apple_likes_mapping IN ('favorites', 'library', 'both')
            ),
            max_deletes_per_run INTEGER NOT NULL DEFAULT 25,
            max_delete_ratio REAL NOT NULL DEFAULT 0.10,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """
    )
    conn.execute("INSERT INTO sync_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    if not table.replace("_", "").isalnum():
        raise ValueError(f"Unsafe table name: {table}")
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info('{table}')")}


def live_job_running(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sync_runs WHERE mode='live' AND status='running'").fetchone()
        is not None
    )


def fail_abandoned_runs(conn: sqlite3.Connection) -> None:
    """Fail every ``running`` job. Call only while holding the shared job lock."""
    conn.execute(
        """
        UPDATE sync_runs
        SET status = 'failed',
            finished_at = ?,
            error_message = CASE mode
                WHEN 'audit' THEN 'Audit interrupted by server restart.'
                WHEN 'dry_run' THEN 'Dry run interrupted by server restart.'
                WHEN 'live' THEN 'Live sync interrupted. Refresh remote state before retrying.'
                ELSE 'Job interrupted by server restart.'
            END
        WHERE status = 'running'
        """,
        (utcnow(),),
    )


def _migrate_single_running_job(conn: sqlite3.Connection) -> None:
    """One running job across audit and dry-run, plus exclusion review links."""
    conn.execute("DROP INDEX IF EXISTS idx_sync_runs_single_running")
    index_sql = """
        CREATE UNIQUE INDEX idx_sync_runs_single_running
        ON sync_runs(status) WHERE status = 'running'
    """
    try:
        conn.execute(index_sql)
    except sqlite3.IntegrityError:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = 'failed',
                error_message = 'Job interrupted by server restart.',
                finished_at = ?
            WHERE status = 'running'
            """,
            (utcnow(),),
        )
        conn.execute(index_sql)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_exclusion_reviews (
            exclusion_id INTEGER NOT NULL REFERENCES manual_exclusions (id) ON DELETE CASCADE,
            review_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (exclusion_id, review_id)
        )
        """
    )
    _backfill_exclusion_reviews(conn)
    _backfill_catalog_lookup_origins(conn)


def _backfill_exclusion_reviews(conn: sqlite3.Connection) -> None:
    """Link existing resolved keep-separate reviews to their exclusion rows."""
    now = utcnow()
    rows = conn.execute(
        """
        SELECT review_id, resolution_json, resolved_at
        FROM review_queue
        WHERE status = 'resolved' AND resolution_json IS NOT NULL
        """
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["resolution_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or payload.get("action") != "keep_separate":
            continue
        pairs = payload.get("excluded_pairs")
        if not isinstance(pairs, list):
            continue
        created = str(row["resolved_at"] or now)
        for item in pairs:
            if not isinstance(item, dict):
                continue
            pa = item.get("provider_a")
            ca = item.get("catalog_id_a")
            pb = item.get("provider_b")
            cb = item.get("catalog_id_b")
            if not all(isinstance(v, str) and v for v in (pa, ca, pb, cb)):
                continue
            left, right = sorted([(pa, ca), (pb, cb)])
            found = conn.execute(
                """
                SELECT id FROM manual_exclusions
                WHERE provider_a = ? AND catalog_id_a = ?
                  AND provider_b = ? AND catalog_id_b = ?
                """,
                (left[0], left[1], right[0], right[1]),
            ).fetchone()
            if found is not None:
                conn.execute(
                    """
                    INSERT INTO manual_exclusion_reviews (exclusion_id, review_id, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (exclusion_id, review_id) DO NOTHING
                    """,
                    (int(found["id"]), str(row["review_id"]), created),
                )


def _backfill_catalog_lookup_origins(conn: sqlite3.Connection) -> None:
    """Tag legacy catalog-lookup maps and pending reviews with origin='catalog_lookup'."""
    map_rows = conn.execute(
        """
        SELECT id, raw_json FROM track_provider_map
        WHERE library_item_id IS NULL AND status IN ('unavailable', 'needs_review')
        """
    ).fetchall()
    for row in map_rows:
        try:
            payload = json.loads(row["raw_json"]) if row["raw_json"] else {}
        except (TypeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("origin") != "catalog_lookup":
            payload["origin"] = "catalog_lookup"
            conn.execute(
                "UPDATE track_provider_map SET raw_json = ? WHERE id = ?",
                (json.dumps(payload, sort_keys=True), row["id"]),
            )
    rev_rows = conn.execute(
        """
        SELECT rq.review_id, rq.source_track_json
        FROM review_queue AS rq
        WHERE rq.status = 'pending'
          AND rq.canonical_id IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM track_provider_map AS tpm
              WHERE tpm.canonical_id = rq.canonical_id
                AND tpm.provider = rq.target_provider
                AND tpm.library_item_id IS NULL
                AND tpm.status = 'needs_review'
          )
        """
    ).fetchall()
    for row in rev_rows:
        try:
            source = json.loads(row["source_track_json"]) if row["source_track_json"] else {}
        except (TypeError, json.JSONDecodeError):
            source = {}
        if isinstance(source, dict) and source.get("origin") != "catalog_lookup":
            source["origin"] = "catalog_lookup"
            conn.execute(
                "UPDATE review_queue SET source_track_json = ? WHERE review_id = ?",
                (json.dumps(source, sort_keys=True), row["review_id"]),
            )


def _migrate_single_running_audit(conn: sqlite3.Connection) -> None:
    """One running audit per mode. Clear duplicates left by older builds first."""
    try:
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_runs_single_running
            ON sync_runs(mode) WHERE status = 'running'
            """
        )
    except sqlite3.IntegrityError:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = 'failed',
                error_message = 'Audit interrupted by server restart.',
                finished_at = ?
            WHERE status = 'running'
            """,
            (utcnow(),),
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_runs_single_running
            ON sync_runs(mode) WHERE status = 'running'
            """
        )


def _playlist_items_has_canonical_unique(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'playlist_items'"
    ).fetchone()
    if row is not None and row["sql"]:
        folded = " ".join(str(row["sql"]).lower().split())
        if "unique (playlist_id, canonical_id)" in folded:
            return True
        if "unique(playlist_id, canonical_id)" in folded:
            return True
    for index in conn.execute("PRAGMA index_list('playlist_items')"):
        if not index["unique"]:
            continue
        name = str(index["name"])
        if not name.replace("_", "").isalnum():
            continue
        columns = [str(info["name"]) for info in conn.execute(f"PRAGMA index_info('{name}')")]
        if columns == ["playlist_id", "canonical_id"]:
            return True
    return False


def _rebuild_playlist_items(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS playlist_items__new")
    conn.execute(_PLAYLIST_ITEMS_SQL)
    conn.execute(
        """
        INSERT INTO playlist_items__new (
            id, playlist_id, canonical_id, position, added_at,
            updated_at, deleted_at, provider_item_meta_json
        )
        SELECT id, playlist_id, canonical_id, position, added_at,
               updated_at, deleted_at, provider_item_meta_json
        FROM playlist_items
        """
    )
    conn.execute("DROP TABLE playlist_items")
    conn.execute("ALTER TABLE playlist_items__new RENAME TO playlist_items")


def seed_provider_accounts(conn: sqlite3.Connection) -> None:
    for provider in PROVIDERS:
        conn.execute(
            "INSERT INTO provider_accounts (provider) VALUES (?) ON CONFLICT (provider) DO NOTHING",
            (provider,),
        )
    conn.commit()


def init_db(db_path: Path) -> Database:
    database = Database(db_path)
    with database.connect() as conn:
        apply_pragmas(conn)
        apply_migrations(conn)
        seed_provider_accounts(conn)
    return database


def _migrate_vibe_tags(conn: sqlite3.Connection) -> None:
    """A tag goes on top of a vibe, and a vibe can be for songs in one language.

    tags_json has the tags that a song joins whatever its card says. It is empty again once a
    sync has gone through.
    """
    for table, column, kind in (
        ("vibes", "tag", "INTEGER NOT NULL DEFAULT 0 CHECK (tag IN (0, 1))"),
        ("vibes", "language", "TEXT"),
        ("sorted_likes", "tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("sorted_likes", "language", "TEXT"),
    ):
        if column not in _column_names(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")


def _migrate_playlist_sync_mode(conn: sqlite3.Connection) -> None:
    """Replace either legacy CHECK without cascading deletes to playlist children.

    Both migrations use the current table definition, so an upgrade from the
    old read_only mode needs only one rebuild. No playlist opts in by migration.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'playlists'"
    ).fetchone()
    if row is None:
        return
    ddl = str(row["sql"] or "").lower()
    if "from_ytm" in ddl and "read_only" not in ddl:
        return

    has_locked = "sync_mode_locked" in _column_names(conn, "playlists")
    locked_expr = "sync_mode_locked" if has_locked else "0"
    if conn.in_transaction:
        conn.commit()
    previous_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TABLE IF EXISTS playlists__new")
            conn.execute(_PLAYLISTS_SQL)
            conn.execute(
                f"""
                INSERT INTO playlists__new (
                    playlist_id, name, description, sync_mode,
                    created_at, updated_at, deleted_at, sync_mode_locked
                )
                SELECT
                    playlist_id,
                    name,
                    description,
                    CASE WHEN sync_mode = 'read_only' THEN 'ignored' ELSE sync_mode END,
                    created_at,
                    updated_at,
                    deleted_at,
                    {locked_expr}
                FROM playlists
                """
            )
            conn.execute("DROP TABLE playlists")
            conn.execute("ALTER TABLE playlists__new RENAME TO playlists")
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    "Foreign key check failed while migrating playlists: "
                    f"{len(violations)} violations"
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = previous_isolation
        conn.execute("PRAGMA foreign_keys = ON")


def update_provider_account(conn: sqlite3.Connection, provider: str, **fields: object) -> None:
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown provider: {provider}")
    unknown = set(fields) - _ACCOUNT_FIELDS
    if unknown:
        raise ValueError(f"Unknown provider account fields: {sorted(unknown)}")
    payload = dict(fields)
    payload["updated_at"] = utcnow()
    assignments = ", ".join(f"{column} = ?" for column in payload)
    conn.execute(
        f"UPDATE provider_accounts SET {assignments} WHERE provider = ?",
        (*payload.values(), provider),
    )
    conn.commit()


def mark_snapshot_incomplete(conn: sqlite3.Connection, provider: str, scope: str) -> None:
    # A never-observed scope already has no usable snapshot.
    conn.execute(
        "UPDATE sync_snapshots SET latest_read_complete=0 "
        "WHERE provider=? AND scope=? AND latest_read_complete",
        (provider, scope),
    )


def read_catalog_cooldowns(conn: sqlite3.Connection) -> dict[str, str | None]:
    return dict(conn.execute("SELECT provider, catalog_cooldown_until FROM provider_accounts"))


def cooldown_deadline(retry_after: float | None) -> str:
    """Return a UTC hold for the provider's delay, with a fallback for invalid headers."""
    if (
        not isinstance(retry_after, int | float)
        or isinstance(retry_after, bool)
        or (isinstance(retry_after, float) and not math.isfinite(retry_after))
        or retry_after <= 0
    ):
        retry_after = 900
    now = datetime.now(UTC)
    try:
        until = now + timedelta(seconds=retry_after)
    except OverflowError:
        # An invalid delay must not hold the account indefinitely.
        until = now + timedelta(days=1)
    return until.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def set_catalog_cooldown(conn: sqlite3.Connection, provider: str, until_iso: str | None) -> None:
    """Extend a hold atomically. A cleanup request can only clear expired holds."""
    conn.execute(
        """
        UPDATE provider_accounts SET catalog_cooldown_until = :until, updated_at = :now
        WHERE provider = :provider AND (
            julianday(catalog_cooldown_until) IS NULL
            OR julianday(catalog_cooldown_until) < julianday(coalesce(:until, :now))
        )
        """,
        {"until": until_iso, "now": utcnow(), "provider": provider},
    )


def reset_provider_account(conn: sqlite3.Connection, provider: str) -> None:
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown provider: {provider}")
    conn.execute(
        """
        UPDATE provider_accounts
        SET account_label = NULL,
            storefront = NULL,
            auth_status = 'unconfigured',
            last_verified_at = NULL,
            last_error = NULL,
            catalog_cooldown_until = NULL,
            updated_at = ?
        WHERE provider = ?
        """,
        (utcnow(), provider),
    )
    conn.commit()


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0])

    # Linked releases are one song.
    songs = (
        "SELECT COUNT(DISTINCT COALESCE(g.group_id, x.canonical_id)) FROM {} AS x "
        "LEFT JOIN recording_group_members AS g USING (canonical_id)"
    )
    return {
        "tracks": count(songs.format("tracks")),
        "likes": count(songs.format("likes") + " WHERE x.is_liked = 1 AND x.deleted_at IS NULL"),
        "playlists": count("SELECT COUNT(*) FROM playlists WHERE deleted_at IS NULL"),
        "pending_reviews": count("SELECT COUNT(*) FROM review_queue WHERE status = 'pending'"),
        "sync_runs": count("SELECT COUNT(*) FROM sync_runs"),
    }


def list_provider_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT *
            FROM provider_accounts
            ORDER BY CASE provider
                WHEN 'spotify' THEN 1
                WHEN 'apple' THEN 2
                WHEN 'ytm' THEN 3
                ELSE 4
            END
            """
        )
    )


def list_sync_runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, object]]:
    rows = conn.execute(
        """
        SELECT run_id, mode, status, started_at, finished_at,
               backup_path, summary_json, error_message
        FROM sync_runs
        ORDER BY rowid DESC
        LIMIT ?
        """,
        (limit,),
    )
    results: list[dict[str, object]] = []
    for row in rows:
        summary: object = None
        if row["summary_json"]:
            try:
                summary = json.loads(row["summary_json"])
            except json.JSONDecodeError:
                summary = None
        results.append(
            {
                "run_id": row["run_id"],
                "mode": row["mode"],
                "status": row["status"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "backup_path": row["backup_path"],
                "summary_json": summary,
                "error_message": row["error_message"],
            }
        )
    return results
