"""What the automatic sync did, when it runs next, and what needs the user.

The Activity page uses the receipt of each run, saved logins and the state of the timer.
"""

import json
import os
import shutil
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from music_brain.config import Settings
from music_brain.constants import PROVIDERS
from music_brain.db import Database
from music_brain.playlist_sync import clean_ups
from music_brain.playlist_sync.model import LIKES
from music_brain.spotify_budget import TARGET, routine_capacity

TIMER, SERVICE = "music-brain-sync.timer", "music-brain-sync.service"
NAMES = {"spotify": "Spotify", "apple": "Apple Music", "ytm": "YouTube Music"}
SHOWN = timedelta(hours=24)
# Syncs start two hours apart, and the next one usually makes up for a failure. So this
# is two in a row that did not work, with room for a long run.
STOPPED_AFTER = timedelta(hours=5)
# A service that limits the app's requests can take most of a day. That ends by itself.
LIMITED_AFTER = timedelta(hours=24)
# Every sync first saves a copy of the database, so this still leaves room for several.
LOW_DISK = 10**9
WORKED = ("applied", "applied_with_errors")


def overview(settings: Settings, db: Database, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    units = _units()
    timer, service = units.get(TIMER, {}), units.get(SERVICE, {})
    started = _iso(_unix(service.get("InactiveExitTimestamp")))
    running = service.get("ActiveState") == "activating"
    failed = not running and service.get("Result", "success") != "success"
    off = bool(timer) and timer.get("ActiveState") != "active"
    with db.connect() as conn:
        signed_in = {
            provider for provider, status in conn.execute(
                "SELECT provider, auth_status FROM provider_accounts"
            ) if status in ("connected", "configured")
        }
        unanswered = [item for item in clean_ups.held(conn) if not item.answer]

    runs: list[dict[str, Any]] = []
    latest = worked_at = ended = None
    synced: dict[str, datetime] = {}
    for ended, receipt in _receipts(settings.data_dir / "playlist-sync"):
        recent = now - ended < SHOWN
        if recent or not runs:
            runs.append(_run(ended, receipt))
        if receipt.get("status") in WORKED:
            if latest is None:
                latest, worked_at = receipt, ended
            for provider in PROVIDERS:
                if provider not in synced and _synced(receipt, provider):
                    synced[provider] = ended
        if latest and not recent and signed_in <= synced.keys():
            break

    problems = []
    free = shutil.disk_usage(settings.data_dir).free
    if free < LOW_DISK:
        problems.append(_low_disk(free))
    if latest is not None:
        missing = latest.get("provider_holds") or {}
        problems += [
            _signed_out(p) for p in PROVIDERS
            if p not in signed_in and missing.get(p) != "connector_not_included"
        ]
        problems += _held(unanswered)
        problems += _same_name(latest)
        if now - worked_at > STOPPED_AFTER:
            problems.append(_stopped(worked_at, off))
        else:
            holds = latest.get("provider_holds") or {}
            for provider in PROVIDERS:
                if provider not in signed_in or str(holds.get(provider)).startswith("auth_"):
                    continue  # Signed out, or signed in again and waiting for the next sync.
                since, limited = synced.get(provider, ended), _limited(latest, provider)
                if now - since > (LIMITED_AFTER if limited else STOPPED_AFTER):
                    problems.append(_stuck(provider, since, limited))
    return {
        "running_since": started if running else None,
        "off": off,
        "next_at": _iso(_timer_time(timer.get("NextElapseUSecRealtime"))),
        # The latest run, if it failed. It may not have got as far as leaving a receipt.
        "failed_at": started if failed else None,
        "runs": runs,
        "problems": problems,
    }


def last_worked_in(data_dir: Path) -> str | None:
    """When the last automatic sync that worked ended."""
    for ended, receipt in _receipts(data_dir / "playlist-sync"):
        if receipt.get("status") in WORKED:
            return _iso(ended)
    return None


def last_worked(settings: Settings) -> str | None:
    """When the last automatic sync that worked ended."""
    return last_worked_in(settings.data_dir)


def spotify_requests(db: Database) -> dict[str, int] | None:
    """The requests to Spotify in the last 24 hours and the limit that the app keeps to."""
    try:
        used = routine_capacity(db)["used"]
    except sqlite3.Error:
        return None
    return None if used is None else {"used": used, "limit": TARGET}


def _low_disk(free: int) -> dict[str, Any]:
    return {
        "key": "disk",
        "title": "The server is almost out of space",
        "text": f"Only {free / 1e9:.1f} GB is left. Free up disk space to keep syncing.",
        "link": "#live",
    }


def _signed_out(provider: str) -> dict[str, Any]:
    name = NAMES[provider]
    return {
        "key": f"sign_in:{provider}",
        "title": f"{name} needs a new sign-in",
        "text": f"{name} no longer lets Music Brain in, so nothing syncs there. The other "
                "services keep going. The first sync after you sign in again catches up.",
        "link": f"#setup/{provider}",
    }


def _stopped(worked_at: datetime, off: bool) -> dict[str, Any]:
    return {
        "key": "stopped",
        "title": "Your music has stopped syncing",
        "text": f"The last sync that worked was on {_when(worked_at)}. " + (
            "The automatic sync is switched off." if off else
            "Music Brain keeps trying, but this probably needs a fix."
        ),
        "link": "#live",
    }


def _stuck(provider: str, since: datetime, limited: bool) -> dict[str, Any]:
    name = NAMES[provider]
    outlook = (
        f"{name} limits how much Music Brain may ask, so this should end by itself."
        if limited else "Music Brain keeps trying, but this probably needs a fix."
    )
    return {
        "key": f"stuck:{provider}",
        "title": f"{name} is not syncing properly",
        "text": f"No sync has fully worked there since {_when(since)}. The other services keep "
                f"going. {outlook}",
        "link": "#live",
    }


def _held(lists: list[clean_ups.Held]) -> list[dict[str, Any]]:
    """Removals over the safety limits. They wait for the owner's answer in Review."""
    if not lists:
        return []
    songs = sum(len(item.songs) for item in lists)
    return [{
        "key": "held:" + ",".join(sorted(item.playlist_id for item in lists)),
        "title": "A big clean-up needs your answer",
        "text": f"{_songs(songs)} gone from one service and still on another. The sync takes "
                "out only a few at a time by itself. Say in Review whether they should go "
                "everywhere or come back.",
        "link": "#review",
        "lists": [f"{item.name}: {len(item.songs)}" for item in lists],
    }]


def _same_name(receipt: dict) -> list[dict[str, Any]]:
    """New playlists that stay out because of their names."""
    problems = []
    for key, reasons, title, text in (
        ("same_name", ("spotify_name_taken", "same_name"),
         "A new playlist has the same name as another one",
         "Music Brain can't tell whether they are the same playlist, so the new one does "
         "not sync. Give it another name and it will."),
        ("name_without_letters", ("name_without_letters",),
         "A new playlist needs a letter or a number in its name",
         "Music Brain tells playlists apart by their names, and emoji or signs alone are not "
         "enough for that. Add a letter or a number and it will sync."),
    ):
        waiting = {
            item["playlist_id"]: item["name"] for item in receipt.get("not_adopted") or ()
            if item.get("reason") in reasons
        }
        if waiting:
            problems.append({
                "key": f"{key}:" + ",".join(sorted(waiting)),
                "title": title,
                "text": text,
                "link": "#live",
                "lists": sorted(set(waiting.values())),
            })
    return problems


def _songs(count: int) -> str:
    return "1 song is" if count == 1 else f"{count} songs are"


def _run(ended: datetime, receipt: dict) -> dict[str, Any]:
    sent = receipt.get("sent") or {}
    worked = receipt.get("status") in WORKED

    skipped, errors = receipt.get("write_skipped") or [], receipt.get("write_errors") or []
    # A removal that was skipped is one song. The other kinds leave out the whole list.
    left_out = {_copy(x) for x in skipped if x.get("action") != "remove"}
    partly = {_copy(x) for x in skipped + errors}
    return {
        "started_at": receipt.get("started_at"),
        "finished_at": _iso(ended),
        "worked": worked,
        "waiting": bool(skipped or errors),
        "services": {
            p: {
                "reached": _read(receipt, p),
                "added": sent.get(f"{p}_add", 0),
                "removed": sent.get(f"{p}_remove", 0),
            } for p in PROVIDERS
        },
        # The receipt lists what was planned. A run that broke off did not send all of it.
        "changes": [
            {
                "name": item["name"], "provider": provider,
                "added": copy.get("add") or [], "removed": copy.get("remove") or [],
                "partly": (item["playlist_id"], provider) in partly,
            }
            for item in receipt.get("details") or () for provider, copy in item["copies"].items()
            if worked and (copy.get("add") or copy.get("remove"))
            and (item["playlist_id"], provider) not in left_out
        ],
    }


def _copy(entry: dict) -> tuple[str, str]:
    return entry["playlist_id"], entry["provider"]


def _states(receipt: dict) -> dict[str, int]:
    """How many lists were read how, such as ``apple:complete`` or ``ytm:failed:ytm_pages``."""
    return (receipt.get("reads") or {}).get("statuses") or {}


def _read(receipt: dict, provider: str) -> bool:
    """Whether most of the lists on this service could be read."""
    lists: Counter[bool] = Counter()
    for state, count in _states(receipt).items():
        service, status, *_ = state.split(":")
        if service == provider:
            lists[status != "failed"] += count
    return lists[True] > lists[False]


def _synced(receipt: dict, provider: str) -> bool:
    """Whether the sync worked there: the likes too, and not every change was refused."""
    likes = [d["copies"] for d in receipt.get("details") or () if d["playlist_id"] == LIKES]
    if any(copies.get(provider, {}).get("status") == "failed" for copies in likes):
        return False
    refused = {
        e["playlist_id"] for e in receipt.get("write_errors") or () if e["provider"] == provider
    }
    sent = receipt.get("sent") or {}
    accepted = sent.get(f"{provider}_add") or sent.get(f"{provider}_remove")
    # One playlist that fails can be about a single song.
    return _read(receipt, provider) and (len(refused) < 2 or bool(accepted))


def _limited(receipt: dict, provider: str) -> bool:
    """Whether the service, or our own limit for it, held this sync back."""
    reasons = {f"{provider}:failed:{why}" for why in ("spotify_budget", "rate_limited")}
    return (receipt.get("provider_holds") or {}).get(provider) == "cooldown" or bool(
        reasons & _states(receipt).keys()
    )


def _receipts(root: Path) -> Iterator[tuple[datetime, dict]]:
    """The automatic syncs, newest first. The folder's name says when each one ended."""
    for folder in sorted(root.glob("*-routine"), reverse=True):
        try:
            ended = datetime.strptime(folder.name, "%Y%m%dT%H%M%S.%fZ-routine")
            receipt = json.loads((folder / "receipt.json").read_text())
        except (OSError, ValueError):
            continue  # Just being written, or just cleaned up.
        yield ended.replace(tzinfo=UTC), receipt


def _units() -> dict[str, dict[str, str]]:
    """The timer and the sync as systemd sees them. Empty where they are not installed."""
    fields = "Id,LoadState,ActiveState,Result,NextElapseUSecRealtime,InactiveExitTimestamp"
    try:
        shown = subprocess.run(
            ["systemctl", "show", "--timestamp=unix", "-p", fields, TIMER, SERVICE],
            capture_output=True, text=True, timeout=5, check=True,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    units = [
        dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        for block in shown.split("\n\n")
    ]
    return {unit["Id"]: unit for unit in units if unit.get("LoadState") == "loaded"}


def _timer_time(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value or "", "%a %Y-%m-%d %H:%M:%S UTC").replace(tzinfo=UTC)
    except ValueError:
        return None


def _unix(value: str | None) -> datetime | None:
    seconds = (value or "").removeprefix("@")
    return datetime.fromtimestamp(int(seconds), UTC) if seconds.isdigit() else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _when(value: datetime) -> str:
    return value.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%a, %b %-d at %-I:%M %p PT")
