"""Songs that only the owner can take off a playlist on some service.

Apple Music lets the app remove a store song, but not the owner's own file, nor a song that is
there twice. Once such a song has left the playlist elsewhere, the sync owes the removal there
for good. Review asks the owner to make it, and the card goes away when a sync no longer finds
the song. If the owner leaves it there instead, the next sync forgets what it owes, as after
"keep" for a big clean-up. That is for all services, so the card waits until the others are done.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict

from music_brain.db import utcnow
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import CopyState, choose_removals

OPEN = {
    "spotify": "https://open.spotify.com/playlist/",
    "apple": "https://music.apple.com/library/playlist/",
    "ytm": "https://music.youtube.com/playlist?list=",
}


class LeaveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leave: bool  # False takes it back
    songs: list[str]  # What the card showed. A sync may have changed it since.


def cards(conn) -> list[dict[str, Any]]:
    """What Review shows for each playlist and service."""
    copies = _owing(conn)
    if not copies:
        return []
    ident = Identity(conn)
    left = {tuple(row) for row in conn.execute(
        "SELECT playlist_id, canonical_id FROM clean_up_answers WHERE answer='keep'"
    )}
    return [
        {
            "playlist_id": pid, "name": name, "provider": provider, "url": OPEN[provider] + remote,
            "songs": [ident.label(cid) for cid in songs],
            "left": all((pid, cid) in left for cid in songs),
        }
        for pid, name, provider, remote, songs in _stuck(copies, ident)
    ]


def leave(conn, playlist_id: str, provider: str, body: LeaveIn) -> bool:
    """Save it for the next sync. The caller holds the job lock. False if other songs wait."""
    ident = Identity(conn)
    songs = [
        cid for pid, _, service, _, stuck in _stuck(_owing(conn), ident)
        if (pid, service) == (playlist_id, provider) for cid in stuck
    ]
    if not songs or [ident.label(cid) for cid in songs] != body.songs:
        return False
    conn.executemany(
        "DELETE FROM clean_up_answers WHERE playlist_id=? AND canonical_id=?",
        [(playlist_id, cid) for cid in songs],
    )
    if body.leave:
        conn.executemany(
            "INSERT INTO clean_up_answers (playlist_id, canonical_id, answer, answered_at) "
            "VALUES (?, ?, 'keep', ?)", [(playlist_id, cid, utcnow()) for cid in songs],
        )
    return True


def _owing(conn) -> list[tuple]:
    return conn.execute(
        """SELECT playlist_id, name, provider, remote_id, state_json FROM playlist_sync_copies
           JOIN playlists USING (playlist_id)
           WHERE deleted_at IS NULL AND json_extract(state_json, '$.owed') != '{}'
           ORDER BY name COLLATE NOCASE, provider"""
    ).fetchall()


def _stuck(copies: list[tuple], ident: Identity) -> list[tuple]:
    """Each playlist on a service with the owed songs that the app can't take off there."""
    found = []
    unfinished = set()  # The sync itself still has to take these off some service.
    for pid, name, provider, remote, raw in copies:
        state = CopyState.load(remote, json.loads(raw))
        known = [entry for entry in state.entries if entry.cid]
        asked = {ident.key(cid) for cid in state.parked}  # a big clean-up, which has its own card
        songs = []
        for cid, stay in sorted(state.owed.items()):
            key = ident.key(cid)
            surplus = sum(ident.key(entry.cid) == key for entry in known) - stay
            if surplus <= 0:
                continue
            if key not in asked and choose_removals(
                provider, known, state.entries, key, surplus, ident.key, {cid}
            )[1]:
                songs.append(cid)
            else:
                unfinished.add((pid, key))
        found.append((pid, name, provider, remote, songs))
    waiting = [
        (*copy, [cid for cid in songs if (copy[0], ident.key(cid)) not in unfinished])
        for *copy, songs in found
    ]
    return [copy for copy in waiting if copy[-1]]
