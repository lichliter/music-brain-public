from datetime import UTC, date, datetime, timedelta

from music_brain.db import utcnow

from .base import Batch, SourceError, schema_event

ROOT = "https://api.data.jambase.com/v3"
LIMIT = "JamBase quota safety limit reached"


def usage(db):
    with db.connect() as conn:
        row = conn.execute(
            """SELECT period_key,period_end,calls,remaining FROM concert_api_usage
            WHERE source='jambase' ORDER BY rowid DESC LIMIT 1"""
        ).fetchone()
    return dict(row) if row else {"calls": 0, "remaining": None}


def _overlap_since(since: str) -> str:
    dt = datetime.fromisoformat(since)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt.astimezone(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


class JamBase:
    name = "jambase"

    def __init__(self, db, client, api_key):
        self.db, self.client = db, client
        self.headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "MusicBrain/1.0"}

    def reserve(self):
        # Persist the reservation even if the response never arrives.
        with self.db.transaction(immediate=True) as conn:
            if not conn.execute(
                """UPDATE concert_api_usage SET calls=calls+1,
                remaining=remaining-1 WHERE source='jambase' AND period_key=?
                AND calls<? AND (remaining IS NULL OR remaining>?)""",
                (self.period, self.budget, self.buffer),
            ).rowcount:
                raise SourceError(LIMIT)

    async def request(self, path, params=None):
        response = await self.client.get(
            ROOT + path, headers=self.headers, params=params, follow_redirects=False
        )
        response.raise_for_status()
        return response.json()

    async def get(self, path, params=None):
        now = datetime.now(UTC)
        if (
            self.pages >= 10
            or (self.end and now >= self.end)
            or (self.fallback and self.period != utcnow()[:7])
        ):
            await self.preflight(self.settings)
        self.reserve()
        self.pages += 1
        return await self.request(path, params)

    async def preflight(self, settings):
        # The subscription period need not begin on the first of the month.
        quota = await self.request("/quota")
        left = quota["remainingCalls"]
        limit = quota.get("quota", 1000)
        if type(left) is not int or type(limit) is not int or not 0 <= left <= limit:
            raise SourceError("Invalid JamBase quota")
        self.settings = settings
        self.budget = settings["jambase_monthly_budget"]
        self.buffer = max(1, limit - self.budget)
        self.pages = 0
        self.fallback = not quota.get("periodStart")
        self.period = quota.get("periodStart") or utcnow()[:7]
        end = quota.get("periodEnd")
        self.end = datetime.fromisoformat(end) if end else None
        if self.end and not self.end.tzinfo:
            self.end = self.end.replace(tzinfo=UTC)
        if self.end and self.end <= datetime.now(UTC):
            raise SourceError(LIMIT)
        # Never restore ambiguous reservations from a stale remote reading.
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO concert_api_usage(source,period_key,period_end,remaining)
                VALUES ('jambase',?,?,?)
                ON CONFLICT(source,period_key) DO UPDATE SET
                period_end=excluded.period_end, remaining=min(remaining,excluded.remaining)""",
                (self.period, end, left),
            )
        if left <= self.buffer or quota.get("overageCalls", 0):
            raise SourceError(LIMIT)

    async def metros(self, settings, page=1):
        """Read the metro directory with the same safeguards as an event page."""
        await self.preflight(settings)
        return await self.get("/geographies/metros", {"perPage": 100, "page": page})

    async def fetch(self, settings, start, end, full):
        await self.preflight(settings)
        args = {"perPage": 100}
        if metro := settings["jambase_metro_id"]:
            args["geoMetroId"] = metro
        else:
            args.update(
                geoLatitude=settings["latitude"],
                geoLongitude=settings["longitude"],
                geoRadiusAmount=settings["radius_miles"],
                geoRadiusUnits="mi",
            )
        since = settings["jambase_since"]
        through = settings["jambase_through"]
        last_full = settings.get("jambase_full_at")
        replace = (
            full
            or not since
            or not through
            or through < start
            or not last_full
            or datetime.fromisoformat(last_full) <= datetime.now(UTC) - timedelta(days=60)
        )
        windows = [(start, end, None)] if replace else [(start, min(through, end), since)]
        # Already-announced events entering the horizon won't have been modified.
        if not replace and through < end:
            windows.append(
                ((date.fromisoformat(through) + timedelta(days=1)).isoformat(), end, None)
            )
        events, deleted = [], []
        for begin, finish, modified in windows:
            params = dict(args, eventDateFrom=begin, eventDateTo=finish)
            if modified:
                params["dateModifiedFrom"] = _overlap_since(modified)
            page = 1
            while True:
                data = await self.get("/events", dict(params, page=page))
                if modified:
                    removals = data.get("removals")
                    if isinstance(removals, dict) and removals.get("complete") is False:
                        return await self.fetch(settings, start, end, full=True)
                rows = data["events"]
                if not isinstance(rows, list):
                    raise SourceError("Invalid JamBase response")
                for row in rows:
                    if row.get("deletionStatus") or row.get("deletedAt") or row.get("mergedInto"):
                        identifier = row.get("identifier") or row.get("@id") or row.get("id")
                        if not identifier:
                            raise SourceError("Missing JamBase deletion identifier")
                        deleted.append(str(identifier))
                    else:
                        events.append(schema_event(row))
                pages = data.get("pagination", {}).get("totalPages")
                last_page = page >= pages if pages is not None else len(rows) < 100
                if last_page:
                    break
                if not rows:
                    raise SourceError("Incomplete JamBase results")
                page += 1
        return Batch(events, replace, deleted_ids=deleted)
