"""Local sync planning and durable allowance for optional Spotify requests.

Every optional job must charge the canonical database before sending a request. A
failed or interrupted request still spends its units. Reads for membership,
safety checks and writes do not use this allowance. The separate request
history covers all jobs, including optional work, so never add the two totals.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from music_brain.config import Settings
from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow
from music_brain.spotify_history import read_history

LIMIT = 600
JOBS = ("backfill", "album", "routine", "review")
# Local estimates. Spotify does not publish an exact quota.
TARGET = 900
# A scheduled sync reads until here. The last requests of a day are for writes.
READS = TARGET - 20
# Reserve capacity for syncs and writes after optional searches stop.
SEARCHES = 800
DAY = 86_400
PT = ZoneInfo("America/Los_Angeles")


def _instant(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class _Capacity:
    source: str
    used: int | None = None
    partial: bool = True
    next_eligible_pt: str | None = None

    def report(self) -> dict:
        needed = TARGET - READS
        return {
            "defer": self.used is not None and self.used + needed > TARGET,
            "used": self.used,
            "target": TARGET,
            "reserve": needed,
            "history_available": self.used is not None,
            "history_partial": self.partial,
            "history_source": self.source,
            "next_eligible_pt": self.next_eligible_pt,
        }
    def optional_headroom(self) -> int:
        if self.used is None:
            return 0 if self.source == "unavailable" else LIMIT
        return max(0, SEARCHES - self.used)


def _capacity(data_dir: Path, now: datetime) -> _Capacity:
    end = now.timestamp()
    cutoff = end - DAY

    def read(conn: sqlite3.Connection | None) -> _Capacity:
        if conn is None:
            return _Capacity("missing")
        first = conn.execute(
            "SELECT min(started_at) FROM spotify_requests WHERE started_at <= ?", (end,)
        ).fetchone()[0]
        if first is None:
            return _Capacity("empty")
        # OAuth already costs zero. Include retries, failures and pending attempts.
        used, minimum = conn.execute(
            """SELECT coalesce(sum(units), 0), min(units) FROM spotify_requests
               WHERE started_at > ? AND started_at <= ?""",
            (cutoff, end),
        ).fetchone()
        if type(used) is not int or (minimum is not None and minimum < 0):
            raise ValueError("Invalid Spotify request units")
        excess = used - READS
        partial = first > cutoff
        attempts = conn.execute(
            """SELECT started_at, units FROM spotify_requests
               WHERE started_at > ? AND started_at <= ? ORDER BY started_at""",
            (cutoff, end),
        ).fetchall()
        eligible = None
        if excess > 0:
            for started, units in attempts:
                excess -= units
                if excess <= 0:
                    eligible = datetime.fromtimestamp(started + DAY, PT).isoformat()
                    break
        return _Capacity("available", used, partial, eligible)

    try:
        return read_history(data_dir, read)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return _Capacity("unavailable")


def routine_capacity(db: Database) -> dict:
    """Read total Spotify usage for the rolling day."""
    return _capacity(db.db_path.parent, datetime.fromisoformat(utcnow())).report()


def _deadline(raw: str | None) -> datetime | None:
    return None if raw is None else _instant(raw)


@dataclass(frozen=True)
class _State:
    generation: int
    gate_until: datetime | None
    cooldown_until: datetime | None
    now: datetime
    connected: bool

    @property
    def cooling_down(self) -> bool:
        return self.cooldown_until is not None and self.cooldown_until > self.now

    @property
    def recoverable(self) -> bool:
        return self.gate_until is not None and self.gate_until <= self.now and not self.cooling_down

    @property
    def cutoff(self) -> str:
        return (self.now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def available(self, used: int, capacity: _Capacity) -> int:
        if self.cooling_down or self.gate_until is not None:
            return 0
        return min(max(0, LIMIT - used), capacity.optional_headroom())


def _state(conn: sqlite3.Connection) -> _State:
    row = conn.execute(
        """SELECT generation, gate_until, catalog_cooldown_until,
                  auth_status='connected' AND coalesce(last_error,'')=''
           FROM spotify_budget_state CROSS JOIN provider_accounts
           WHERE id=1 AND provider='spotify'"""
    ).fetchone()
    if row is None:
        raise ValueError("Missing Spotify budget state")
    return _State(
        row[0], _deadline(row[1]), _deadline(row[2]), datetime.fromisoformat(utcnow()), bool(row[3])
    )


def _usage(conn: sqlite3.Connection, state: _State) -> dict[str, int]:
    totals = dict.fromkeys(JOBS, 0)
    totals.update(
        conn.execute(
            """SELECT job, sum(units) FROM spotify_optional_charges
           WHERE charged_at > ? GROUP BY job""",
            (state.cutoff,),
        )
    )
    return totals


def _available(conn: sqlite3.Connection, db: Database, state: _State) -> int:
    used = sum(_usage(conn, state).values())
    return state.available(used, _capacity(db.db_path.parent, state.now))


def remaining(db: Database, job: str) -> int:
    """Shared headroom. Only a successful charge reserves any of it."""
    if job not in JOBS:
        return 0
    try:
        with db.connect() as conn:
            conn.execute("BEGIN")
            return _available(conn, db, _state(conn))
    except (sqlite3.Error, ValueError, TypeError):
        return 0


def charge(db: Database, job: str, units: int) -> bool:
    """Serialize check and debit across workers, and commit before returning."""
    if job not in JOBS or type(units) is not int or not 1 <= units <= LIMIT:
        return False
    try:
        with db.transaction(immediate=True) as conn:
            state = _state(conn)
            if units > _available(conn, db, state):
                return False
            conn.execute(
                "DELETE FROM spotify_optional_charges WHERE charged_at <= ?", (state.cutoff,)
            )
            conn.execute(
                "INSERT INTO spotify_optional_charges(charged_at, job, units) VALUES (?, ?, ?)",
                (utcnow(), job, units),
            )
        return True
    except (sqlite3.Error, ValueError, TypeError):
        return False


@dataclass(frozen=True)
class RecoverySnapshot:
    """Keep the generation even without a gate so a short cooldown is detectable."""

    generation: int | None
    recoverable: bool = False
    hold: str | None = None

    @property
    def eligible_generation(self) -> int | None:
        return self.generation if self.recoverable else None


def _recovery_snapshot(state: _State) -> RecoverySnapshot:
    held = state.gate_until is not None and not state.recoverable
    return RecoverySnapshot(
        state.generation, state.recoverable, "cooldown_at_start" if held else None
    )


def recovery_snapshot(db: Database) -> RecoverySnapshot:
    try:
        with db.connect() as conn:
            return _recovery_snapshot(_state(conn))
    except (sqlite3.Error, ValueError, TypeError):
        return RecoverySnapshot(None, hold="budget_state_unavailable")


def try_finish_recovery(db: Database, generation: int) -> str | None:
    """Release the original gate atomically, returning a fixed reason on failure."""
    try:
        with db.transaction(immediate=True) as conn:
            state = _state(conn)
            if not state.recoverable or state.generation != generation:
                return "spotify_hold_changed"
            # A provider can disconnect or enter cooldown during the final
            # live pass, after the routine assembled its list of writers.
            active = {
                provider
                for provider, deadline in conn.execute(
                    """SELECT provider, catalog_cooldown_until FROM provider_accounts
                       WHERE auth_status='connected' AND coalesce(last_error, '')=''"""
                )
                if deadline is None or _deadline(deadline) <= state.now
            }
            if active != set(PROVIDERS):
                return "provider_unavailable_at_finish"
            conn.execute("UPDATE spotify_budget_state SET gate_until=NULL WHERE id=1")
        return None
    except (sqlite3.Error, ValueError, TypeError):
        return "budget_state_unavailable"


def main() -> int:
    """Report the same rolling window without initializing or pruning the database."""
    settings = Settings()
    uri = settings.db_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("BEGIN")
            state = _state(conn)
            usage = _usage(conn, state)
            capacity = _capacity(settings.data_dir, state.now)
    except (sqlite3.Error, ValueError, TypeError):
        print(json.dumps({"available": 0, "error": "Spotify budget unavailable"}))
        return 1

    def pacific(value: datetime | None) -> str | None:
        return value.astimezone(PT).isoformat() if value else None

    used = sum(usage.values())
    print(
        json.dumps(
            {
                "limit": LIMIT,
                "used_24h": used,
                "used_24h_by_job": usage,
                "available": state.available(used, capacity),
                "routine_available": state.available(used, capacity),
                "routine_capacity": capacity.report(),
                "gate": state.gate_until is not None,
                "gate_until_pt": pacific(state.gate_until),
                "cooldown": state.cooling_down,
                "cooldown_until_pt": pacific(state.cooldown_until),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
