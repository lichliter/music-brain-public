"""Big clean-ups: removals over the safety limits, and what the owner decided about them.

The sync parks such removals and leaves the songs alone. Review asks about them once per
list. After "remove", the next sync takes them out wherever they still are. After "keep", it
puts them back where they are gone. Only the sync changes what is known about a list. Until
it has run, an answer waits in ``clean_up_answers`` and can be taken back.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from music_brain.db import utcnow
from music_brain.playlist_sync import likes
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import (
    LIKES,
    PROVIDERS,
    CopyPlan,
    CopyState,
    Op,
    PlaylistPlan,
    Want,
)

Answer = Literal["remove", "keep"]
# The answer for each recording of a list.
type Decisions = Mapping[str, Mapping[str, Answer]]


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str  # which songs the owner saw, in case a sync has changed them since
    answer: Answer | None  # nothing takes the answer back


class Changed(Exception):
    """Other songs wait there now."""


@dataclass
class Held:
    """The parked removals of one list."""

    playlist_id: str
    name: str
    mirror: bool
    songs: dict[str, set[str]]  # the releases of each recording
    answer: Answer | None

    @property
    def releases(self) -> list[str]:
        return sorted(set().union(*self.songs.values()))

    @property
    def revision(self) -> str:
        return hashlib.sha256(json.dumps(self.releases).encode()).hexdigest()[:16]


def held(conn) -> list[Held]:
    """Every list with parked removals. A new one among them opens the question again."""
    parked: dict[tuple[str, str, bool], set[str]] = defaultdict(set)
    for pid, name, mirror, songs in conn.execute(
        """SELECT playlist_id, name, sync_mode = 'from_ytm', json_extract(state_json, '$.parked')
           FROM playlist_sync_copies JOIN playlists USING (playlist_id) WHERE deleted_at IS NULL
           UNION ALL SELECT ?, ?, 0, json_extract(state_json, '$.parked')
           FROM likes_sync WHERE part != 'desired' ORDER BY 2 COLLATE NOCASE""",
        (LIKES, likes.NAME),
    ):
        parked[pid, name, bool(mirror)].update(json.loads(songs or "{}"))
    if not any(parked.values()):
        return []
    group = dict(conn.execute("SELECT canonical_id, group_id FROM recording_group_members"))
    given = {(pid, cid): answer for pid, cid, answer in conn.execute(
        "SELECT playlist_id, canonical_id, answer FROM clean_up_answers"
    )}
    found = []
    for (pid, name, mirror), cids in parked.items():
        if not cids:
            continue
        songs = defaultdict(set)
        for cid in cids:
            songs[group.get(cid, cid)].add(cid)
        answers = {given.get((pid, cid)) for cid in cids}
        found.append(Held(
            pid, name, mirror, dict(songs), answers.pop() if len(answers) == 1 else None,
        ))
    return found


def cards(conn) -> list[dict[str, Any]]:
    """What Review shows: the songs, which services still have them, and the answer so far."""
    waiting = held(conn)
    if not waiting:
        return []
    ident = Identity(conn)
    found = []
    for item in waiting:
        songs = {ident.key(cid): cid for cid in item.releases}
        # Where they stand in each copy. The card lists them in that order.
        places: dict[str, dict[str, int]] = {}
        for provider, state in _states(conn, item.playlist_id).items():
            rows = [ident.key(e.cid) if e.cid else None for e in state.entries]
            places[provider] = {k: i for i, k in enumerate(rows) if k in songs}
        order = {k: i for spots in places.values() for k, i in spots.items()}
        found.append({
            "playlist_id": item.playlist_id, "name": item.name, "mirror": item.mirror,
            "revision": item.revision, "answer": item.answer,
            "still_on": [p for p in PROVIDERS if places.get(p)],
            "gone_from": [p for p in PROVIDERS if places.get(p) == {}],
            "songs": [
                ident.label(songs[k])
                for k in sorted(songs, key=lambda k: (order.get(k, len(order)), k))
            ],
        })
    return found


def save_answer(conn, playlist_id: str, body: AnswerIn) -> None:
    """The caller holds the job lock, so that no sync is just acting on an older answer."""
    item = next((item for item in held(conn) if item.playlist_id == playlist_id), None)
    if item is None or item.revision != body.revision:
        raise Changed
    conn.executemany(
        "DELETE FROM clean_up_answers WHERE playlist_id=? AND canonical_id=?",
        [(playlist_id, cid) for cid in item.releases],
    )
    if body.answer:
        conn.executemany(
            "INSERT INTO clean_up_answers (playlist_id, canonical_id, answer, answered_at) "
            "VALUES (?, ?, ?, ?)",
            [(playlist_id, cid, body.answer, utcnow()) for cid in item.releases],
        )


def decisions(conn, ident: Identity, *, forget: bool) -> Decisions:
    """The answers that a sync still has to act on.

    One is settled once no copy has its song parked or owed. ``forget`` deletes those, or they
    would count again if the owner removes the song another time.
    """
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clean_up_answers'"
    ).fetchone():
        return {}  # A preview may read a database from before migration 32.
    waiting: dict[str, set[str]] = {}
    found: dict[str, dict[str, Answer]] = defaultdict(dict)
    for pid, cid, answer in conn.execute(
        "SELECT playlist_id, canonical_id, answer FROM clean_up_answers"
    ).fetchall():
        if pid not in waiting:
            waiting[pid] = {
                ident.key(due) for state in _states(conn, pid).values()
                for due in (*state.parked, *state.owed)
            }
        if ident.key(cid) in waiting[pid]:
            found[pid][ident.key(cid)] = answer
        elif forget:
            conn.execute(
                "DELETE FROM clean_up_answers WHERE playlist_id=? AND canonical_id=?", (pid, cid),
            )
    return dict(found)


def set_aside(
    decided: Decisions, plans: Iterable[PlaylistPlan], ident: Identity
) -> list[tuple[CopyPlan, list[Op]]]:
    """Take the removals that the owner approved out of the plans, and return them by copy.

    A copy that could not be read stops waiting as well. It still owes them, and they go out
    once it can be read again.
    """
    found = []
    for plan in plans:
        songs = {k for k, answer in decided.get(plan.playlist_id, {}).items() if answer == "remove"}
        for provider, copy in plan.copies.items():
            state = plan.states.get(provider)
            if state is None or not songs:
                continue
            state.parked = {
                cid: n for cid, n in state.parked.items() if ident.key(cid) not in songs
            }
            split: dict[bool, list[Op]] = {True: [], False: []}
            for op in copy.removes:
                split[op.cid is not None and ident.key(op.cid) in songs].append(op)
            copy.removes = split[False]
            found.append((copy, split[True]))
    return found


def put_back(
    decided: Decisions, playlist_id: str, desired: dict[str, Want],
    states: Mapping[str, CopyState], ident: Identity,
) -> None:
    """Want the songs again that the owner keeps. The plan then adds them where they are gone.

    Each comes back once, even if a copy still holds it twice from old times.
    """
    wanted = {ident.key(cid) for cid in desired}  # One that came back since is among them.
    for k, answer in decided.get(playlist_id, {}).items():
        if answer != "keep":
            continue
        found = next(
            ((provider, cid) for provider, state in states.items()
             for cid in sorted(state.parked) if ident.key(cid) == k),
            None,
        )
        if found and k not in wanted:
            provider, cid = found
            row = next((e for e in states[provider].entries if e.cid == cid), None)
            desired[cid] = Want(1, provider, row and row.catalog, k)
        for state in states.values():
            state.owed = {cid: n for cid, n in state.owed.items() if ident.key(cid) != k}
            state.parked = {cid: n for cid, n in state.parked.items() if ident.key(cid) != k}


def _states(conn, playlist_id: str) -> dict[str, CopyState]:
    if playlist_id == LIKES:
        return (likes.load(conn) or ({}, {}))[1]
    return {
        provider: CopyState.load(remote, json.loads(state)) for provider, remote, state
        in conn.execute(
            "SELECT provider, remote_id, state_json FROM playlist_sync_copies WHERE playlist_id=?",
            (playlist_id,),
        )
    }
