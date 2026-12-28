"""Liked songs, as one more list of the per-song sync.

No service lists every like. YouTube Music hides a song while it is unavailable,
Apple's Favorite Songs leaves a few out, and a store can drop a song altogether. So a
like that a list no longer shows is asked about by its id. It counts as taken back
only when the service still has the song and says that it is not liked. In all other
cases it stays as it was.

A like is sent by the song's id, and sending it twice changes nothing.

YouTube Music can show another song for a like than the one that it is on, and changes
its mind about which one. So there a like goes by the id that it is on, whatever song the
list shows.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Sequence

from music_brain.db import Database, utcnow
from music_brain.ingest import spotify
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProviderIngestionError,
    ProviderRequestError,
)
from music_brain.ingest.models import valid_library_song_id
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import LIKES, CopyState, Entry, PlaylistPlan, Want
from music_brain.playlist_sync.reads import RawEntry, RawRead, failed
from music_brain.sync.catalog_disappearance import account_market, parse_spotify_tracks
from music_brain.sync.writers import Writer, segment

NAME = "Liked songs"
# Likes in one write request, as in the older engine.
BATCH = {"spotify": 40, "apple": 1, "ytm": 1}
# Missing likes that one run asks about. The rest stay as they are until the next run.
QUESTIONS = {"spotify": 20, "apple": 300, "ytm": 30}
SPOTIFY_PAGE = 50

# Which of these songs are liked. A song without a clear answer is left out.
type Ask = Callable[[list[Entry]], Awaitable[dict[str, bool]]]


def load(conn) -> tuple[dict[str, Want], dict[str, CopyState]] | None:
    """What the sync wants liked and its checkpoint per service, or None before adoption."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='likes_sync'"
    ).fetchone():
        return None
    parts = {part: json.loads(state) for part, state in conn.execute(
        "SELECT part, state_json FROM likes_sync"
    )}
    if "desired" not in parts:
        return None
    desired = {cid: Want.load(row) for cid, row in parts.pop("desired").items()}
    return desired, {p: CopyState.load(LIKES, row) for p, row in parts.items()}


def save(conn, desired: dict, states: dict[str, CopyState]) -> None:
    now = utcnow()
    conn.executemany(
        """INSERT INTO likes_sync (part, state_json, updated_at) VALUES (?, ?, ?)
           ON CONFLICT (part) DO UPDATE
           SET state_json=excluded.state_json, updated_at=excluded.updated_at""",
        [
            (part, json.dumps(state, separators=(",", ":")), now)
            for part, state in (("desired", desired), *(
                (p, state.dump()) for p, state in sorted(states.items())
            ))
        ],
    )


def seed(conn, provider: str) -> list[Entry] | None:
    """The older engine's last complete list on this service, each like once."""
    row = conn.execute(
        "SELECT snapshot_json, latest_read_complete FROM sync_snapshots "
        "WHERE provider=? AND scope='live:likes'", (provider,),
    ).fetchone()
    if row is None or not row[1]:
        return None
    entries: dict[str, Entry] = {}
    for item in json.loads(row[0]):
        catalog, file = item.get("catalog_id"), item.get("library_item_id")
        handle = file if provider == "apple" and valid_library_song_id(file) else catalog
        # Several recordings can share one like.
        cid = item.get("binding_canonical_id") or item.get("canonical_id")
        if handle:
            entries.setdefault(handle, Entry(handle, catalog, cid))
    return list(entries.values())


def unliked_in_app(conn, ident: Identity) -> frozenset[str]:
    """Songs that the older sync recorded as unliked, with no release that is liked."""
    marks: dict[str, bool] = {}
    for cid, liked in conn.execute(
        "SELECT canonical_id, is_liked AND deleted_at IS NULL FROM likes"
    ):
        marks[ident.key(cid)] = marks.get(ident.key(cid), False) or bool(liked)
    return frozenset(k for k, liked in marks.items() if not liked)


def mark_in_app(db: Database, plan: PlaylistPlan, ident: Identity) -> None:
    """Show the synced likes in the app, on every release that is liked somewhere."""
    wanted = {ident.key(cid) for cid in plan.desired}
    songs = set(plan.desired) | {
        entry.cid for state in plan.states.values() for entry in state.entries
        if entry.cid and ident.key(entry.cid) in wanted
    }
    now = utcnow()
    with db.transaction(immediate=True) as conn:
        liked = {cid for cid, in conn.execute(
            "SELECT canonical_id FROM likes WHERE is_liked=1 AND deleted_at IS NULL"
        )}
        conn.executemany(
            "UPDATE likes SET is_liked=0, deleted_at=?, updated_at=? WHERE canonical_id=?",
            [(now, now, cid) for cid in sorted(liked) if ident.key(cid) not in wanted],
        )
        conn.executemany(
            """INSERT INTO likes (canonical_id, is_liked, updated_at)
               SELECT canonical_id, 1, ? FROM tracks WHERE canonical_id=?
               ON CONFLICT (canonical_id) DO UPDATE
               SET is_liked=1, deleted_at=NULL, updated_at=excluded.updated_at""",
            [(now, cid) for cid in sorted(songs - liked)],
        )


async def read(
    provider: str, writer: Writer, data_dir, before: Sequence[Entry], sent: Sequence[str],
    *, doubted: Collection[str] = (), marker: str | None = None, room: int | None = None,
) -> RawRead:
    """Read one service's likes. ``before`` is the last checkpoint, ``sent`` our newest likes.

    ``doubted`` are the handles of the checkpoint that may not be liked at all. Those stay
    only if the service says so. ``marker`` is what the last read of Spotify left, and
    ``room`` the most requests that this one may spend.
    """
    if provider == "spotify":
        found, ask = await _read_spotify(writer, before, marker, room, doubted)
    elif provider == "apple":
        found, ask = await _read_apple(writer, data_dir)
    else:
        found, ask = await _read_ytm(writer, before)
    if ask is None:
        return found
    known = {e.handle for e in before}
    here = {e.handle for e in found.entries}
    # A service can give a like a new name. A row we know stands only for its own like,
    # whatever song it shows now. One that kept its song under another id (owner) is not
    # the like of that id.
    renamed = {e.catalog for e in found.entries if e.handle not in known}
    missing = {
        e.handle: e for e in before
        if e.handle not in here
        and (e.owner is not None or (e.catalog or e.handle) not in renamed)
    }
    unseen = [Entry(catalog, catalog, None) for catalog in sent if catalog not in here | renamed]
    # The checkpoint has its songs in list order, and those missed before at its end. So
    # one that is newly missing is asked about first.
    questions = [*unseen, *missing.values()]
    if provider == "spotify":
        # Its list has every like. What it can tell is whether it still has the song.
        questions = [e for e in missing.values() if e.handle not in doubted]
    now = questions[:QUESTIONS[provider]]
    answers = await ask(now) if now else {}
    if len(now) < len(questions):
        found.snapshot = None  # Read all of them again next time, and ask about the rest.
    found.entries += [RawEntry(e.handle, e.catalog, None) for e in unseen if answers.get(e.handle)]
    found.still = [
        e for handle, e in missing.items() if answers.get(handle, handle not in doubted)
    ]
    return found


async def _unless_refused(request: Awaitable[dict]) -> dict | None:
    """Empty when the service has none of these songs, None when it failed to answer.

    A lost login or a rate limit ends the read.
    """
    try:
        return await request
    except ProviderRequestError as exc:
        if exc.auth or exc.status in (None, 401, 403, 429):
            raise
        return {} if exc.status in (400, 404) else None


async def _read_spotify(
    writer: Writer, before: Sequence[Entry], marker: str | None, room: int | None,
    doubted: Collection[str],
) -> tuple[RawRead, Ask | None]:
    """The newest page shows whether anything changed. Only an unlike needs all of them.

    Our own unlikes don't, if the total fell by just as many.
    """
    if room is not None and room < 1:
        return failed("spotify_budget"), None
    path = f"/v1/me/tracks?limit={SPOTIFY_PAGE}"
    body = await writer.http("GET", path)
    total, rows = body.get("total"), body.get("items")
    if type(total) is not int or not isinstance(rows, list):
        return failed("spotify_likes"), None
    entries, unkeyed = _spotify_entries(rows)
    for ours in (frozenset(), doubted) if marker and not unkeyed else ():
        rest = [e for e in before if e.handle not in ours]
        # Those that Spotify's list no longer had stand at the end, and never counted there.
        listed = sum(e.handle not in ours for e in before[:int(marker)])
        below = _below(entries, total, rest, listed)
        if below is not None:
            return RawRead(
                "complete", entries, rows=len(rows), snapshot=str(total), still=below, requests=1,
            ), None
    pages = math.ceil(total / SPOTIFY_PAGE)
    if room is not None and 1 + pages + QUESTIONS["spotify"] > room:
        found = failed("spotify_budget")
        found.requests = 1
        return found, None
    try:
        rows = await writer.pages(path, "items")
    except ProviderIngestionError:
        return failed("spotify_pages"), None
    entries, unkeyed = _spotify_entries(rows)
    found = RawRead(
        "partial" if unkeyed else "complete", entries, rows=len(rows),
        snapshot=None if unkeyed else str(len(rows)), requests=1 + pages,
    )
    with writer.db.connect() as conn:
        market = account_market(conn, "spotify")
    query = f"?market={market}" if market else ""

    async def ask(songs: list[Entry]) -> dict[str, bool]:
        # One by one. Spotify has announced the end of its request for several songs.
        answers = {}
        for song in songs:
            found.requests += 1
            body = await _unless_refused(
                writer.http("GET", f"/v1/tracks/{segment(song.handle)}{query}")
            )
            if body is None:
                found.snapshot = None  # Read all of them again next time, and ask again.
            (offer,) = parse_spotify_tracks({"tracks": [body or {}]}, [song.handle], market=market)
            if (
                offer.outcome == "present" and offer.playable is not False
                and offer.markets != frozenset()
            ):
                answers[song.handle] = False
        return answers

    return found, ask


def _spotify_entries(rows: list) -> tuple[list[RawEntry], int]:
    entries = []
    for row in rows:
        track = spotify._track_from_saved(row, Counter())
        if track is not None:
            # The saved id names the like, also when Spotify plays another release for it.
            saved = track.raw_metadata.get("linked_from_id")
            entries.append(RawEntry(saved or track.catalog_id, track.catalog_id, track))
    return entries, len(rows) - len(entries)


def _below(
    top: list[RawEntry], total: int, before: Sequence[Entry], marker: int
) -> list[Entry] | None:
    """The rest of the list when its newest page explains every change, else None.

    A new like goes to the top and raises the total. If the total only grew by the new
    songs on this page, and the known ones follow in their old order, then nothing was
    taken back.
    """
    if len(before) < marker:
        return None
    known = {e.handle for e in before}
    old = [e.handle for e in top if e.handle in known]
    if (
        total != marker + len(top) - len(old)
        or old != [e.handle for e in before[:len(old)]]
        or (not old and total != len(top))
    ):
        return None
    return list(before[len(old):])


async def _read_apple(writer: Writer, data_dir) -> tuple[RawRead, Ask | None]:
    raise ConnectorNotIncluded()


async def _read_ytm(writer, before: Sequence[Entry]) -> tuple[RawRead, Ask | None]:
    raise ConnectorNotIncluded()


class LikeWriter:
    """Offers the engine's playlist calls, and likes or unlikes the songs instead."""

    snapshot_id = None

    def __init__(self, writer: Writer) -> None:
        self.writer = writer

    async def add_playlist_items(self, _remote: str, ids: list[str]) -> list[str | None]:
        await self.writer.add_like(ids)
        # Only YouTube Music names a like by this id, whatever song it then shows.
        return list(ids) if self.writer.provider == "ytm" else [None] * len(ids)

    async def remove_playlist_items(
        self, _remote: str, rows: list[dict], *, exact_row: bool = False
    ) -> None:
        named = "library_item_id" if self.writer.provider == "ytm" else "catalog_id"
        ids = [row[named] for row in rows]
        await self.writer.remove_like(ids)
