"""Offline reporting checks using only temporary Spotify telemetry files."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime

import pytest

from music_brain import spotify_telemetry, spotify_usage

NOW = datetime.fromisoformat("2026-12-12T12:00:00-08:00").timestamp()
DAY = 86400


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "spotify-requests.db"
    spotify_telemetry.init(path)
    with closing(sqlite3.connect(path)) as conn:
        yield conn


def record(
    conn,
    timestamp,
    *,
    job="routine",
    method="GET",
    endpoint="/v1/tracks",
    units=1,
    status=200,
    reason=None,
    retry_after=None,
    reset_at=None,
    outcome="response",
):
    conn.execute(
        """INSERT INTO spotify_requests
          (started_at, job, method, endpoint, units, status, reason, retry_after, reset_at, outcome)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (timestamp, job, method, endpoint, units, status, reason, retry_after, reset_at, outcome),
    )
    conn.commit()


def cli(directory, *args):
    return subprocess.run(
        [sys.executable, "-m", "music_brain.spotify_usage", *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "MUSIC_BRAIN_DATA_DIR": str(directory)},
    )


def test_missing_history_cli_does_not_create_anything(tmp_path):
    missing = tmp_path / "missing"
    result = cli(missing)
    assert result.returncode == 0
    assert not missing.exists()
    data = json.loads(result.stdout)
    assert data["source"] == "missing"
    assert data["coverage_start_pt"] is None
    assert data["history_partial"] and data["current_24h"]["partial"]
    assert data["incidents"] == [] and data["current_24h"]["attempts"] == 0
    assert all(row["partial"] and not row["attempts"] for row in data["daily_pt"])
    start = datetime.fromisoformat(data["history_start_pt"])
    end = datetime.fromisoformat(data["as_of_pt"])
    assert end.timestamp() - start.timestamp() == 14 * DAY
    assert "Zero recorded attempts" in " ".join(data["notes"])


def test_empty_idle_wal_database_and_bad_input(tmp_path):
    path = tmp_path / "spotify-requests.db"
    spotify_telemetry.init(path)
    before = path.read_bytes()
    result = cli(tmp_path, "--days", "1")
    assert result.returncode == 0
    assert json.loads(result.stdout)["source"] == "empty"
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    for value in ("0", "-1", "61", "bad"):
        assert cli(tmp_path, "--days", value).returncode == 2
    path.write_bytes(b"a secret value inside a corrupt file")
    result = cli(tmp_path)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"error": "Spotify request history unavailable"}
    assert not result.stderr


def test_current_inclusive_end_oauth_retries_and_live_wal(ledger, tmp_path):
    # Leave the writer open with committed rows in WAL and an unrelated ledger.
    ledger.execute("CREATE TABLE spotify_optional_charges(units INTEGER)")
    ledger.execute("INSERT INTO spotify_optional_charges VALUES (100)")
    record(ledger, NOW - DAY, units=100)
    record(ledger, NOW - DAY + 0.001, job="audit", units=5)
    record(ledger, NOW - 2, job="auth", method="POST", endpoint="/api/token", units=0)
    record(ledger, NOW - 1, status=None, outcome="transport_error")
    record(ledger, NOW, status=None, outcome="pending")
    record(ledger, NOW + 0.001, units=100)
    ledger.execute("BEGIN IMMEDIATE")
    ledger.execute("DELETE FROM spotify_requests")
    data = spotify_usage.report(tmp_path, now=NOW)
    current = data["current_24h"]
    assert not current["partial"]
    assert current["attempts"] == 4
    assert current["estimated_units"] == 7
    assert current["oauth_attempts"] == 1
    assert current["by_job"]["audit"] == {"attempts": 1, "estimated_units": 5, "oauth_attempts": 0}
    assert current["by_job"]["routine"]["attempts"] == 2
    assert current["by_endpoint"]["GET /v1/tracks"]["estimated_units"] == 7
    assert current["by_endpoint"]["POST /api/token"] == {
        "attempts": 1,
        "estimated_units": 0,
        "oauth_attempts": 1,
    }
    assert data["incidents"] == []


def test_incident_boundaries_and_ties_with_history_outside_selected_days(ledger, tmp_path):
    t = NOW - 12 * 3600
    record(ledger, t - DAY, units=100)
    record(ledger, t - DAY + 0.001, units=2)
    record(ledger, t - 3600, units=3)
    record(ledger, t - 3599.999, units=4)
    record(ledger, t - 30, units=5)
    record(ledger, t - 29.999, job="album", endpoint="/v1/albums/{id}/tracks")
    record(ledger, t, job="audit", units=6)
    record(ledger, t, status=429, reason="RATE_LIMIT", job="backfill", units=10)
    record(ledger, t, units=100)
    record(ledger, t + 0.001, units=100)
    data = spotify_usage.report(tmp_path, now=NOW, days=1)
    (incident,) = data["incidents"]
    assert incident["status"] == 429 and incident["reason"] == "RATE_LIMIT"
    assert incident["retry_after"] is None and incident["reset_at_pt"] is None
    assert incident["trigger"] == {
        "job": "backfill",
        "method": "GET",
        "endpoint": "/v1/tracks",
        "estimated_units": 10,
    }
    windows = incident["preceding"]
    for name, attempts, units in [("30s", 2, 7), ("1h", 4, 16), ("24h", 6, 21)]:
        window = windows[name]
        assert not window["partial"]
        assert window["attempts"] == attempts
        assert window["estimated_units"] == units
        assert window["by_job"]["audit"]["estimated_units"] == 6
        assert window["by_endpoint"]["GET /v1/albums/{id}/tracks"]["attempts"] == 1
        assert "backfill" not in window["by_job"]
    assert data["current_24h"]["by_job"]["backfill"]["estimated_units"] == 10


@pytest.mark.parametrize(
    "started, reset",
    [
        ("2026-11-01T01:30:00-07:00", "2026-11-01T01:30:00-08:00"),
        ("2026-03-08T01:30:00-08:00", "2026-03-08T03:30:00-07:00"),
    ],
)
def test_pacific_reset_and_daily_totals_across_dst(ledger, tmp_path, started, reset):
    t = datetime.fromisoformat(started).timestamp()
    record(ledger, t - 3 * DAY)
    record(ledger, t - 5400.001)
    record(ledger, t - 5400)
    record(ledger, t, status=429, reason="QUOTA_EXCEEDED", retry_after=3600, reset_at=t + 3600)
    record(ledger, t + 3600)
    data = spotify_usage.report(tmp_path, now=t + 2 * DAY, days=6)
    (incident,) = data["incidents"]
    assert incident["started_at_pt"] == started
    assert incident["reason"] == "QUOTA_EXCEEDED"
    assert incident["retry_after"] == 3600
    assert incident["reset_at_pt"] == reset
    daily = data["daily_pt"]
    i = next(i for i, row in enumerate(daily) if row["date_pt"] == started[:10])
    assert daily[i - 1]["attempts"] == 1
    assert daily[i]["attempts"] == 3 and daily[i]["responses_429"] == 1
    assert not daily[i]["partial"]
    assert daily[i + 1]["attempts"] == 0 and not daily[i + 1]["partial"]
    assert daily[-1]["partial"]


def test_retention_partial_preceding_and_bounded_incidents(ledger, tmp_path):
    cutoff = NOW - 60 * DAY
    record(ledger, cutoff - 1, status=429)
    record(ledger, cutoff, status=429)
    record(ledger, cutoff + 1)
    record(ledger, cutoff + 32, status=429)
    data = spotify_usage.report(tmp_path, now=NOW, days=60)
    (incident,) = data["incidents"]
    assert data["history_partial"]
    assert datetime.fromisoformat(data["coverage_start_pt"]).timestamp() == cutoff + 1
    assert not incident["preceding"]["30s"]["partial"]
    assert incident["preceding"]["24h"]["partial"]
    assert incident["preceding"]["24h"]["attempts"] == 1
    assert ledger.execute("SELECT count(*) FROM spotify_requests").fetchone()[0] == 4
    for i in range(spotify_usage.MAX_INCIDENTS + 3):
        record(ledger, NOW - i, status=429)
    data = spotify_usage.report(tmp_path, now=NOW)
    assert len(data["incidents"]) == spotify_usage.MAX_INCIDENTS
    assert data["incidents_omitted"] == 3
    assert data["incidents"][0]["started_at_pt"] == data["as_of_pt"]
    assert data["incidents"][0]["preceding"]["24h"]["attempts"] == spotify_usage.MAX_INCIDENTS + 2
    assert data["daily_pt"][-1]["responses_429"] == spotify_usage.MAX_INCIDENTS + 3


def test_no_free_text_or_identifiers_in_report(ledger, tmp_path):
    record(ledger, NOW - 1, endpoint="/v1/playlists/PRIVATE/items", job="PRIVATE")
    record(
        ledger,
        NOW,
        endpoint="/v1/search?q=PRIVATE",
        method="PRIVATE",
        status=429,
        reason="PRIVATE",
        outcome="PRIVATE",
        retry_after="PRIVATE",
    )
    data = spotify_usage.report(tmp_path, now=NOW)
    assert "PRIVATE" not in json.dumps(data)
    assert data["incidents"][0]["reason"] == "UNKNOWN"
    assert "GET /v1/playlists/{id}/items" in data["current_24h"]["by_endpoint"]


def test_unrepresentable_reset_does_not_hide_usage(ledger, tmp_path):
    record(ledger, NOW, status=429, retry_after=1e30, reset_at=1e30)
    data = spotify_usage.report(tmp_path, now=NOW)
    assert data["current_24h"]["attempts"] == 1
    assert data["incidents"][0]["retry_after"] == 1e30
    assert data["incidents"][0]["reset_at_pt"] is None
