"""Tests for backup retention pruning."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from music_brain.db import Database, init_db
from music_brain.ingest.backup import prepare_run_directory, prune_old_backups


def _insert_backup_run(
    db: Database,
    backups_dir: Path,
    *,
    mode: str,
    status: str,
    started_at: str,
) -> tuple[str, Path]:
    run_id = str(uuid.uuid4())
    dest = prepare_run_directory(backups_dir, run_id)
    (dest / "payload.json").write_text("{}", encoding="utf-8")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (run_id, mode, status, started_at, backup_path)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, mode, status, started_at, str(dest)),
        )
    return run_id, dest


def test_prune_old_backups_respects_limits_running_and_untracked(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    backups_dir = tmp_path / "backups"

    # 4 live backups + 1 running live backup
    live_runs = [
        _insert_backup_run(
            db, backups_dir, mode="live", status="succeeded", started_at=f"2026-01-0{i}T00:00:00Z"
        )
        for i in range(1, 5)
    ]
    running_id, running_dir = _insert_backup_run(
        db, backups_dir, mode="live", status="running", started_at="2026-01-00T00:00:00Z"
    )

    # 3 succeeded audit backups + 2 failed audit backups
    audit_failed = [
        _insert_backup_run(
            db, backups_dir, mode="audit", status="failed", started_at=f"2026-01-0{i}T00:00:00Z"
        )
        for i in (1, 2)
    ]
    audit_ok = [
        _insert_backup_run(
            db, backups_dir, mode="audit", status="succeeded", started_at=f"2026-01-0{i}T00:00:00Z"
        )
        for i in (3, 4, 5)
    ]

    # Untracked manual directory must not be touched.
    manual_dir = backups_dir / "manual-keep"
    manual_dir.mkdir(parents=True)

    pruned = prune_old_backups(backups_dir, db, keep_live=2, keep_audit=2)
    pruned_set = set(pruned)

    # Oldest 2 live backups pruned, newest 2 + running kept.
    assert live_runs[0][1] in pruned_set and not live_runs[0][1].exists()
    assert live_runs[1][1] in pruned_set and not live_runs[1][1].exists()
    assert live_runs[2][1].exists()
    assert live_runs[3][1].exists()
    assert running_dir.exists()

    # Failed audits + oldest succeeded audit pruned; newest 2 succeeded audits kept.
    assert audit_failed[0][1] in pruned_set and not audit_failed[0][1].exists()
    assert audit_failed[1][1] in pruned_set and not audit_failed[1][1].exists()
    assert audit_ok[0][1] in pruned_set and not audit_ok[0][1].exists()
    assert audit_ok[1][1].exists()
    assert audit_ok[2][1].exists()
    assert manual_dir.exists()

    # DB backup_path cleared for pruned runs and preserved for kept runs.
    with db.connect() as conn:
        rows = {
            row["run_id"]: row["backup_path"]
            for row in conn.execute("SELECT run_id, backup_path FROM sync_runs").fetchall()
        }
    assert rows[live_runs[0][0]] is None
    assert rows[live_runs[1][0]] is None
    assert rows[live_runs[2][0]] == str(live_runs[2][1])
    assert rows[live_runs[3][0]] == str(live_runs[3][1])
    assert rows[running_id] == str(running_dir)
    assert rows[audit_failed[0][0]] is None
    assert rows[audit_ok[0][0]] is None
    assert rows[audit_ok[2][0]] == str(audit_ok[2][1])


def test_prune_old_backups_rejects_symlink_root_and_invalid_limits(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "backups_link"
    link_dir.symlink_to(real_dir)

    with pytest.raises(OSError):
        prune_old_backups(link_dir, db)
    with pytest.raises(ValueError):
        prune_old_backups(real_dir, db, keep_live=0)
    with pytest.raises(ValueError):
        prune_old_backups(real_dir, db, keep_audit=0)
