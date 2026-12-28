"""The numbers on the Analytics page. They come from the app's own data, so they are as new
as the last sync and cost no request to any service.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from music_brain.config import Settings
from music_brain.constants import PROVIDERS
from music_brain.db import Database, table_counts
from music_brain.matching.queries import overlap_counts
from music_brain.playlist_sync import likes
from music_brain.sync_status import last_worked


def library_report(settings: Settings, db: Database) -> dict[str, Any]:
    songs: dict[str, set[str]] = {provider: set() for provider in PROVIDERS}
    with db.connect() as conn:
        conn.execute("BEGIN")
        counts = table_counts(conn)
        # Linked releases are one song.
        for song, provider in conn.execute(
            "SELECT DISTINCT COALESCE(g.group_id, m.canonical_id), m.provider "
            "FROM track_provider_map AS m "
            "LEFT JOIN recording_group_members AS g USING (canonical_id) "
            "WHERE m.status = 'active'"
        ):
            songs[provider].add(song)
        liked = _liked(conn)
    return {
        "synced_at": last_worked(settings),
        "songs": counts["tracks"],
        "liked": counts["likes"],
        "playlists": counts["playlists"],
        "services": overlap_counts(songs),
        "likes": liked,
        "waiting": _waiting(settings.data_dir / "playlist-sync"),
    }


def _liked(conn: sqlite3.Connection) -> dict[str, int] | None:
    """The liked songs on each service, or None before likes sync per song."""
    synced = likes.load(conn)
    if synced is None:
        return None
    states = synced[1]
    group = dict(conn.execute("SELECT canonical_id, group_id FROM recording_group_members"))
    found = {
        provider: {
            group.get(entry.cid, entry.cid) if entry.cid else entry.handle
            for entry in (states[provider].entries if provider in states else ())
        } for provider in PROVIDERS
    }
    return {
        **{provider: len(songs) for provider, songs in found.items()},
        "all_three": len(set.intersection(*found.values())),
    }


def _waiting(root: Path) -> dict[str, int]:
    """Songs in likes and playlists that the last search on each service left without a match."""
    waiting: dict[str, int] = {}
    for folder in sorted(root.glob("*-find"), reverse=True):
        try:
            services = json.loads((folder / "receipt.json").read_text())["services"]
        except (OSError, ValueError, KeyError):
            continue  # Just being written, or just cleaned up.
        for provider in PROVIDERS:
            search = services.get(provider) or {}
            if provider not in waiting and "waiting" in search:
                waiting[provider] = search["waiting"] - sum(
                    len(search.get(kind) or ()) for kind in ("bound", "linked")
                )
        if len(waiting) == len(PROVIDERS):
            break
    return waiting
