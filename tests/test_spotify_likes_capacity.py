"""Spotify attempt history and recovery."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from music_brain import spotify_budget as budget
from music_brain import spotify_telemetry
from music_brain.db import cooldown_deadline, set_catalog_cooldown
from tests.test_phase3_live_sync import checkpoint, connected

START = datetime.fromisoformat("2030-01-17T01:38:00-08:00").astimezone(UTC)
PRIOR = datetime.fromisoformat("2030-01-16T19:00:00-08:00").astimezone(UTC)


class Window:
    def __init__(self, settings, monkeypatch):
        self.now = START
        self.path = settings.data_dir / "spotify-requests.db"
        monkeypatch.setattr(budget, "utcnow", lambda: self.now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        monkeypatch.setattr(
            spotify_telemetry, "time", SimpleNamespace(time=lambda: self.now.timestamp())
        )
        spotify_telemetry.init(self.path)

    def spend(self, units, when=None, *, job="routine"):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(
                """INSERT INTO spotify_requests(started_at,job,method,endpoint,units,outcome)
                   VALUES (?,?,'GET','/v1/me/tracks',1,'response')""",
                [((when or self.now).timestamp(), job)] * units,
            )

    def optional(self, db, units, job="backfill"):
        assert budget.charge(db, job, units)
        self.spend(units, job=job)


@pytest.fixture
def window(settings, monkeypatch):
    return Window(settings, monkeypatch)


def _baseline(db, count):
    with db.transaction() as conn:
        checkpoint(conn, "spotify", range(count), "live:likes")


def test_attempt_guard_allows_a_new_recovery_at_the_exact_deadline(client, window):
    db = connected(client).db
    before = budget.recovery_snapshot(db)
    deadline = cooldown_deadline(7200)
    with db.transaction() as conn:
        set_catalog_cooldown(conn, "spotify", deadline)
    window.now = datetime.fromisoformat(deadline) - timedelta(microseconds=1)
    assert budget.recovery_snapshot(db) != before
    assert budget.recovery_snapshot(db).hold == "cooldown_at_start"
    window.now += timedelta(microseconds=1)
    assert budget.recovery_snapshot(db) != before
    recovery = budget.recovery_snapshot(db)
    assert recovery.recoverable and recovery.hold is None
    assert budget.remaining(db, "backfill") == 0
    assert budget.try_finish_recovery(db, recovery.generation) is None
    assert budget.recovery_snapshot(db) != before
    assert budget.recovery_snapshot(db).hold is None
