"""Offline planning tests with independent optional and HTTP attempt ledgers."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from music_brain import spotify_budget as budget
from music_brain import spotify_telemetry
from music_brain.db import init_db

pytestmark = pytest.mark.usefixtures("small_spotify_budget")

NOW = datetime.fromisoformat("2026-11-01T01:30:00-07:00").astimezone(UTC)
DAY = 86_400


@pytest.fixture
def db(settings, monkeypatch):
    monkeypatch.setattr(budget, "utcnow", lambda: NOW.isoformat())
    return init_db(settings.db_path)


@pytest.fixture
def ledger(settings):
    path = settings.data_dir / "spotify-requests.db"
    spotify_telemetry.init(path)
    with closing(sqlite3.connect(path)) as conn:
        yield conn


def attempt(conn, units, *, age=0, job="routine", outcome="response"):
    with conn:
        conn.execute(
            """INSERT INTO spotify_requests(started_at, job, method, endpoint, units, outcome)
               VALUES (?, ?, 'GET', ?, ?, ?)""",
            (NOW.timestamp() - age, job, "/v1/tracks" if units else "/api/token", units, outcome),
        )


def test_all_jobs_window_and_cumulative_expiry_across_dst(db, ledger, monkeypatch):
    attempt(ledger, 900, age=DAY)
    attempt(ledger, 0, age=DAY - 1, job="auth")
    attempt(ledger, 19, age=DAY - 2, job="album")
    attempt(ledger, 1, age=DAY - 3, job="audit", outcome="transport_error")
    attempt(ledger, 10, age=DAY - 3600, job="live")
    attempt(ledger, 1, age=DAY - 3600, job="backfill", outcome="pending")
    attempt(ledger, 500, job="PRIVATE")
    attempt(ledger, 900, age=-7200)
    ledger.execute("BEGIN IMMEDIATE")
    ledger.execute("DELETE FROM spotify_requests")
    # A concurrent uncommitted delete cannot hide committed attempts in the WAL.
    assert budget.routine_capacity(db) == {
        "used": 531,
        "target": 900,
        "reserve": 400,
        "defer": True,
        "history_available": True,
        "history_source": "available",
        "history_partial": False,
        "next_eligible_pt": "2026-11-01T01:30:00-08:00",
    }
    monkeypatch.setattr(budget, "utcnow", lambda: (NOW + timedelta(hours=1)).isoformat())
    plan = budget.routine_capacity(db)
    assert plan["used"] == 500 and not plan["defer"] and plan["next_eligible_pt"] is None


def test_bootstrap_partial_and_quiet_history_are_distinct(db, settings):
    path = settings.data_dir / "spotify-requests.db"
    plan = budget.routine_capacity(db)
    assert not plan["history_available"] and plan["history_partial"]
    assert plan["used"] is None and not plan["defer"] and plan["history_source"] == "missing"
    assert budget.remaining(db, "review") == 240 and not path.exists()
    spotify_telemetry.init(path)
    plan = budget.routine_capacity(db)
    assert plan["history_source"] == "empty" and plan["used"] is None
    assert not list(path.parent.glob("spotify-requests.db-*"))
    with closing(sqlite3.connect(path)) as conn:
        attempt(conn, 501)
        plan = budget.routine_capacity(db)
        assert plan["history_available"] and plan["history_partial"] and plan["defer"]
        conn.execute("DELETE FROM spotify_requests")
        attempt(conn, 1, age=DAY)
        plan = budget.routine_capacity(db)
        assert plan["history_available"] and not plan["history_partial"] and plan["used"] == 0


def test_unreadable_history_is_sanitized_and_stops_optional_work(db, settings):
    (settings.data_dir / "spotify-requests.db").write_bytes(b"PRIVATE corrupt file")
    plan = budget.routine_capacity(db)
    assert "PRIVATE" not in json.dumps(plan)
    assert plan["history_source"] == "unavailable" and plan["used"] is None
    assert not plan["defer"] and not plan["history_available"]
    assert budget.remaining(db, "album") == 0 and not budget.charge(db, "review", 1)


@pytest.mark.parametrize("job", budget.JOBS)
def test_optional_work_cannot_cross_an_eligible_start(db, ledger, job):
    assert budget.charge(db, "album", 20)
    attempt(ledger, 20, job="album")
    attempt(ledger, 475)
    # The 20 optional units are already included in the 495 recorded units.
    assert budget.remaining(db, job) == 5
    attempt(ledger, 1, job="live")
    assert not budget.charge(db, job, 5)
    assert budget.charge(db, job, 4)
    attempt(ledger, 4, job=job)
    assert budget.remaining(db, job) == 0
    assert not budget.charge(db, job, 1)
    assert not budget.routine_capacity(db)["defer"]


def test_all_jobs_yield_when_the_sync_has_no_room(db, ledger, settings, monkeypatch, capsys):
    assert budget.charge(db, "backfill", 30)
    attempt(ledger, 30, job="backfill")
    attempt(ledger, 600)
    for job in budget.JOBS:
        assert budget.remaining(db, job) == 0
        assert not budget.charge(db, job, 1)
    monkeypatch.setattr(budget, "Settings", lambda: settings)
    assert budget.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["routine_capacity"] == budget.routine_capacity(db)
    assert report["used_24h"] == 30 and report["routine_capacity"]["used"] == 630
    assert report["available"] == report["routine_available"] == 0
