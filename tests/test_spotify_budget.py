"""Offline checks for the shared optional quota and post-cooldown routine gate."""

import json
import multiprocessing
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from music_brain import db as database
from music_brain import spotify_budget as budget
from music_brain.db import Database, cooldown_deadline, init_db, set_catalog_cooldown
from music_brain.secrets_store import SecretsStore


@pytest.fixture
def db(settings):
    return init_db(settings.db_path)


def test_rolling_window_is_shared_durable_and_exact(db, monkeypatch, small_spotify_budget):
    now = datetime.now(UTC)
    monkeypatch.setattr(budget, "utcnow", lambda: now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    assert budget.charge(db, "backfill", 60)
    now += timedelta(seconds=1)
    assert budget.charge(db, "album", 100)
    assert budget.charge(db, "review", 77)
    assert budget.remaining(Database(db.db_path), "routine") == 3
    assert not budget.charge(db, "routine", 4)
    assert budget.charge(db, "routine", 3)
    now += timedelta(days=1, seconds=-1, microseconds=-1)
    assert not any(budget.remaining(db, job) for job in budget.JOBS)
    now += timedelta(microseconds=1)
    assert budget.remaining(db, "album") == 60
    assert budget.charge(db, "routine", 60)
    with db.connect() as conn:
        assert conn.execute("SELECT sum(units) FROM spotify_optional_charges").fetchone()[0] == 240


def test_invalid_charges_fail_closed(db):
    for value in (0, -1, budget.LIMIT + 1, True, 0.5, "1"):
        assert not budget.charge(db, "routine", value)
    assert not budget.charge(db, "other", 2)
    assert not budget.remaining(db, "other")
    assert budget.remaining(db, "backfill") == budget.LIMIT
    with db.transaction() as conn:
        conn.execute("DELETE FROM spotify_budget_state")
    assert not budget.charge(db, "routine", 1)
    assert not budget.remaining(db, "review")


def test_atomic_last_units_across_processes(db):
    for units in (240, 240, budget.LIMIT - 483):  # one charge is 240 at most
        assert budget.charge(db, "backfill", units)
    with ProcessPoolExecutor(
        max_workers=4, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        futures = [pool.submit(budget.charge, db, job, 3) for job in budget.JOBS]
        assert sum(f.result() for f in futures) == 1
    assert budget.remaining(db, "backfill") == 0


@pytest.mark.parametrize("seconds, gated", [(3599, False), (3600, True), (7200, True)])
def test_cooldown_and_post_expiry_cleanup(db, monkeypatch, seconds, gated):
    with db.transaction() as conn:
        set_catalog_cooldown(conn, "apple", cooldown_deadline(7200))
        set_catalog_cooldown(conn, "spotify", cooldown_deadline(seconds))
    assert not budget.remaining(db, "review")
    assert not budget.charge(db, "routine", 1)
    assert budget.recovery_snapshot(db).eligible_generation is None
    after = cooldown_deadline(seconds + 1)
    monkeypatch.setattr(budget, "utcnow", lambda: after)
    monkeypatch.setattr(database, "utcnow", lambda: after)
    with db.transaction() as conn:
        set_catalog_cooldown(conn, "spotify", None)
        assert database.read_catalog_cooldowns(conn)["spotify"] is None
    assert (budget.recovery_snapshot(db).eligible_generation is not None) == gated
    assert budget.remaining(db, "review") == (0 if gated else budget.LIMIT)
    assert budget.charge(db, "routine", 1) != gated


@pytest.mark.parametrize(
    "age, left, gated", [(3500, 300, True), (10, 300, True), (7200, -2, False)]
)
def test_migration_gates_even_an_active_hold_with_recent_auth_update(
    settings, monkeypatch, age, left, gated
):
    db = Database(settings.db_path)
    old = [row for row in database.load_migrations() if row[0] <= 27]
    with db.connect() as conn, monkeypatch.context() as patch:
        patch.setattr(database, "load_migrations", lambda: old)
        database.apply_migrations(conn)
        now = datetime.now(UTC)
        conn.execute(
            """UPDATE provider_accounts SET updated_at=?, catalog_cooldown_until=?
               WHERE provider='spotify'""",
            (
                (now - timedelta(seconds=age)).isoformat(),
                (now + timedelta(seconds=left)).isoformat(),
            ),
        )
        conn.commit()
    init_db(db.db_path)
    with db.connect() as conn:
        assert (
            bool(conn.execute("SELECT gate_until FROM spotify_budget_state").fetchone()[0]) == gated
        )


def test_status_is_read_only_and_does_not_initialize(settings, db):
    def status(directory):
        return subprocess.run(
            [sys.executable, "-m", "music_brain.spotify_budget"],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "MUSIC_BRAIN_DATA_DIR": str(directory)},
        )

    missing = settings.data_dir / "missing"
    assert status(missing).returncode == 1
    assert not missing.exists()
    assert budget.charge(db, "album", 20)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO spotify_optional_charges VALUES ('2000-01-01T00:00:00Z','review',10)"
        )
        set_catalog_cooldown(conn, "spotify", cooldown_deadline(3600))
    result = status(settings.data_dir)
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["available"] == 0 and report["gate"] and report["cooldown"]
    assert report["used_24h"] == report["used_24h_by_job"]["album"] == 20
    assert report["cooldown_until_pt"].endswith(("-07:00", "-08:00"))
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM spotify_optional_charges").fetchone()[0] == 2


@pytest.fixture
def gated(settings, db):
    settings.read_only = False
    SecretsStore(settings.secrets_dir).write(
        "spotify", {"scope": "user-library-modify playlist-modify-private playlist-modify-public"}
    )
    with db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
        conn.execute("UPDATE spotify_budget_state SET gate_until='2000-01-01T00:00:00Z'")
    assert budget.remaining(db, "review") == 0
    return settings


def test_short_new_cooldown_invalidates_recovery_even_after_cleanup(gated, db, monkeypatch):
    generation = budget.recovery_snapshot(db).eligible_generation
    assert generation is not None
    with db.transaction() as conn:
        set_catalog_cooldown(conn, "spotify", cooldown_deadline(60))
    after = cooldown_deadline(70)
    monkeypatch.setattr(database, "utcnow", lambda: after)
    monkeypatch.setattr(budget, "utcnow", lambda: after)
    with db.transaction() as conn:
        set_catalog_cooldown(conn, "spotify", None)
    assert budget.try_finish_recovery(db, generation) is not None
    assert budget.remaining(db, "routine") == 0
    assert budget.recovery_snapshot(db).eligible_generation != generation
