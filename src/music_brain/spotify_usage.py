"""Read-only Spotify request history. Run python -m music_brain.spotify_usage --help."""

import argparse
import json
import math
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from music_brain.config import Settings
from music_brain.spotify_history import read_history
from music_brain.spotify_jobs import JOBS
from music_brain.spotify_telemetry import _route

PT = ZoneInfo("America/Los_Angeles")
DAY = 86_400
RETENTION_DAYS = 60
MAX_INCIDENTS = 50
WINDOWS = {"30s": 30, "1h": 3600, "24h": DAY}


def _pt(timestamp: float | None) -> str | None:
    return datetime.fromtimestamp(timestamp, PT).isoformat() if timestamp is not None else None


def _labels(row: sqlite3.Row) -> tuple[str, str, str]:
    # Only print the same normalized routes and jobs the recorder accepts.
    job, method, route = row["job"], row["method"], row["endpoint"]
    return (
        job if job in JOBS else "other",
        method
        if method in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
        else "OTHER",
        route if route == "/api/token" else _route(route),
    )


def _counts() -> dict:
    return {"attempts": 0, "estimated_units": 0, "oauth_attempts": 0}


def _add(counts: dict, attempts: int, units: int, oauth: int) -> None:
    counts["attempts"] += attempts
    counts["estimated_units"] += units
    counts["oauth_attempts"] += oauth


def _windows(
    conn: sqlite3.Connection | None, end: float, first: float | None, before_id: int | None = None
) -> dict:
    """One range scan per incident. Break ties by insertion order, excluding the trigger."""
    spans = WINDOWS if before_id is not None else {"24h": DAY}
    windows = {
        name: {
            **_counts(),
            "partial": first is None or first > end - seconds,
            "by_job": {},
            "by_endpoint": {},
        }
        for name, seconds in spans.items()
    }
    if conn is None or first is None:
        return windows

    # Aggregate disjoint age buckets once, then add them to every enclosing window.
    rows = conn.execute(
        """SELECT job, method, endpoint, count(*) AS attempts, sum(units) AS estimated,
                  sum(units=0) AS oauth,
                  CASE WHEN started_at > ? THEN 30 WHEN started_at > ? THEN 3600
                       ELSE 86400 END AS bucket
           FROM spotify_requests
           WHERE started_at > ? AND started_at <= ? AND started_at >= ?
             AND (? IS NULL OR started_at < ? OR id < ?)
           GROUP BY job, method, endpoint, bucket""",
        (end - 30, end - 3600, end - DAY, end, first, before_id, end, before_id),
    )
    for row in rows:
        job, method, route = _labels(row)
        for name, seconds in spans.items():
            if row["bucket"] <= seconds:
                window = windows[name]
                for group in (
                    window,
                    window["by_job"].setdefault(job, _counts()),
                    window["by_endpoint"].setdefault(f"{method} {route}", _counts()),
                ):
                    _add(group, row["attempts"], row["estimated"], row["oauth"])
    return windows


def _incident(conn: sqlite3.Connection, row: sqlite3.Row, first: float) -> dict:
    job, method, route = _labels(row)
    reason = row["reason"]
    delay = row["retry_after"]
    if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
        delay = None
    try:
        reset = _pt(row["reset_at"])
    except (OSError, OverflowError, TypeError, ValueError):
        # A provider-supplied delay can exceed the representable date range.
        reset = None
    return {
        "started_at_pt": _pt(row["started_at"]),
        "status": 429,
        "reason": reason if reason in {"QUOTA_EXCEEDED", "RATE_LIMIT"} else "UNKNOWN",
        "retry_after": delay,
        "reset_at_pt": reset,
        "trigger": {
            "job": job,
            "method": method,
            "endpoint": route,
            "estimated_units": int(row["units"]),
        },
        "preceding": _windows(conn, row["started_at"], first, row["id"]),
    }


def _daily(
    conn: sqlite3.Connection | None, start: float, now: float, first: float | None
) -> list[dict]:
    """Include quiet dates, clipping Pacific calendar days to the selected history."""
    midnight = datetime.fromtimestamp(start, PT).replace(hour=0, minute=0, second=0, microsecond=0)
    days = {}
    while midnight.timestamp() <= now:
        tomorrow = midnight + timedelta(days=1)
        date = midnight.date().isoformat()
        days[date] = {
            "date_pt": date,
            "partial": first is None
            or midnight.timestamp() < max(first, start)
            or tomorrow.timestamp() > now,
            **_counts(),
            "responses_429": 0,
        }
        midnight = tomorrow

    if conn is not None:
        for timestamp, units, status in conn.execute(
            """SELECT started_at, units, status FROM spotify_requests
               WHERE started_at > ? AND started_at <= ?""",
            (start, now),
        ):
            day = days[datetime.fromtimestamp(timestamp, PT).date().isoformat()]
            _add(day, 1, units, int(units == 0))
            day["responses_429"] += int(status == 429)
    return list(days.values())


def _report(conn: sqlite3.Connection | None, now: float, days: int) -> dict:
    start = now - days * DAY
    first = None
    incidents = []
    if conn is not None:
        first = conn.execute(
            "SELECT min(started_at) FROM spotify_requests WHERE started_at > ? AND started_at <= ?",
            (now - RETENTION_DAYS * DAY, now),
        ).fetchone()[0]
        for row in conn.execute(
            """SELECT id, started_at, job, method, endpoint, units, reason, retry_after, reset_at
               FROM spotify_requests WHERE status=429 AND started_at > ? AND started_at <= ?
               ORDER BY started_at DESC, id DESC LIMIT ?""",
            (start, now, MAX_INCIDENTS),
        ):
            incidents.append(_incident(conn, row, first))

    daily = _daily(conn, start, now, first)
    return {
        "source": "missing" if conn is None else "empty" if first is None else "available",
        "as_of_pt": _pt(now),
        "coverage_start_pt": _pt(first),
        "history_start_pt": _pt(start),
        "history_partial": first is None or first > start,
        "notes": [
            "Coverage starts at the first retained attempt. Partial windows may undercount. "
            "Zero recorded attempts do not prove inactivity or available quota.",
            "Attempts include OAuth (zero units), retries, pending and failed requests. "
            "Units are estimates, not Spotify's reported usage.",
            "Rolling intervals exclude the start and include the end. Preceding windows "
            "exclude the trigger and later requests. Daily totals cover only the selected history.",
        ],
        "current_24h": _windows(conn, now, first)["24h"],
        "daily_pt": daily,
        "incidents": incidents,
        "incidents_omitted": sum(day["responses_429"] for day in daily) - len(incidents),
    }


def report(data_dir: Path, *, days: int = 14, now: float | None = None) -> dict:
    """Only the independent HTTP ledger is a source of actual attempts."""
    if not 1 <= days <= RETENTION_DAYS:
        raise ValueError(f"days must be between 1 and {RETENTION_DAYS}")
    if now is None:
        now = time.time()
    return read_history(data_dir, lambda conn: _report(conn, now, days))


def main() -> int:
    parser = argparse.ArgumentParser(description="Report recorded Spotify HTTP attempts as JSON.")
    parser.add_argument(
        "--days",
        type=int,
        default=14,
        help=f"history in rolling 24-hour days (1–{RETENTION_DAYS}, default 14), "
        f"including details for up to {MAX_INCIDENTS} latest 429s",
    )
    args = parser.parse_args()
    if not 1 <= args.days <= RETENTION_DAYS:
        parser.error(f"--days must be between 1 and {RETENTION_DAYS}")
    try:
        result = report(Settings().data_dir, days=args.days)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        print(json.dumps({"error": "Spotify request history unavailable"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
