"""Sorts new likes into the owner's vibes.

A vibe is a playlist for a mood, listed in the table ``vibes``. Every new like is looked at once,
in the sync that brings it:

* It goes onto a vibe by itself if the artist's other songs are there, nearly all of them.
* It stays only a like if the artist has several likes and no vibe has any of them.
* In all other cases the Swipe page asks. The next sync acts on the answer.

The app trusts the first rule only for a vibe where it would have placed nine out of ten songs
right, each judged by the others. A song that the owner takes off a vibe stays off, and from
then on it counts against the rule there.

A tag goes on top. It follows the first rule too, but neither answers the question
about the vibe nor asks one. A tag with place 0 is not on the Swipe page either.
A vibe can be for one language. Songs in it then go to no other vibe
unless the owner says so.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic import BaseModel, ConfigDict

from music_brain.db import Database, utcnow
from music_brain.ingest.artwork import provider_url
from music_brain.matching.normalize import Credits, split_credits
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import LIKES, Want
from music_brain.playlist_sync.reads import RawRead

if TYPE_CHECKING:
    from music_brain.playlist_sync.engine import Target

# So many songs of an artist have to be on a vibe, and this share of them, to add another one.
ENOUGH, SHARE = 3, 0.75
# How often that has to be right for a vibe, and on how many songs it is tried.
RIGHT, TRIED = 0.9, 10
# A vibe is lit on a card if so many songs of the credited artists are on it, and half of them.
LIGHT = 2
# An artist with so many likes and none on a vibe is not asked about any more.
NONE_OF = 3


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lists: list[str] | None  # the vibes that fit. Nothing takes the answer back.
    unlike: bool = False  # it isn't the owner's song at all


class Vibe(NamedTuple):
    name: str
    tag: bool
    language: str | None  # as in ``ko``
    shown: bool  # on the Swipe page


class Sorted(NamedTuple):
    """What a sync puts on the vibes."""

    added: list[tuple[str, str, str]]  # the playlist, the song and why
    settled: list[str]  # likes that need nothing more after this run
    tagged: list[str]  # likes that have all their tags after it
    asking: int  # cards on the Swipe page


def put_on(target: Target, key: str, cid: str, ident: Identity) -> bool:
    """The list wants the song from now on, on every service. False if it did already."""
    new = all(ident.key(other) != key for other in target.desired)
    if new:
        home = next((p for p in target.states if (cid, p) in ident.bound), "spotify")
        target.desired[cid] = Want(1, home, ident.bound.get((cid, home)), key)
    for state in target.states.values():
        state.owed = {cid: n for cid, n in state.owed.items() if ident.key(cid) != key}
        state.parked = {cid: n for cid, n in state.parked.items() if ident.key(cid) != key}
    return new



def sort(
    conn: sqlite3.Connection, ident: Identity, targets: Sequence[Target],
    raw: Mapping[tuple[str, str], RawRead], liked: Mapping[str, Want],
    said_off: Mapping[str, Collection[str]], sung: Mapping[str, str],
) -> Sorted:
    """Look at new likes, and put songs on the vibes that a sync is about to plan.

    ``said_off`` are songs that the owner unliked on Swipe.
    ``sung`` has the languages. ``finish`` ends it all once the run has gone through.
    """
    marked = listed(conn)
    vibes = {
        t.playlist_id: t for t in targets if t.playlist_id in marked and t.desired is not None
    }
    if not vibes:
        return Sorted([], [], [], 0)
    now = utcnow()
    songs = _songs(ident, liked)
    there: dict[str, dict[str, str]] = {}
    on = {}
    for pid, target in vibes.items():
        there[pid], gone = _songs_on(ident, target, raw)
        on[pid] = there[pid].keys() - gone
    tags = {pid for pid in vibes if marked[pid].tag}
    has_vibe = set().union(*(there[pid] for pid in vibes.keys() - tags))
    if not conn.execute("SELECT 1 FROM sorted_likes LIMIT 1").fetchone():
        # The first time. What was liked before is not asked about.
        (before,) = (t.desired for t in targets if t.playlist_id == LIKES)
        for cid in liked if before is None else before:
            _save(conn, cid, now, lists=[])
    seen, asking = set(), set()
    for cid, lists in conn.execute("SELECT canonical_id, lists_json FROM sorted_likes").fetchall():
        key = ident.key(cid)
        if lists is None and key not in songs:  # not liked any more
            conn.execute("DELETE FROM sorted_likes WHERE canonical_id=?", (cid,))
        elif lists is None and key in has_vibe:  # the owner put it on a vibe
            _save(conn, cid, now, lists=[])
        elif lists is None:
            asking.add(key)
        seen.add(key)
    new = {key: cid for key, cid in songs.items() if key not in seen}
    off = refused(conn, ident)
    untagged = {key for pid, key in off if pid in tags}
    # A song that nobody has decided about yet says nothing about the others of its artist.
    known = {
        k: cid for k, cid in songs.items() if k in seen and (k not in asking or k in untagged)
    }
    for placed in there.values():
        known |= placed
    credits = _credits(conn, known | new)
    by_lead: dict[str, set[str]] = defaultdict(set)
    by_any: dict[str, set[str]] = defaultdict(set)
    for key in known:
        for n, name in enumerate(credits[key].performers):
            by_any[min(name)].add(key)
            if n == 0:
                by_lead[min(name)].add(key)

    def telling(pid: str, others: set[str]) -> set[str]:
        """Without those that have a tag, or lost it, while their card still asks for a vibe."""
        return others if pid in tags else others - asking

    trusted = [
        pid for pid in vibes if _is_trusted(on[pid], [telling(pid, s) for s in by_lead.values()])
    ]
    for key, cid in new.items():
        names = [min(name) for name in credits[key].performers]
        same = by_lead[names[0]] - {key} if names else set()
        akin = set().union(*(by_any[name] for name in names)) - {key}
        may = open_to(marked, sung.get(cid)) & vibes.keys()
        on_these = set().union(*(there[pid] for pid in may - tags))
        # The owner has taken it off some, so it never goes back there by itself.
        free = [
            pid for pid in vibes
            if pid in may and (pid, key) not in off and key not in said_off.get(pid, ())
        ]
        fitting = [
            pid for pid in free if pid in trusted
            and _fits(len(telling(pid, same) & on[pid]), len(telling(pid, same)))
        ]
        extra = [pid for pid in fitting if pid in tags]
        if key in has_vibe or (len(same - asking) >= NONE_OF and not akin & on_these):
            _save(conn, cid, now, lists=[], tags=extra, language=sung.get(cid))
        elif len(fitting) > len(extra):
            _save(conn, cid, now, lists=fitting, language=sung.get(cid))
        else:
            guess = [
                pid for pid in free
                if LIGHT <= len(akin & on[pid]) >= len(telling(pid, akin)) / 2
            ]
            _save(conn, cid, now, guess=guess, tags=extra, language=sung.get(cid))
    return _join(conn, ident, vibes, songs, said_off)


def _songs(ident: Identity, liked: Mapping[str, Want]) -> dict[str, str]:
    return {ident.key(cid): cid for cid, want in liked.items() if want.n > 0}


def open_to(vibes: Mapping[str, Vibe], language: str | None) -> set[str]:
    """Where a song in this language may go without the owner: any tag, and the vibes for it."""
    own = {pid for pid, vibe in vibes.items() if language and vibe.language == language}
    return {pid for pid, vibe in vibes.items() if vibe.tag or not own or pid in own}


def _songs_on(
    ident: Identity, target: Target, raw: Mapping[tuple[str, str], RawRead]
) -> tuple[dict[str, str], set[str]]:
    """The songs on a vibe with those that the owner has just added, and what they took off."""
    there, gone = {ident.key(cid): cid for cid in target.desired}, set()
    for p in target.remotes:
        read, state = raw[target.playlist_id, p], target.states.get(p)
        rows = state.entries if state else ()
        before = {row.handle: ident.key(row.cid) for row in rows if row.cid}
        shown = {entry.handle for entry in read.entries}
        # A copy can still have songs whose removal waits for an answer in Review.
        new = {
            ident.key(cid): cid for entry in read.entries
            if entry.handle not in before and (cid := ident.identify(p, entry))
        }
        there |= new
        if read.status == "complete":
            kept = {key for handle, key in before.items() if handle in shown}
            gone |= set(before.values()) - kept - new.keys()
    return there, gone


def _join(
    conn: sqlite3.Connection, ident: Identity, vibes: Mapping[str, Target],
    songs: Mapping[str, str], said_off: Mapping[str, Collection[str]],
) -> Sorted:
    """What was decided, now or on the Swipe page, unless the song is no longer liked."""
    added, settled, tagged = [], [], []
    # The owner can still take these back, until a run is about to unlike them.
    unliked = {cid for (cid,) in conn.execute(
        "SELECT canonical_id FROM swipe_unlikes"
    ) if ident.key(cid) not in said_off.get(LIKES, ())}
    for cid, lists, tags, answered, done in conn.execute(
        "SELECT canonical_id, lists_json, tags_json, answered_at, done_at "
        "FROM sorted_likes "
        "WHERE tags_json != '[]' OR (lists_json IS NOT NULL AND done_at IS NULL) "
        "ORDER BY found_at, canonical_id"
    ):
        if cid in unliked:
            continue
        key = ident.key(cid)
        joins = [(pid, "fits_vibe") for pid in json.loads(tags)]
        if joins:
            tagged.append(cid)
        if lists is not None and done is None:
            why = "swiped" if answered else "fits_vibe"
            joins += [(pid, why) for pid in json.loads(lists)]
            settled.append(cid)
        for pid, why in joins if key in songs else ():
            if pid not in vibes or key in said_off.get(pid, ()):
                continue
            if put_on(vibes[pid], key, songs[key], ident):
                added.append((pid, songs[key], why))
    conn.executemany("UPDATE sorted_likes SET taken_at=? WHERE canonical_id=?",
                     [(utcnow(), cid) for cid in settled])
    return Sorted(added, settled, tagged, waiting(conn))


def finish(db: Database, done: Sorted) -> None:
    """The run has saved it."""
    now = utcnow()
    with db.transaction(immediate=True) as conn:
        conn.executemany(
            "UPDATE sorted_likes SET done_at=? WHERE canonical_id=? AND lists_json IS NOT NULL",
            [(now, cid) for cid in done.settled],
        )
        conn.executemany("UPDATE sorted_likes SET tags_json='[]' WHERE canonical_id=?",
                         [(cid,) for cid in done.tagged])


def _fits(there: int, songs: int) -> bool:
    return there >= ENOUGH and there >= SHARE * songs


def _is_trusted(vibe: set[str], artists: Collection[set[str]]) -> bool:
    """Whether the rule would place the songs on this vibe right, each judged by the others."""
    right = wrong = 0
    for songs in artists:
        there, others = len(songs & vibe), len(songs) - 1
        right += there if _fits(there - 1, others) else 0
        wrong += len(songs) - there if _fits(there, others) else 0
    return right + wrong >= TRIED and right >= RIGHT * (right + wrong)


def listed(conn: sqlite3.Connection) -> dict[str, Vibe]:
    return {pid: Vibe(name, bool(tag), language, place > 0)
            for pid, name, tag, language, place in conn.execute(
        "SELECT playlist_id, name, tag, language, place FROM vibes "
        "JOIN playlists USING (playlist_id) WHERE deleted_at IS NULL ORDER BY place"
    )}


def refused(conn: sqlite3.Connection, ident: Identity) -> set[tuple[str, str]]:
    """Songs that the owner has taken off a vibe."""
    return {
        (pid, ident.key(cid)) for pid, cid in conn.execute(
            "SELECT playlist_id, canonical_id FROM recording_events JOIN vibes USING (playlist_id) "
            "WHERE kind='observation' AND action='remove' AND canonical_id IS NOT NULL"
        )
    }


def _credits(conn: sqlite3.Connection, songs: Mapping[str, str]) -> dict[str, Credits]:
    names = {cid: (artist or "", title or "") for cid, artist, title in conn.execute(
        "SELECT canonical_id, display_artist, display_title FROM tracks"
    )}
    return {key: split_credits(*names.get(cid, ("", "")))[1] for key, cid in songs.items()}


def _save(
    conn: sqlite3.Connection, cid: str, now: str, *, lists: list[str] | None = None,
    guess: Collection[str] = (), tags: Collection[str] = (), language: str | None = None,
) -> None:
    """Without ``lists`` it gets a card."""
    conn.execute(
        """INSERT INTO sorted_likes
               (canonical_id, found_at, guess_json, tags_json, language, lists_json, done_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (canonical_id) DO UPDATE
           SET lists_json=excluded.lists_json, done_at=excluded.done_at""",
        (cid, now, json.dumps(list(guess)), json.dumps(list(tags)), language,
         None if lists is None else json.dumps(lists), now if lists == [] else None),
    )


# --- The Swipe page -------------------------------------------------------------------


def _shown(conn: sqlite3.Connection) -> dict[str, Vibe]:
    return {pid: vibe for pid, vibe in listed(conn).items() if vibe.shown}


def waiting(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT count(*) FROM sorted_likes WHERE lists_json IS NULL"
    ).fetchone()[0]


def deck(conn: sqlite3.Connection) -> dict[str, Any]:
    """The vibes, the songs without an answer, and how many have one.

    Cards with suggestions from the artist’s other songs come first.
    """
    vibes, cards = _shown(conn), []
    rows = conn.execute(
        "SELECT canonical_id, guess_json, tags_json, language, display_title, "
        "display_artist, artwork_url FROM sorted_likes JOIN tracks USING (canonical_id) "
        "WHERE lists_json IS NULL "
        "ORDER BY found_at, canonical_id"
    ).fetchall()
    ident = Identity(conn) if rows else None
    off = refused(conn, ident) if rows else set()
    tagged = {(pid, ident.key(cid)) for pid, songs in conn.execute(
        "SELECT playlist_id, desired_json FROM playlist_sync_state JOIN vibes USING (playlist_id) "
        "WHERE tag"
    ) for cid in json.loads(songs)} if rows else set()
    for cid, guess, tags, language, title, artist, cover in rows:
        key = ident.key(cid)
        has = {*json.loads(tags), *(pid for pid in vibes if (pid, key) in tagged)}
        free = open_to(vibes, language) - has - {pid for pid in vibes if (pid, key) in off}
        seem = free.intersection(json.loads(guess))
        links = {
            p: url for p in ("apple", "ytm", "spotify")
            if (found := ident.target(p, [cid])) and (url := provider_url(p, found[0]))
        }
        provider = next(iter(links), None)
        cards.append({
            "id": cid, "title": title or "", "artist": artist or "", "cover": cover,
            "guess": [vibe.name for pid, vibe in vibes.items() if pid in seem],
            "tags": [vibe.name for pid, vibe in vibes.items() if pid in has],
            # The sample comes from Apple Music.
            "apple": ident.target("apple", [cid])[0] if provider == "apple" else None,
            "provider": provider, "provider_url": links.get(provider),
        })
    cards.sort(key=lambda card: not card["guess"])
    done = conn.execute(
        "SELECT count(*) FROM sorted_likes WHERE answered_at IS NOT NULL"
    ).fetchone()[0]
    return {"lists": [vibe.name for vibe in vibes.values()], "cards": cards, "done": done}


def labels(conn: sqlite3.Connection, song: str) -> tuple[str, str, str, int | None] | None:
    """The title, artist, album and length of a song that has or had a card."""
    row = conn.execute(
        "SELECT display_title, display_artist, display_album, duration_ms FROM sorted_likes "
        "JOIN tracks USING (canonical_id) WHERE canonical_id=?", (song,),
    ).fetchone()
    return row and tuple(row)


def answer(
    conn: sqlite3.Connection, song: str, lists: Collection[str] | None, *, unlike: bool = False,
) -> bool:
    """Save which vibes fit. False if the card has gone, or if a sync has acted on it."""
    vibes = _shown(conn)
    if not set(lists or ()) <= {vibe.name for vibe in vibes.values()} or unlike and lists != []:
        return False
    picked = None if lists is None else [pid for pid, vibe in vibes.items() if vibe.name in lists]
    saved = conn.execute(
        "UPDATE sorted_likes SET lists_json=?, answered_at=? "
        "WHERE canonical_id=? AND taken_at IS NULL AND done_at IS NULL",
        (None if picked is None else json.dumps(picked), None if picked is None else utcnow(),
         song),
    ).rowcount == 1
    if saved:
        conn.execute("DELETE FROM swipe_unlikes WHERE canonical_id=?", (song,))
        if unlike:
            conn.execute(
                "INSERT INTO swipe_unlikes (canonical_id, requested_at) VALUES (?, ?)",
                (song, utcnow()),
            )
    return saved
