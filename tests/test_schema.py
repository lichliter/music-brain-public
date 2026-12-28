"""Canonical schema, migration idempotency, and SQLite safety pragmas."""

import sqlite3
from pathlib import Path

import pytest

from music_brain.db import apply_migrations, init_db, set_catalog_cooldown

TABLES = {
    "apple_isrc_misses": ["storefront", "isrc", "checked_at"],
    "split_guards": ["provider", "canonical_id"],
    "split_checkpoints": ["binding_id", "snapshot_id"],
    "routine_backups": ["backup_id", "created_at"],
    "routine_like_absences": ["snapshot_id", "canonical_id"],
    "routine_like_conflicts": ["canonical_id", "gain_snapshot_id"],
    "routine_observed_work": ["canonical_id", "source_provider", "source_scope", "observed_at"],
    "contradicted_like_receipts": ["snapshot_id", "canonical_id", "observed_absent"],
    "pending_like_writes": [
        "canonical_id",
        "provider",
        "scope",
        "action",
        "catalog_id",
        "library_item_id",
        "run_id",
    ],
    "pending_like_aliases": ["canonical_id", "alias_id"],
    "pending_like_catalogs": ["canonical_id", "catalog_hash"],
    "pending_playlist_writes": ["provider", "scope", "remote_id", "entries_json"],
    "tracks": [
        "canonical_id",
        "isrc",
        "norm_artist",
        "norm_title",
        "norm_album",
        "display_artist",
        "display_title",
        "display_album",
        "duration_ms",
        "source_type",
        "local_file_path",
        "created_at",
        "updated_at",
        "artwork_url",
    ],
    "track_provider_map": [
        "id",
        "canonical_id",
        "provider",
        "catalog_id",
        "library_item_id",
        "match_tier",
        "match_confidence",
        "status",
        "raw_json",
        "updated_at",
    ],
    "likes": ["canonical_id", "is_liked", "liked_at", "updated_at", "deleted_at"],
    "playlists": [
        "playlist_id",
        "name",
        "description",
        "sync_mode",
        "created_at",
        "updated_at",
        "deleted_at",
        "sync_mode_locked",
    ],
    "playlist_provider_map": [
        "id",
        "playlist_id",
        "provider",
        "provider_playlist_id",
        "is_owner",
        "is_collaborative",
        "snapshot_id",
        "updated_at",
    ],
    "playlist_items": [
        "id",
        "playlist_id",
        "canonical_id",
        "position",
        "added_at",
        "updated_at",
        "deleted_at",
        "provider_item_meta_json",
    ],
    "playlist_item_provider_map": [
        "id",
        "playlist_item_id",
        "provider",
        "provider_item_id",
        "updated_at",
    ],
    "sync_snapshots": [
        "id",
        "provider",
        "scope",
        "snapshot_hash",
        "snapshot_json",
        "captured_at",
        "latest_read_complete",
    ],
    "review_queue": [
        "review_id",
        "source_provider",
        "target_provider",
        "canonical_id",
        "source_track_json",
        "candidates_json",
        "reason",
        "status",
        "resolution_json",
        "created_at",
        "resolved_at",
        "research_json",
    ],
    "sync_runs": [
        "run_id",
        "mode",
        "status",
        "started_at",
        "finished_at",
        "backup_path",
        "summary_json",
        "error_message",
    ],
    "provider_accounts": [
        "provider",
        "account_label",
        "storefront",
        "apple_likes_mapping",
        "auth_status",
        "last_verified_at",
        "last_error",
        "updated_at",
        "catalog_cooldown_until",
    ],
    "manual_exclusions": [
        "id",
        "provider_a",
        "catalog_id_a",
        "provider_b",
        "catalog_id_b",
        "created_at",
    ],
    "manual_exclusion_reviews": ["exclusion_id", "review_id", "created_at"],
    "sync_settings": [
        "id",
        "initial_drift_policy",
        "apple_likes_mapping",
        "max_deletes_per_run",
        "max_delete_ratio",
        "updated_at",
    ],
    "recording_events": [
        "event_id",
        "recorded_at",
        "canonical_id",
        "artist",
        "title",
        "album",
        "provider",
        "scope",
        "playlist_id",
        "playlist_name",
        "kind",
        "action",
        "reason",
        "hold_origin",
        "caused_by_provider",
        "caused_by_scope",
        "run_id",
        "run_mode",
    ],
    "recording_event_keys": ["event_id", "provider", "catalog_id"],
}


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def test_pragmas_columns_and_seed(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    with db.connect() as conn:
        _assert_pragmas_columns_and_seed(conn)


def _assert_pragmas_columns_and_seed(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    for table, columns in TABLES.items():
        assert _columns(conn, table) == columns
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {
        "idx_tracks_display_order",
        "idx_tracks_isrc",
        "idx_tracks_norm_artist_title",
        "idx_tpm_provider_catalog",
        "idx_tpm_provider_library",
        "idx_sync_runs_single_running",
    } <= names
    rows = conn.execute("SELECT provider FROM provider_accounts ORDER BY provider")
    providers = [row[0] for row in rows]
    assert providers == ["apple", "spotify", "ytm"]
    apple = conn.execute(
        "SELECT auth_status, apple_likes_mapping FROM provider_accounts WHERE provider = 'apple'"
    ).fetchone()
    assert apple["auth_status"] == "unconfigured"
    assert apple["apple_likes_mapping"] == "undecided"
    conn.execute("INSERT INTO tracks (canonical_id) VALUES ('c1')")
    row = conn.execute("SELECT source_type, norm_title, created_at FROM tracks").fetchone()
    assert row["source_type"] == "catalog"
    assert row["norm_title"] == ""
    assert row["created_at"]


def test_init_is_idempotent_and_preserves_accounts(tmp_path: Path) -> None:
    path = tmp_path / "music_brain.db"
    first = init_db(path)
    with first.transaction() as conn:
        conn.execute(
            "UPDATE provider_accounts SET auth_status = 'connected' WHERE provider = 'spotify'"
        )
    second = init_db(path)
    with second.connect() as conn:
        status = conn.execute(
            "SELECT auth_status FROM provider_accounts WHERE provider = 'spotify'"
        ).fetchone()
        assert status["auth_status"] == "connected"
        assert conn.execute("SELECT COUNT(*) FROM provider_accounts").fetchone()[0] == 3
        versions = [
            row["version"]
            for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        assert versions == list(range(1, 36))
        recorded = {
            int(row["version"]): str(row["name"])
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version IN (16, 17, 19)"
            )
        }
        assert recorded == {
            16: "pending_like_writes",
            17: "routine_like_conflicts",
            19: "playlist_from_ytm",
        }
        assert conn.execute("SELECT COUNT(*) FROM sync_settings").fetchone()[0] == 1


def test_like_receipt_upgrade_and_checkpoint_rollback(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with init_db(path).transaction() as conn:
        conn.execute("DROP TRIGGER replace_like_receipts")
        conn.execute("DROP TABLE contradicted_like_receipts")
        conn.execute("DELETE FROM schema_migrations WHERE version=15")
        conn.execute(
            "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
            "VALUES('ytm','live:likes','before','[]')"
        )
    with init_db(path).connect() as conn:
        conn.execute(
            "INSERT INTO contradicted_like_receipts SELECT id,'0',1 FROM sync_snapshots "
            "WHERE snapshot_hash='before'"
        )
        conn.commit()
        conn.execute("UPDATE sync_snapshots SET snapshot_hash='after'")
        assert not conn.execute("SELECT 1 FROM contradicted_like_receipts").fetchone()
        conn.rollback()
        assert conn.execute("SELECT 1 FROM contradicted_like_receipts").fetchone()
        conn.execute("DELETE FROM sync_snapshots")
        assert not conn.execute("SELECT 1 FROM contradicted_like_receipts").fetchone()


@pytest.mark.parametrize("version", [15, 16])
def test_upgrade_preserves_only_observed_absences_until_checkpoint_replacement(tmp_path, version):
    path = tmp_path / f"v{version}.db"
    with init_db(path).transaction() as conn:
        conn.execute("DROP TRIGGER replace_routine_like_absences")
        conn.execute("DROP TABLE routine_like_absences")
        conn.execute("DROP TABLE routine_like_conflicts")
        conn.execute("DELETE FROM schema_migrations WHERE version>?", (version,))
        if version == 15:
            for table in ("pending_like_catalogs", "pending_like_aliases", "pending_like_writes"):
                conn.execute(f"DROP TABLE {table}")
        else:
            conn.execute(
                "INSERT INTO pending_like_writes VALUES "
                "('x','spotify','likes','remove','spotify-x',NULL,'interrupted')"
            )
        conn.execute(
            "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
            "VALUES('spotify','live:likes','old','[]')"
        )
        conn.executemany(
            "INSERT INTO contradicted_like_receipts SELECT id,?,? FROM sync_snapshots",
            [("absent", 1), ("disputed", 0)],
        )
    with init_db(path).transaction() as conn:
        recorded = {
            int(row["version"]): str(row["name"])
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version IN (16, 17)"
            )
        }
        assert recorded == {16: "pending_like_writes", 17: "routine_like_conflicts"}
        pending = conn.execute("SELECT run_id FROM pending_like_writes").fetchall()
        assert [row[0] for row in pending] == (["interrupted"] if version == 16 else [])
        assert [r[0] for r in conn.execute("SELECT canonical_id FROM routine_like_absences")] == [
            "absent"
        ]
        assert not conn.execute("SELECT 1 FROM routine_like_conflicts").fetchone()
        conn.execute("INSERT INTO tracks(canonical_id) VALUES ('returned')")
        conn.execute("INSERT INTO routine_like_conflicts SELECT 'returned', id FROM sync_snapshots")
        conn.execute("UPDATE sync_snapshots SET captured_at='new'")
        assert not conn.execute("SELECT 1 FROM routine_like_absences").fetchone()
        assert (
            conn.execute("SELECT gain_snapshot_id FROM routine_like_conflicts").fetchone()[0]
            is None
        )


def _migration_ledger(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    return [
        (int(row["version"]), str(row["name"]), str(row["applied_at"]))
        for row in conn.execute(
            "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
        )
    ]


def _table_names(conn: sqlite3.Connection) -> list[str]:
    return sorted(
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    )


def _rows(conn: sqlite3.Connection, sql: str) -> list[tuple[object, ...]]:
    return [tuple(row) for row in conn.execute(sql)]


def _drop_pending_like_tables(conn: sqlite3.Connection) -> None:
    for table in ("pending_like_catalogs", "pending_like_aliases", "pending_like_writes"):
        conn.execute(f"DROP TABLE {table}")


@pytest.mark.parametrize("already_upgraded", [False, True])
def test_incompatible_v16_name_leaves_ledger_and_rows_unchanged(
    tmp_path: Path, already_upgraded: bool
) -> None:
    path = tmp_path / "draft-v16.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute(
            "UPDATE schema_migrations SET name = 'routine_like_conflicts' WHERE version = 16"
        )
        if not already_upgraded:
            conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        _drop_pending_like_tables(conn)
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('draft-track')")
        conn.execute("INSERT INTO likes (canonical_id, is_liked) VALUES ('draft-track', 1)")
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id) "
            "VALUES ('draft-track', NULL)"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        before_tables = _table_names(conn)
        before_conflicts = _rows(
            conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts"
        )
        before_likes = _rows(conn, "SELECT canonical_id, is_liked FROM likes")
        with pytest.raises(RuntimeError, match="Incompatible schema version 16"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _table_names(conn) == before_tables
        assert (
            _rows(conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts")
            == before_conflicts
        )
        assert _rows(conn, "SELECT canonical_id, is_liked FROM likes") == before_likes
        assert "pending_like_writes" not in before_tables
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        names = {version: name for version, name, _applied_at in before_ledger}
        assert names[16] == "routine_like_conflicts"
        assert (17 in names) is already_upgraded


def test_recorded_v16_missing_pending_tables_does_not_continue(tmp_path: Path) -> None:
    path = tmp_path / "missing-v16.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        _drop_pending_like_tables(conn)
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('kept-track')")
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id) "
            "VALUES ('kept-track', NULL)"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        before_tables = _table_names(conn)
        before_conflicts = _rows(
            conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts"
        )
        with pytest.raises(RuntimeError, match="required tables are missing or incomplete"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _table_names(conn) == before_tables
        assert (
            _rows(conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts")
            == before_conflicts
        )
        assert [name for _version, name, _applied in before_ledger].count(
            "routine_like_conflicts"
        ) == 0
        assert all(
            table not in before_tables
            for table in (
                "pending_like_writes",
                "pending_like_aliases",
                "pending_like_catalogs",
            )
        )


def test_recorded_v16_incomplete_pending_table_is_not_rebuilt(tmp_path: Path) -> None:
    path = tmp_path / "incomplete-v16.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        conn.execute("DROP TABLE pending_like_catalogs")
        conn.execute("CREATE TABLE pending_like_catalogs (canonical_id TEXT)")
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('kept','spotify','likes','add','spotify-kept',NULL,'kept-run')"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        with pytest.raises(RuntimeError, match="pending_like_catalogs"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _columns(conn, "pending_like_catalogs") == ["canonical_id"]
        assert _rows(conn, "SELECT run_id FROM pending_like_writes") == [("kept-run",)]
        assert 17 not in {version for version, _name, _applied in before_ledger}


def test_unversioned_draft_tables_are_not_adopted(tmp_path: Path) -> None:
    path = tmp_path / "unversioned-draft.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version >= 16")
        _drop_pending_like_tables(conn)
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('draft-track')")
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id) "
            "VALUES ('draft-track', NULL)"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        before_tables = _table_names(conn)
        before_conflicts = _rows(
            conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts"
        )
        with pytest.raises(RuntimeError, match="Ambiguous unversioned draft layout"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _table_names(conn) == before_tables
        assert (
            _rows(conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts")
            == before_conflicts
        )
        assert all(version < 16 for version, _name, _applied in before_ledger)
        assert "pending_like_writes" not in before_tables


def test_rewound_ledger_with_installed_like_tables_still_upgrades(tmp_path: Path) -> None:
    path = tmp_path / "rewound.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version >= 8")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('kept-track')")
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('kept-track','spotify','likes','add','spotify-kept',NULL,'kept-run')"
        )
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id) "
            "VALUES ('kept-track', NULL)"
        )
    init_db(path)
    with database.connect() as conn:
        recorded = {
            int(row["version"]): str(row["name"])
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version IN (16, 17)"
            )
        }
        assert recorded == {16: "pending_like_writes", 17: "routine_like_conflicts"}
        assert _rows(conn, "SELECT run_id FROM pending_like_writes") == [("kept-run",)]
        assert _rows(conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts") == [
            ("kept-track", None)
        ]


def test_unversioned_mixed_shape_is_not_relabeled(tmp_path: Path) -> None:
    path = tmp_path / "mixed-draft.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version >= 16")
        conn.execute("DROP TABLE routine_like_conflicts")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('draft-track')")
        conn.execute(
            """
            CREATE TABLE routine_like_conflicts (
                canonical_id TEXT PRIMARY KEY,
                note TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, note) VALUES ('draft-track', 'keep')"
        )
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('draft-track','spotify','likes','add','spotify-1',NULL,'draft-run')"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        before_notes = _rows(conn, "SELECT canonical_id, note FROM routine_like_conflicts")
        with pytest.raises(RuntimeError, match="Ambiguous unversioned draft layout"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _rows(conn, "SELECT canonical_id, note FROM routine_like_conflicts") == before_notes
        assert _rows(conn, "SELECT run_id FROM pending_like_writes") == [("draft-run",)]
        assert all(version < 16 for version, _name, _applied in before_ledger)


def test_mismatched_routine_tables_on_legitimate_v16_are_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "mismatched-v17.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        conn.execute("DROP TABLE routine_like_conflicts")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('draft-track')")
        conn.execute(
            """
            CREATE TABLE routine_like_conflicts (
                canonical_id TEXT PRIMARY KEY,
                note TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, note) "
            "VALUES ('draft-track', 'keep-me')"
        )
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('draft-track','spotify','likes','remove','spotify-1',NULL,'still-pending')"
        )
    with database.connect() as conn:
        before_ledger = _migration_ledger(conn)
        before_tables = _table_names(conn)
        before_notes = _rows(conn, "SELECT canonical_id, note FROM routine_like_conflicts")
        with pytest.raises(RuntimeError, match="Ambiguous draft layout on legitimate version 16"):
            apply_migrations(conn)
        assert _migration_ledger(conn) == before_ledger
        assert _table_names(conn) == before_tables
        assert _rows(conn, "SELECT canonical_id, note FROM routine_like_conflicts") == before_notes
        assert _rows(conn, "SELECT run_id FROM pending_like_writes") == [("still-pending",)]
        assert 17 not in {version for version, _name, _applied in before_ledger}


def test_interrupted_migration_17_on_legitimate_v16_completes(tmp_path: Path) -> None:
    path = tmp_path / "interrupted-v17.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('kept-track')")
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('kept-track','spotify','likes','add','spotify-kept',NULL,'kept-run')"
        )
        conn.execute(
            "INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id) "
            "VALUES ('kept-track', NULL)"
        )
        conn.execute(
            "INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json) "
            "VALUES ('spotify', 'live:likes', 'partial', '[]')"
        )
        conn.execute(
            "INSERT INTO routine_like_absences (snapshot_id, canonical_id) "
            "SELECT id, 'kept-absence' FROM sync_snapshots WHERE snapshot_hash = 'partial'"
        )
        v16_applied_at = conn.execute(
            "SELECT applied_at FROM schema_migrations WHERE version = 16"
        ).fetchone()[0]
    init_db(path)
    with database.connect() as conn:
        recorded = {
            int(row["version"]): str(row["name"])
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version IN (16, 17)"
            )
        }
        assert recorded == {16: "pending_like_writes", 17: "routine_like_conflicts"}
        assert (
            conn.execute("SELECT applied_at FROM schema_migrations WHERE version = 16").fetchone()[
                0
            ]
            == v16_applied_at
        )
        assert _rows(conn, "SELECT run_id FROM pending_like_writes") == [("kept-run",)]
        assert _rows(conn, "SELECT canonical_id, gain_snapshot_id FROM routine_like_conflicts") == [
            ("kept-track", None)
        ]
        assert _rows(conn, "SELECT canonical_id FROM routine_like_absences") == [("kept-absence",)]


def test_partial_migration_17_without_conflict_table_still_finishes(tmp_path: Path) -> None:
    path = tmp_path / "partial-v17.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 17")
        conn.execute("DROP TRIGGER replace_routine_like_absences")
        conn.execute("DROP TABLE routine_like_conflicts")
        conn.execute(
            "INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json) "
            "VALUES ('apple', 'live:apple_library', 'half', '[]')"
        )
        conn.execute(
            "INSERT INTO routine_like_absences (snapshot_id, canonical_id) "
            "SELECT id, 'half-absence' FROM sync_snapshots WHERE snapshot_hash = 'half'"
        )
    init_db(path)
    with database.connect() as conn:
        assert _rows(conn, "SELECT canonical_id FROM routine_like_absences") == [("half-absence",)]
        assert _columns(conn, "routine_like_conflicts") == ["canonical_id", "gain_snapshot_id"]
        trigger = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'replace_routine_like_absences'"
        ).fetchone()
        assert trigger is not None
        assert (
            conn.execute("SELECT name FROM schema_migrations WHERE version = 17").fetchone()[0]
            == "routine_like_conflicts"
        )


def test_interrupted_v16_without_routine_tables_still_upgrades(tmp_path: Path) -> None:
    path = tmp_path / "interrupted-v16.db"
    database = init_db(path)
    with database.transaction() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version >= 16")
        conn.execute("DROP TRIGGER IF EXISTS replace_routine_like_absences")
        conn.execute("DROP TABLE routine_like_conflicts")
        conn.execute("DROP TABLE routine_like_absences")
        conn.execute("DROP TABLE pending_like_catalogs")
        conn.execute("DROP TABLE pending_like_aliases")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('kept-track')")
        conn.execute(
            "INSERT INTO pending_like_writes VALUES "
            "('kept-track','ytm','likes','remove','ytm-kept','lib-kept','kept-run')"
        )
    init_db(path)
    with database.connect() as conn:
        recorded = {
            int(row["version"]): str(row["name"])
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version IN (16, 17)"
            )
        }
        assert recorded == {16: "pending_like_writes", 17: "routine_like_conflicts"}
        assert _rows(
            conn,
            "SELECT provider, action, library_item_id, run_id FROM pending_like_writes",
        ) == [("ytm", "remove", "lib-kept", "kept-run")]
        assert _columns(conn, "pending_like_aliases") == ["canonical_id", "alias_id"]
        assert _columns(conn, "pending_like_catalogs") == ["canonical_id", "catalog_hash"]
        assert not conn.execute("SELECT 1 FROM routine_like_conflicts").fetchone()


def test_cooldown_preserves_later_instants_across_timestamp_formats(tmp_path: Path) -> None:
    with init_db(tmp_path / "cooldowns.db").transaction() as conn:

        def deadline():
            return conn.execute(
                "SELECT catalog_cooldown_until FROM provider_accounts WHERE provider='apple'"
            ).fetchone()[0]

        later = "2099-01-02T03:00:00-08:00"
        set_catalog_cooldown(conn, "apple", later)
        set_catalog_cooldown(conn, "apple", "2099-01-02T10:00:00Z")
        set_catalog_cooldown(conn, "apple", None)
        assert deadline() == later
        set_catalog_cooldown(conn, "apple", "2099-01-02T12:00:00Z")
        assert deadline() == "2099-01-02T12:00:00Z"


def test_legacy_apple_observations_require_refresh_and_keep_receipts(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with init_db(path).transaction() as conn:
        conn.execute("ALTER TABLE sync_snapshots DROP COLUMN latest_read_complete")
        conn.execute("DELETE FROM schema_migrations WHERE version=10")
        conn.executemany(
            "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
            "VALUES(?,?,'original-hash','[]')",
            [("apple", "playlist:jazz"), ("apple", "live:playlist:jazz"), ("spotify", "likes")],
        )
    with init_db(path).connect() as conn:
        rows = conn.execute(
            "SELECT provider,scope,snapshot_hash,snapshot_json,latest_read_complete "
            "FROM sync_snapshots ORDER BY provider, scope"
        )
        assert [tuple(row) for row in rows] == [
            ("apple", "live:playlist:jazz", "original-hash", "[]", 1),
            ("apple", "playlist:jazz", "original-hash", "[]", 0),
            ("spotify", "likes", "original-hash", "[]", 1),
        ]


def test_legacy_read_only_playlists_become_ignored_on_init(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    database = init_db(path)
    # Simulate an existing v7 database with the legacy 3-mode CHECK constraint,
    # locked read_only row, and child rows referencing playlists.
    with database.connect() as conn:
        conn.isolation_level = None
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE playlists")
        conn.execute(
            """
            CREATE TABLE playlists (
                playlist_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                sync_mode TEXT NOT NULL DEFAULT 'two_way' CHECK (
                    sync_mode IN ('two_way', 'read_only', 'ignored')
                ),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                deleted_at TEXT,
                sync_mode_locked INTEGER NOT NULL DEFAULT 0 CHECK (sync_mode_locked IN (0, 1))
            )
            """
        )
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            INSERT INTO tracks (canonical_id, display_artist, display_title, display_album)
            VALUES ('t1', 'Artist', 'Song', 'Album')
            """
        )
        conn.executemany(
            "INSERT INTO playlists (playlist_id, name, sync_mode, sync_mode_locked) "
            "VALUES (?, ?, ?, ?)",
            [
                ("followed", "Followed", "read_only", 0),
                ("locked_ro", "Locked RO", "read_only", 1),
                ("owned", "Mine", "two_way", 0),
            ],
        )
        conn.execute(
            """
            INSERT INTO playlist_provider_map
                (playlist_id, provider, provider_playlist_id, is_owner)
            VALUES ('locked_ro', 'spotify', 'sp-pl-1', 0)
            """
        )
        conn.execute(
            """
            INSERT INTO playlist_items (playlist_id, canonical_id, position)
            VALUES ('locked_ro', 't1', 0)
            """
        )
        conn.execute("DELETE FROM schema_migrations WHERE version >= 8")

    migrated_db = init_db(path)
    with migrated_db.connect() as migrated:
        rows = {
            row["playlist_id"]: (row["sync_mode"], row["sync_mode_locked"])
            for row in migrated.execute(
                "SELECT playlist_id, sync_mode, sync_mode_locked FROM playlists"
            )
        }
        assert rows == {
            "followed": ("ignored", 0),
            "locked_ro": ("ignored", 1),
            "owned": ("two_way", 0),
        }
        # Child rows were preserved (not cascade-deleted during table rebuild)
        assert (
            migrated.execute(
                "SELECT COUNT(*) FROM playlist_provider_map WHERE playlist_id = 'locked_ro'"
            ).fetchone()[0]
            == 1
        )
        assert (
            migrated.execute(
                "SELECT COUNT(*) FROM playlist_items WHERE playlist_id = 'locked_ro'"
            ).fetchone()[0]
            == 1
        )
        assert migrated.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
        # Upgraded database now enforces the 2-value CHECK constraint
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "UPDATE playlists SET sync_mode = 'read_only' WHERE playlist_id = 'locked_ro'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO playlists (playlist_id, name, sync_mode) "
                "VALUES ('bad', 'Bad', 'read_only')"
            )

    # Idempotent on repeated init_db
    init_db(path)
    with migrated_db.connect() as again:
        leftover = again.execute(
            "SELECT COUNT(*) FROM playlists WHERE sync_mode = 'read_only'"
        ).fetchone()[0]
        locked = again.execute(
            "SELECT sync_mode, sync_mode_locked FROM playlists WHERE playlist_id = 'locked_ro'"
        ).fetchone()
    assert leftover == 0
    assert (locked["sync_mode"], locked["sync_mode_locked"]) == ("ignored", 1)


def test_upgrade_from_v5_preserves_accounts_and_exposes_cooldown(client, settings) -> None:
    db = init_db(settings.db_path)
    with db.transaction() as conn:
        conn.execute("DROP TRIGGER spotify_budget_cooldown")
        conn.execute("ALTER TABLE provider_accounts DROP COLUMN catalog_cooldown_until")
        conn.execute("DROP INDEX idx_tracks_display_order")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 6")
        conn.execute(
            "UPDATE provider_accounts SET account_label = 'Existing' WHERE provider = 'apple'"
        )
    init_db(db.db_path)
    until = "2099-01-02T03:04:05.000000Z"
    with db.transaction() as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_tracks_display_order'"
        ).fetchone()
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM provider_accounts WHERE catalog_cooldown_until IS NULL"
            ).fetchone()[0]
            == 3
        )
        set_catalog_cooldown(conn, "apple", until)
    init_db(db.db_path)
    response = client.get("/api/status")
    assert response.status_code == 200
    accounts = {row["provider"]: row for row in response.json()["provider_accounts"]}
    assert accounts["apple"]["account_label"] == "Existing"
    assert accounts["apple"]["catalog_cooldown_until"] == until
    assert accounts["spotify"]["catalog_cooldown_until"] is None


def test_check_constraints(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    with db.connect() as conn:
        _assert_check_constraints(conn)


def _assert_check_constraints(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO tracks (canonical_id) VALUES ('c1')")
    conn.commit()
    statements = [
        "INSERT INTO provider_accounts (provider) VALUES ('tidal')",
        "INSERT INTO tracks (canonical_id, source_type) VALUES ('bad-source', 'cd')",
        "INSERT INTO track_provider_map (canonical_id, provider) VALUES ('c1', 'tidal')",
        """INSERT INTO track_provider_map (canonical_id, provider, match_tier)
           VALUES ('c1', 'spotify', 'fuzzy')""",
        """INSERT INTO track_provider_map (canonical_id, provider, status)
           VALUES ('c1', 'spotify', 'deleted')""",
        "INSERT INTO likes (canonical_id, is_liked) VALUES ('c1', 2)",
        "INSERT INTO playlists (playlist_id, name, sync_mode) VALUES ('p', 'n', 'maybe')",
        "INSERT INTO playlists (playlist_id, name, sync_mode) VALUES ('p', 'n', 'read_only')",
        """INSERT INTO review_queue
           (review_id, source_provider, target_provider, source_track_json, reason, status)
           VALUES ('r', 'spotify', 'apple', '{}', 'x', 'open')""",
        "INSERT INTO sync_runs (run_id, mode, status) VALUES ('s', 'live', 'nope')",
        "INSERT INTO sync_runs (run_id, mode, status) VALUES ('s2', 'write', 'running')",
        "UPDATE provider_accounts SET auth_status = 'nope' WHERE provider = 'spotify'",
        "UPDATE provider_accounts SET apple_likes_mapping = 'stars' WHERE provider = 'apple'",
    ]
    for sql in statements:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
        conn.rollback()


def test_foreign_keys_and_tombstones(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    with db.connect() as conn:
        _assert_foreign_keys_and_tombstones(conn)


def _assert_foreign_keys_and_tombstones(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO track_provider_map (canonical_id, provider) VALUES ('missing', 'spotify')"
        )
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO likes (canonical_id) VALUES ('missing')")
    conn.rollback()

    conn.execute("INSERT INTO tracks (canonical_id) VALUES ('c1')")
    conn.execute(
        """INSERT INTO review_queue
           (review_id, source_provider, target_provider, source_track_json, reason)
           VALUES ('r-null', 'spotify', 'apple', '{}', 'ambiguous')"""
    )
    conn.commit()
    queued = conn.execute(
        "SELECT canonical_id, status FROM review_queue WHERE review_id = 'r-null'"
    ).fetchone()
    assert queued["canonical_id"] is None
    assert queued["status"] == "pending"

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO review_queue (
                   review_id, source_provider, target_provider, canonical_id,
                   source_track_json, reason
               ) VALUES ('r-missing', 'spotify', 'ytm', 'nope', '{}', 'ambiguous')"""
        )
    conn.rollback()

    conn.execute(
        """INSERT INTO track_provider_map (canonical_id, provider, catalog_id)
           VALUES ('c1', 'spotify', 'abc')"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO track_provider_map (canonical_id, provider) VALUES ('c1', 'spotify')"
        )
    conn.rollback()
    conn.execute(
        """INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json)
           VALUES ('ytm', 'likes', 'hash', '{}')"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json)
               VALUES ('ytm', 'likes', 'other', '{}')"""
        )
    conn.rollback()

    conn.execute("INSERT INTO likes (canonical_id, is_liked) VALUES ('c1', 1)")
    conn.execute(
        """UPDATE likes
           SET deleted_at = '2020-01-01T00:00:00Z', is_liked = 0
           WHERE canonical_id = 'c1'"""
    )
    conn.commit()
    tombstone = conn.execute("SELECT deleted_at, is_liked FROM likes").fetchone()
    assert tombstone["deleted_at"] == "2020-01-01T00:00:00Z"
    assert tombstone["is_liked"] == 0


_LEGACY_PLAYLIST_ITEMS = """
CREATE TABLE playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL REFERENCES playlists (playlist_id) ON DELETE CASCADE,
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    added_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT,
    provider_item_meta_json TEXT,
    UNIQUE (playlist_id, canonical_id)
)
"""


def _insert_repeated_occurrences(conn: sqlite3.Connection) -> tuple[int, int]:
    conn.execute("INSERT INTO tracks (canonical_id) VALUES ('song')")
    conn.execute("INSERT INTO playlists (playlist_id, name) VALUES ('pl', 'Mix')")
    conn.execute(
        """INSERT INTO playlist_items (playlist_id, canonical_id, position)
           VALUES ('pl', 'song', 0)"""
    )
    first = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        """INSERT INTO playlist_items (playlist_id, canonical_id, position)
           VALUES ('pl', 'song', 1)"""
    )
    second = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        """INSERT INTO playlist_item_provider_map
           (playlist_item_id, provider, provider_item_id)
           VALUES (?, 'spotify', 'item-a')""",
        (first,),
    )
    conn.execute(
        """INSERT INTO playlist_item_provider_map
           (playlist_item_id, provider, provider_item_id)
           VALUES (?, 'spotify', 'item-b')""",
        (second,),
    )
    conn.execute(
        "UPDATE playlist_items SET deleted_at = '2020-01-01T00:00:00Z' WHERE id = ?",
        (first,),
    )
    return first, second


def _assert_occurrence_tombstone(conn: sqlite3.Connection, first: int, second: int) -> None:
    active = conn.execute(
        """SELECT id FROM playlist_items
           WHERE playlist_id = 'pl' AND deleted_at IS NULL
           ORDER BY id"""
    ).fetchall()
    assert [row["id"] for row in active] == [second]
    live = conn.execute(
        """SELECT provider_item_id FROM playlist_item_provider_map
           WHERE playlist_item_id = ?""",
        (second,),
    ).fetchone()
    assert live["provider_item_id"] == "item-b"
    tombstone = conn.execute(
        """SELECT provider_item_id FROM playlist_item_provider_map
           WHERE playlist_item_id = ?""",
        (first,),
    ).fetchone()
    assert tombstone["provider_item_id"] == "item-a"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO playlist_item_provider_map
               (playlist_item_id, provider, provider_item_id)
               VALUES (?, 'spotify', 'item-b')""",
            (first,),
        )
    conn.rollback()


def test_playlist_keeps_repeated_track_occurrences(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    with db.transaction() as conn:
        first, second = _insert_repeated_occurrences(conn)
        _assert_occurrence_tombstone(conn, first, second)


def test_migration_drops_playlist_canonical_unique(tmp_path: Path) -> None:
    path = tmp_path / "music_brain.db"
    db = init_db(path)
    with db.connect() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE IF EXISTS playlist_item_provider_map")
        conn.execute("DROP TABLE playlist_items")
        conn.executescript(_LEGACY_PLAYLIST_ITEMS)
        conn.execute("DELETE FROM schema_migrations WHERE version = 2")
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('song')")
        conn.execute("INSERT INTO playlists (playlist_id, name) VALUES ('pl', 'Mix')")
        conn.execute(
            """INSERT INTO playlist_items (playlist_id, canonical_id, position)
               VALUES ('pl', 'song', 0)"""
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO playlist_items (playlist_id, canonical_id, position)
                   VALUES ('pl', 'song', 1)"""
            )
        conn.rollback()
    with db.connect() as conn:
        apply_migrations(conn)
        definition = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'playlist_items'"
        ).fetchone()
        assert "unique" not in str(definition["sql"]).lower()
        conn.execute(
            """INSERT INTO playlist_items (playlist_id, canonical_id, position)
               VALUES ('pl', 'song', 1)"""
        )
        first = int(
            conn.execute("SELECT id FROM playlist_items WHERE position = 0").fetchone()["id"]
        )
        second = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            """INSERT INTO playlist_item_provider_map
               (playlist_item_id, provider, provider_item_id)
               VALUES (?, 'spotify', 'item-a')""",
            (first,),
        )
        conn.execute(
            """INSERT INTO playlist_item_provider_map
               (playlist_item_id, provider, provider_item_id)
               VALUES (?, 'spotify', 'item-b')""",
            (second,),
        )
        conn.execute(
            "UPDATE playlist_items SET deleted_at = '2020-01-01T00:00:00Z' WHERE id = ?",
            (first,),
        )
        conn.commit()
        _assert_occurrence_tombstone(conn, first, second)


def test_split_guard_upgrade_requires_new_membership_evidence(tmp_path):
    from music_brain.ingest.snapshots import _write_snapshot

    path = tmp_path / "upgrade.db"
    with init_db(path).transaction() as conn:
        conn.executescript("""
            DROP TRIGGER IF EXISTS split_capture_insert;
            DROP TRIGGER IF EXISTS split_capture_update;
            DROP TRIGGER IF EXISTS split_rebind;
            DROP TABLE split_checkpoints;
            DROP TABLE split_guards;
            DELETE FROM schema_migrations WHERE version=21;
            INSERT INTO tracks(canonical_id) VALUES('keep'),('detached');
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id)
            VALUES('keep','ytm','replacement');
            INSERT INTO review_queue(review_id,source_provider,target_provider,canonical_id,
                                     source_track_json,reason,status,resolution_json)
            VALUES('split','apple','apple','keep','{}','binding_conflict','resolved',
                   json_object('action','split_provider','split_provider','ytm',
                               'new_canonical_id','detached'));
            INSERT INTO sync_snapshots(provider,scope,snapshot_json,snapshot_hash)
            VALUES('ytm','live:likes','[]','old');
        """)
    with init_db(path).transaction() as conn:
        owners = conn.execute("SELECT canonical_id FROM split_guards WHERE provider='ytm'")
        assert {row[0] for row in owners} == {"keep", "detached"}
        assert not conn.execute("SELECT * FROM split_checkpoints").fetchall()
        _write_snapshot(conn, "ytm", "live:likes", [], "2026-01-01T00:00:00Z", fresh=False)
        assert not conn.execute("SELECT * FROM split_checkpoints").fetchall()
        _write_snapshot(conn, "ytm", "live:likes", [], "2026-01-01T00:00:01Z", fresh=True)
        assert len(conn.execute("SELECT * FROM split_checkpoints").fetchall()) == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_split_guard_migration_rolls_back_atomically(tmp_path, monkeypatch):
    import music_brain.db as db_mod

    path = tmp_path / "atomic.db"
    with init_db(path).transaction() as conn:
        conn.executescript("""
            DROP TRIGGER IF EXISTS split_rebind;
            DROP TABLE split_checkpoints;
            DROP TABLE split_guards;
            DELETE FROM schema_migrations WHERE version=21;
        """)

    original = db_mod._migrate_split_membership_guards

    def failing_migration(conn):
        original(conn)
        raise sqlite3.OperationalError("injected mid-migration failure")

    monkeypatch.setattr(db_mod, "_migrate_split_membership_guards", failing_migration)
    with pytest.raises(sqlite3.OperationalError, match="injected mid-migration failure"):
        init_db(path)

    with sqlite3.connect(path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE name IN ('split_guards','split_checkpoints','split_rebind')"
            )
        }
        assert tables == set()
        assert (
            conn.execute("SELECT 1 FROM schema_migrations WHERE version=21").fetchone() is None
        )
