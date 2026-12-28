"""Find a copy of each song that a playlist wants on a service without one.

This runs by itself after the playlist sync and never writes to a service. What it
finds is stored as a Bind or a Link, and the next sync adds the song.

New songs are looked up by recording code and by exact labels first.

The optional Apple number and upload checks need a connector. Two songs of one playlist
that are the same one under different labels are linked, and so are two rows of the app’s
own library that are one song. Everywhere else the search is for a store release: by
album first, since a whole track list proves far more than one title, then by title. A
find is bound when the app's own exact rules call it the same release, and linked
otherwise. An upload is only ever linked to a store release.
A like on the song then also goes to that release, where the service has no Bind.
A likely find that is not certain becomes a question in Review. The first lookup asks more
often, so what it asked just before is answered here first where these rules leave no
doubt. Every search is remembered, so a song that a store lacks is not looked up again
for months.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from music_brain import spotify_budget
from music_brain.config import Settings
from music_brain.db import Database, utcnow
from music_brain.ingest.album_context import album_fields
from music_brain.ingest.apple import load_apple_upload_ids
from music_brain.ingest.artwork import spotify_artwork_url
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProviderAuthExpired,
    ProviderRequestError,
    is_transient_provider_error,
)
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.playback import playback_fields
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.audit import _mark_expired
from music_brain.matching.guards import ReviewConflict, ReviewRejected
from music_brain.matching.normalize import normalize_album, normalize_isrc, normalize_text
from music_brain.matching.recording_groups import (
    fill_likes,
    group_track_ids,
    link_canonical_aliases,
)
from music_brain.matching.reviews import (
    bind_twins,
    close_answered,
    close_filled,
    new_questions,
)
from music_brain.matching.uploads import bind_library_twin
from music_brain.playlist_sync.engine import Target, load_targets, provider_holds, write_receipt
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.match import (
    CLOSE_MS,
    Fit,
    Pair,
    Song,
    best_single,
    like_album,
    line_up,
    names,
    same_album,
    same_people,
    same_song,
    sure,
    title_rank,
    worth_asking,
)
from music_brain.playlist_sync.model import PROVIDERS
from music_brain.routine.lookup import ROUTINE_LOOKUP_BUDGET, lookup_selected, prune_lookup_queue
from music_brain.secrets_store import SecretsStore
from music_brain.spotify_jobs import spotify_job
from music_brain.sync import catalog_lookup as lookup
from music_brain.sync.live_plan import (
    RecoveryRequired,
    index_fresh_tracks,
)
from music_brain.sync.live_reads import ScopeTracks

log = logging.getLogger(__name__)

# Local limits on optional lookups per run.
REQUESTS = {"spotify": 45, "apple": 10, "ytm": 300}
LIBRARY_REQUESTS = 150
NUMBERS = 300
SECONDS = 600
# What one run of the first lookup may spend at Spotify on songs that are new to the app.
OLDER_LOOKUP = 20
# How long a search that found nothing counts. The library changes with every upload.
# All store numbers are checked once a day.
RETRY = {
    "library": timedelta(days=7), "album": timedelta(days=90), "title": timedelta(days=90),
    "numbers": timedelta(hours=20),
}
# One that failed may fail every time, so it lets the others go first for this long.
# So does one that waits for an answer in Review.
FAILED = timedelta(days=1)
# A song this new goes first.
NEW = timedelta(days=2)
# The first lookup runs minutes before this. An older question may have been put back by hand.
JUST_ASKED = "-1 hour"
ALBUMS_READ = 3
CANDIDATES = 5
_EXTENSION = re.compile(r"\.(aac|aif+|flac|m4a|m4r|mp3|mp4|ogg|wav|wma)$", re.I)


@dataclass
class Wish:
    """One recording that a playlist wants on one service."""

    key: str  # the recording
    releases: list[Song]  # every known release of it
    song: Song  # the one to search for and to link
    row: dict[str, Any]  # the same, as the first lookup's checks read it
    own: bool  # only the user's own files so far
    new: bool
    tried: bool  # the first lookup has searched for it by title
    file: Song | None  # an upload on YouTube Music that may have a twin at Apple
    done: set[str] = field(default_factory=set)  # searches that have been made


@dataclass(frozen=True)
class Album:
    id: str
    name: str
    artist: str
    size: int | None = None
    artwork: str | None = None


class Searches:
    """What has been searched for, with the labels used, in one private file.

    Losing it only repeats searches. New labels, such as a corrected title, make
    the song worth another one.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            since = {kind: (datetime.now(UTC) - age).isoformat() for kind, age in RETRY.items()}
            self.rows = {
                key: row for key, row in rows.items() if row[1] > since[key.split(":")[1]]
            }
        except (OSError, ValueError, AttributeError, LookupError, TypeError):
            self.rows = {}

    @staticmethod
    def _labels(song: Song) -> str:
        text = json.dumps([song.title, song.artist, song.album, song.ms])
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def made(self, provider: str, song: Song) -> set[str]:
        labels = self._labels(song)
        return {
            kind for kind in RETRY
            if self.rows.get(f"{provider}:{kind}:{song.id}", [None])[0] == labels
        }

    def add(self, provider: str, song: Song, *kinds: str, failed: bool = False) -> None:
        now = datetime.now(UTC)
        for kind in kinds:
            at = now - RETRY[kind] + FAILED if failed else now
            self.rows[f"{provider}:{kind}:{song.id}"] = [self._labels(song), at.isoformat()]

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        draft = self.path.with_suffix(".new")
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self.rows, handle, separators=(",", ":"))
        draft.replace(self.path)


async def run(settings: Settings) -> dict[str, Any]:
    db = Database(settings.db_path)
    store = SecretsStore(settings.secrets_dir)
    fd = try_acquire_job_lock(settings.data_dir)
    if fd is None:
        return {"status": "busy", "exit_code": 0}
    result: dict[str, Any] = {"mode": "find", "started_at": utcnow(), "services": {}}
    try:
        with db.connect() as conn:
            running = conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone()
        if running:  # every Link would be refused
            result.update(status="busy", exit_code=0)
        else:
            async with spotify_job("backfill"):
                await _locked(settings, db, store, result)
    finally:
        release_job_lock(fd)
    result["receipt_path"] = str(write_receipt(settings, "find", result))
    return result


async def _locked(settings: Settings, db: Database, store: SecretsStore, result: dict) -> None:
    with db.connect() as conn:
        targets, _ = load_targets(conn, None)
        holds = provider_holds(conn)
    memory = Searches(settings.data_dir / "playlist-sync" / "searches.json")
    pins = load_apple_upload_ids(settings.data_dir)
    services = result["services"]
    if not settings.read_only:
        await _look_up_new(settings, db, store, holds, services)
    with db.transaction(immediate=True) as conn:
        closed = close_answered(conn)

    def wishes(provider: str, *, asked: bool = False) -> list[Wish]:
        return _wishes(db, targets, provider, memory, pins, asked=asked)

    def waiting_for(provider: str, *, asked: bool = False) -> list[Wish]:
        # A store release would end the search for a file's twin in the Apple library.
        return [w for w in wishes(provider, asked=asked) if not w.file or "library" in w.done]

    def uncompared() -> list[Wish]:
        """Uploads whose twin may still turn up in the Apple library."""
        return [w for w in wishes("apple") if w.file and "library" not in w.done]

    async def search(provider: str) -> None:
        found = services[provider] = _report()
        async with _reported(db, store, provider, found):
            waiting = waiting_for(provider)
            found["waiting"] = len(waiting)
            if waiting:
                await _search(settings, db, store, provider, waiting, memory, found)

    try:
        if "apple" not in holds and not memory.made("apple", STORE):
            found = services["apple_numbers"] = _report()
            async with _reported(db, store, "apple", found):
                await _check_numbers(settings, db, store, memory, found)
                memory.add("apple", STORE, "numbers")
        if "apple" not in holds and (uploads := uncompared()):
            found = services["apple_library"] = _report(waiting=len(uploads))
            async with _reported(db, store, "apple", found):
                await _find_twins(settings, db, store, uploads, memory, found)
        found = services["same_playlist"] = _report()
        async with _reported(db, store, "ytm", found):
            _join_labels(db, targets, {p: waiting_for(p) for p in PROVIDERS}, found)
        if not uncompared():
            found = services["whole_library"] = _report()
            async with _reported(db, store, "ytm", found):
                _join_library(db, targets, found)
        found = services["questions"] = _report()
        async with _reported(db, store, "ytm", found):
            # A release for one service can bring one for Apple along, before a file's twin.
            early = {wish.key for wish in uncompared()}
            closed += _answer(db, {
                p: [w for w in waiting_for(p, asked=True) if w.key not in early] for p in PROVIDERS
            }, found)
        await asyncio.gather(*(search(p) for p in PROVIDERS if p not in holds))
    finally:
        memory.save()
    with db.transaction(immediate=True) as conn:
        closed += close_answered(conn)  # storing a find can raise questions of its own
        fill_likes(conn)
        if not settings.read_only:
            prune_lookup_queue(conn)
    result.update(
        status="finished", exit_code=0, provider_holds=holds, closed_questions=len(closed),
        finished_at=utcnow(),
    )


def _report(**facts) -> dict:
    return {
        "status": "finished", "bound": [], "linked": [], "asked": [], "refused": [],
        "requests": 0, "failed": 0, **facts,
    }


@asynccontextmanager
async def _reported(
    db: Database, store: SecretsStore, provider: str, report: dict
) -> AsyncIterator[None]:
    """What goes wrong on one service must not stop the others."""
    try:
        yield
    except lookup.BudgetExhausted:
        report["status"] = "budget_used"
    except ProviderAuthExpired as exc:
        await _mark_expired(store, db, provider, exc.generation)
        report["status"] = "expired"
    except ProviderRequestError as exc:
        report["status"] = f"http_{exc.status}"
        if exc.status == 429:
            lookup._catalog_hold(db, provider, exc, store)
    except Exception as exc:
        log.warning("The search on %s failed: %s", provider, type(exc).__name__)
        report["status"] = type(exc).__name__


# --- Songs that are new to the app ----------------------------------------------------


async def _look_up_new(
    settings: Settings, db: Database, store: SecretsStore, holds: dict[str, str], services: dict
) -> None:
    """Whatever stops a service here stops it for the rest of this run."""
    with db.connect() as conn:
        queued = {cid for cid, in conn.execute(
            "SELECT canonical_id FROM routine_observed_work"
        )}
    for provider in PROVIDERS if queued else ():
        if provider in holds:
            continue
        found = services[f"{provider}_new"] = _report()
        async with _reported(db, store, provider, found):
            done, requests, _ = await lookup_selected(
                settings, db, store, request_budget={provider: ROUTINE_LOOKUP_BUDGET},
                newly_observed=queued, spotify_budget_db=db,
            )
            found["requests"] = requests.get(provider, 0)
            if done:
                found["done"] = {k: done[k] for k in ("resolved", "reviewed", "unavailable")}
        with db.connect() as conn:
            stopped = provider_holds(conn)
        if found["status"] == "expired":
            stopped.setdefault(provider, "auth_expired")
        elif provider in stopped:
            found["status"] = stopped[provider]
        holds.update(stopped)


# --- Numbers that a store no longer has -----------------------------------------------

STORE = Song("", "", "", "", None)  # all of Apple's store, in the memory of searches


async def _check_numbers(
    settings: Settings, db: Database, store: SecretsStore, memory: Searches, report: dict
) -> None:
    raise ConnectorNotIncluded()


def _waiting(ident: Identity, targets: list[Target], provider: str) -> dict[str, None]:
    """Recordings that a playlist wants on a service where no release of them is known.

    They come playlist by playlist, first the one that lacks the most. So one run fills few
    of them, because each that gets a song needs a write and a read of its own.
    """
    lists = []
    for target in targets:
        lists.append(keys := [])
        state = target.states.get(provider)
        # Without a copy there, one is created as soon as a song for it is found.
        if (state is None and provider not in target.absent) or (
            target.mirror and provider == "ytm"
        ):
            continue
        have = {ident.key(e.cid) if e.cid else e.hint for e in (state.entries if state else ())}
        for cid, want in (target.desired or {}).items():
            current = ident.resolve(cid, want.provider, want.catalog)
            if (
                current and want.n > 0 and ident.key(current) not in have
                and ident.target(provider, [current]) is None
            ):
                keys.append(ident.key(current))
    return dict.fromkeys(key for keys in sorted(lists, key=len, reverse=True) for key in keys)


def _wishes(
    db: Database, targets: list[Target], provider: str, memory: Searches, pins: frozenset[str],
    *, asked: bool = False,
) -> list[Wish]:
    """One wish per recording. A store song that was never looked up is not ours yet.

    ``asked`` gives those with an open question in Review instead, which are not searched for:
    one wish for each release that a question is about.
    """
    new = (datetime.now(UTC) - NEW).isoformat()
    wishes = []
    with db.connect() as conn:
        ident = Identity(conn)
        members = {
            key: ident.members[key[2:]] if key.startswith("g:") else [key[2:]]
            for key in _waiting(ident, targets, provider)
        }
        ids = (json.dumps(sorted({cid for cids in members.values() for cid in cids})),)
        tracks = {
            row["canonical_id"]: dict(row) for row in conn.execute(
                "SELECT canonical_id, display_title AS title, display_artist AS artist, "
                "display_album AS album, duration_ms, isrc, artwork_url, created_at, "
                "source_type IS 'upload' AS upload FROM tracks "
                "WHERE canonical_id IN (SELECT value FROM json_each(?))", ids,
            )
        }
        slots: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for slot in conn.execute(
            "SELECT canonical_id, provider, catalog_id, library_item_id, status, match_tier "
            "FROM track_provider_bindings "
            "WHERE canonical_id IN (SELECT value FROM json_each(?))", ids,
        ):
            slots[slot["canonical_id"]].append(slot)
        for key in members:
            cids = [cid for cid in members[key] if cid in tracks]
            rows = [slot for cid in cids for slot in slots[cid]]
            here = [slot for slot in rows if slot["provider"] == provider]
            uploads = [cid for cid in cids if tracks[cid]["upload"]]
            questioned = [cid for cid in cids if cid in ident.questioned[provider]]
            if (
                not cids or bool(questioned) is not asked
                # Answered in Review: not there, or not what was offered.
                or any(r["match_tier"] == "manual" and r["status"] != "active" for r in here)
                or any({r["catalog_id"], r["library_item_id"]} & pins for r in rows)
                or not (here or uploads)
            ):
                continue
            lead = min(cids, key=lambda c: (tracks[c]["upload"], not tracks[c]["duration_ms"], c))
            releases = [_labelled(tracks[cid]) for cid in cids]
            file = next((
                _labelled(tracks[cid]) for cid in uploads
                if any(r["provider"] == "ytm" and r["status"] == "active" for r in slots[cid])
            ), None) if provider == "apple" else None
            for cid in questioned or [lead]:
                song = releases[cids.index(cid)]
                # Nothing says whether an upload is explicit. A store release of it does.
                row = tracks[lead if cid in uploads else cid]
                wishes.append(Wish(
                    key, releases, song, row, own=len(uploads) == len(cids),
                    new=any(tracks[cid]["created_at"] > new for cid in cids),
                    tried=bool(here), file=file,
                    done=set().union(*(memory.made(provider, x) for x in (song, file) if x)),
                ))
        lookup._refresh_evidence(conn, [wish.row for wish in wishes])
    return wishes


def _labelled(row: dict[str, Any]) -> Song:
    return Song(
        row["canonical_id"], row["title"] or "", row["artist"] or "", row["album"] or "",
        row["duration_ms"], row["isrc"],
    )


# --- Questions of the first lookup -----------------------------------------------------


class _InDoubt(Exception):
    """Nothing was stored, so the question stays open."""


def _answer(db: Database, wishes: dict[str, list[Wish]], report: dict) -> list[str]:
    """Answer what was asked just before, where one candidate is certainly the song."""
    with db.connect() as conn:
        questions = {
            (row["canonical_id"], row["target_provider"]): row
            for row in new_questions(conn, JUST_ASKED)
        }
    closed = []
    answered = set()  # Another question about the same song closes by itself then.
    for provider, wish in ((p, wish) for p in PROVIDERS for wish in wishes[p]):
        row = questions.get((wish.song.id, provider))
        if row is None or (provider, wish.key) in answered or not (
            pick := _pick(wish, _offered(row))
        ):
            continue
        try:
            with db.transaction(immediate=True) as conn:
                if not conn.execute(
                    "SELECT 1 FROM review_queue WHERE review_id=? AND status='pending'",
                    (row["review_id"],),
                ).fetchone():
                    raise _InDoubt  # answered by hand just now
                close_filled(conn, row, wish.song.id)  # while it is open, nothing can bind
                how = _store(conn, [(wish.song.id, pick)]).get(wish.song.id)
                if how not in ("bound", "linked"):
                    raise _InDoubt
        except (_InDoubt, RecoveryRequired):
            continue
        closed.append(row["review_id"])
        answered.add((provider, wish.key))
        _note(report, how, wish.song, _song(pick))
    return closed


def _offered(row: sqlite3.Row) -> list[RemoteTrack]:
    """What the lookup had found, as far as its question kept it."""
    tracks = []
    for found in json.loads(row["candidates_json"]):
        track = RemoteTrack.model_validate(found)
        track.raw_metadata = {**album_fields(found), **playback_fields(found)}
        if found.get("rating_conflict"):
            track.raw_metadata["rating_conflict"] = True
        tracks.append(track)
    return tracks


# --- The user's own files -------------------------------------------------------------


async def _find_twins(
    settings: Settings, db: Database, store: SecretsStore, wishes: list[Wish],
    memory: Searches, report: dict,
) -> None:
    async with AsyncExitStack() as clients:
        query = await lookup.CatalogQueries.open(
            "apple", clients, db, store, settings.catalog_search_delay_seconds,
            request_budget=LIBRARY_REQUESTS,
        )
        try:
            library = await _apple_library(query)
        finally:
            report["requests"] = query.requests_made
    for wish, item in twins(wishes, list(library)):
        if how := _save_twin(db, wish.file, item, *library[item]):
            _note(report, how, wish.file, item)
    for wish in wishes:
        memory.add("apple", wish.file, "library")


async def _apple_library(query: lookup.CatalogQueries) -> dict[Song, tuple[str | None, bool]]:
    raise ConnectorNotIncluded()


def twins(wishes: Sequence[Wish], library: Sequence[Song]) -> list[tuple[Wish, Song]]:
    """Each upload's twin, where it is certain and no other upload has the same one."""
    albums = defaultdict(list)
    alike = defaultdict(list)
    for song in library:
        albums[song.album].append(song)
        if (labels := _labels(song))[0]:
            alike[labels].append(song)
    groups = defaultdict(list)
    for wish in wishes:
        groups[normalize_album(wish.file.album) or wish.file.id].append(wish)
    found = []
    for group in groups.values():
        name = group[0].file.album
        near = [song for album, songs in albums.items() if like_album(name, album)
                for song in songs]
        fit = line_up([wish.file for wish in group], near)
        # Albums with alike names line up together, so length alone only proves a song
        # on the very same album.
        paired = {
            p.song.id: p.track for p in fit.pairs
            if sure(p, locked=fit.locked and same_album(name, p.track.album))
        }
        for wish in group:
            # The same labels also prove a file that names no artist or album.
            same = [
                song for song in alike[_labels(wish.file)]
                if song.ms and wish.file.ms and abs(song.ms - wish.file.ms) <= CLOSE_MS
            ]
            twin = same[0] if len(same) == 1 else (
                paired.get(wish.file.id) or best_single(wish.file, library)
            )
            if twin:
                found.append((wish, twin))
    times = Counter(song.id for _, song in found)
    return [(wish, song) for wish, song in found if times[song.id] == 1]


def _labels(song: Song) -> tuple[str, ...]:
    """A file without a title is listed under its file name."""
    title = _EXTENSION.sub("", song.title)
    return tuple(normalize_text(text) for text in (title, song.artist, song.album))


def _save_twin(
    db: Database, file: Song, item: Song, number: str | None, bought: bool
) -> str | None:
    """Bind the two copies of one file. If that is refused, a Link still pairs them."""
    with db.transaction(immediate=True) as conn:
        owners = [row[0] for row in conn.execute(
            "SELECT DISTINCT canonical_id FROM track_provider_bindings WHERE provider='apple' "
            "AND ? IN (library_item_id, catalog_id)", (item.id,),
        )] or [row[0] for row in conn.execute(
            "SELECT DISTINCT canonical_id FROM track_provider_bindings WHERE provider='apple' "
            "AND catalog_id=?", (number,),
        )]
        if not owners and not number:
            return "bound" if bind_library_twin(conn, file.id, {
                "id": item.id, "source_kind": "purchase" if bought else "upload",
                "artist": item.artist, "title": item.title, "album": item.album,
                "duration_ms": item.ms,
            }) else None
    if not owners:
        return _save(db, [(file.id, RemoteTrack(
            provider="apple", catalog_id=number, library_item_id=item.id, title=item.title,
            artist=item.artist, album=item.album, duration_ms=item.ms,
        ))]).get(file.id)
    return _unite(db, owners[0], file.id, twins=True) if len(owners) == 1 else None


def _unite(db: Database, left: str, right: str, *, twins: bool = False) -> str | None:
    """Bind an Apple file and its upload, or else link the two. What was kept apart stays so."""
    for how, join in (("bound", bind_twins), ("linked", link_canonical_aliases)):
        if join is bind_twins and not twins:
            continue
        try:
            with db.transaction(immediate=True) as conn:
                if _apart(conn, left, right):
                    return None
                join(conn, left, right)
            return how
        except (ReviewConflict, ReviewRejected):
            continue
    return None


# --- One song in two rows -------------------------------------------------------------

type Fits = dict[str, dict[str, tuple[Song, Song]]]  # by recording, what fits it and why
# What a service says about a song. The app's own labels stand in where it says nothing.
_LABELS = ("title", "artist", "album", "duration_ms", "isrc")


def _pairs(
    fits: Fits, ident: Identity, targets: list[Target]
) -> Iterator[tuple[str, str, Song, Song]]:
    """Two recordings where each is the only one that fits the other."""
    copies = [
        {ident.key(e.cid) for e in state.entries if e.cid}
        for target in targets for state in target.states.values()
    ]
    for key, found in sorted(fits.items()):
        other, (left, right) = next(iter(found.items()))
        if (
            key < other and len(found) == len(fits[other]) == 1
            # Two songs that stand side by side somewhere are two songs.
            and not any({key, other} <= songs for songs in copies)
        ):
            yield key, other, left, right


def _join_labels(
    db: Database, targets: list[Target], missing: dict[str, list[Wish]], report: dict
) -> None:
    """Link two songs of one playlist that are the same one, each on services the other lacks.

    YouTube Music gives a Korean song its Korean labels, for example. This needs no search,
    and a search could find another edition, which would then be added next to the first.
    """
    with db.connect() as conn:
        ident = Identity(conn)
    copies = [
        {
            provider: {ident.key(e.cid) for e in state.entries if e.cid}
            for provider, state in target.states.items()
        }
        for target in targets
    ]
    fits: Fits = defaultdict(dict)
    for copy in copies:
        for one, two in combinations(copy, 2):
            for left in (w for w in missing[one] if w.key in copy[two]):
                for right in (w for w in missing[two] if w.key in copy[one]):
                    pair = next((
                        (a, b) for a in left.releases for b in right.releases if same_song(a, b)
                    ), None)
                    if pair and left.key != right.key:
                        fits[left.key][right.key] = fits[right.key][left.key] = pair
    for _, _, left, right in _pairs(fits, ident, targets):
        if how := _unite(db, left.id, right.id):
            _note(report, how, left, right)


def _join_library(db: Database, targets: list[Target], report: dict) -> None:
    """Join two songs of the library that are the same one, each on services the other lacks.

    In the list of all tracks they stand next to each other, which is how the owner finds
    them. Two that share a service are two songs, and a third one that fits as well leaves
    open which two belong together.
    """
    songs: dict[str, list[Song]] = defaultdict(list)  # each recording, as its services name it
    on: dict[str, set[str]] = defaultdict(set)
    tried: dict[str, set[str]] = defaultdict(set)  # where its own release has been looked for
    ratings: dict[str, set[str]] = defaultdict(set)  # of its store releases
    files: dict[str, str] = {}  # the user's own, with their service
    alike: dict[str, set[str]] = defaultdict(set)  # recordings by each name of their artists
    with db.connect() as conn:
        ident = Identity(conn)
        for row in conn.execute(
            "SELECT canonical_id, provider, catalog_id, status, raw_json, "
            "display_title AS title, display_artist AS artist, display_album AS album, "
            "duration_ms, isrc, source_type IS 'upload' AS upload FROM track_provider_bindings "
            "JOIN tracks USING (canonical_id) "
            "ORDER BY upload DESC"  # two files are compared before what they are linked to
        ):
            key = ident.key(row["canonical_id"])
            # A file has no release of its own.
            tried[key].update(PROVIDERS if row["upload"] else [row["provider"]])
            if not row["catalog_id"] or row["status"] not in ("active", "unavailable"):
                continue
            raw = lookup._stored_metadata(row["raw_json"])
            song = _labelled(dict(row) | {name: raw[name] for name in _LABELS if raw.get(name)})
            songs[key].append(song)
            on[key].add(row["provider"])
            if row["upload"]:
                files[song.id] = row["provider"]
            else:
                ratings[key].add(lookup._rating_kind_from_payload(raw))
            for name in names(song.artist):
                alike[name].add(key)
    fits: Fits = defaultdict(dict)

    def compare(left: str, right: str) -> None:
        pair = next(((a, b) for a in songs[left] for b in songs[right] if same_song(a, b)), None)
        if pair:
            fits[left][right] = fits[right][left] = pair

    for keys in alike.values():
        for left, right in combinations(sorted(keys), 2):
            if not on[left] & on[right]:
                compare(left, right)
    for key in list(fits):
        for name in {name for song in songs[key] for name in names(song.artist)}:
            for other in alike[name] - {key, *fits[key]}:
                compare(key, other)
    for key, other, left, right in _pairs(fits, ident, targets):
        # Its own release comes first. Another one stands in after a lookup that found none.
        if not (on[other] & tried[key] and on[key] & tried[other]):
            continue
        # Nothing says whether a file is explicit, so only an edited version is out.
        one, two = ratings[key], ratings[other]
        if "explicit" in one ^ two if one and two else "clean" in one | two:
            continue
        # An album can have two versions of one song, each with its own code.
        codes = [{normalize_isrc(song.isrc) for song in songs[k]} - {None} for k in (key, other)]
        if all(codes) and not codes[0] & codes[1] and abs(left.ms - right.ms) > CLOSE_MS:
            continue
        pair = [left.id, right.id]
        if twins := all(cid in files for cid in pair):
            pair.sort(key=files.get)  # Apple's first
        if how := _unite(db, *pair, twins=twins):
            _note(report, how, left, right)


# --- Store releases -------------------------------------------------------------------


async def _search(
    settings: Settings, db: Database, store: SecretsStore, provider: str, wishes: list[Wish],
    memory: Searches, report: dict,
) -> None:
    budget = REQUESTS[provider]
    if provider == "spotify":
        budget = min(budget, spotify_budget.remaining(db, "backfill"))
        if budget <= 0:
            raise lookup.BudgetExhausted()
    async with AsyncExitStack() as clients:
        query = await lookup.CatalogQueries.open(
            provider, clients, db, store, settings.catalog_search_delay_seconds,
            request_budget=budget,
        )
        if provider == "spotify":
            query.spotify_budget_job = "backfill"
        until = time.monotonic() + SECONDS
        in_a_row = 0
        try:
            for group, kind in _steps(wishes):
                if time.monotonic() > until:
                    report["status"] = "time_used"
                    break
                if (
                    provider == "spotify" and not any(wish.new for wish in group)
                    and spotify_budget.remaining(db, "routine") <= OLDER_LOOKUP
                ):
                    raise lookup.BudgetExhausted()
                try:
                    await _step(db, query, group, kind, memory, report)
                    in_a_row = 0
                except ProviderAuthExpired:
                    raise
                except ProviderRequestError as exc:
                    # Go on with the next search, unless the service itself is down.
                    report["failed"] += 1
                    in_a_row += 1
                    if exc.status == 429 or in_a_row == 3:
                        raise
        finally:
            report["requests"] = query.requests_made


def _steps(wishes: list[Wish]) -> Iterator[tuple[list[Wish], str]]:
    """New songs first, then whatever finds the most songs per request."""
    groups = defaultdict(list)
    for wish in wishes:
        groups[normalize_album(wish.song.album) or wish.song.id].append(wish)
    for new in (True, False):
        for group in sorted(groups.values(), key=len, reverse=True):
            if (
                len(group) > 1 and any(wish.new for wish in group) is new
                and any("album" not in wish.done for wish in group)
            ):
                yield group, "album"
        for wish in sorted((w for w in wishes if w.new is new), key=lambda w: w.tried):
            for kind in ("title", "album"):
                if kind not in wish.done and (kind == "title" or wish.song.album):
                    yield [wish], kind


async def _step(
    db: Database, query: lookup.CatalogQueries, group: list[Wish], kind: str,
    memory: Searches, report: dict,
) -> None:
    """Search once for this album or title, and save or ask about what it shows."""
    provider = query.provider
    fit, tracks = await _look(query, group, kind, memory)
    picks, unsure = [], []
    for wish in group:
        if pick := _pick(wish, tracks, fit):
            picks.append((wish, pick))
        elif _maybe(wish, tracks):
            unsure.append(wish)
        else:
            wish.done.add(kind)
            memory.add(provider, wish.song, kind)

    def settle(wish: Wish) -> None:
        # A find that cannot be stored is not looked for again either.
        wish.done.update(("album", "title"))
        memory.add(provider, wish.song, "album", "title")

    def keep(picks: list[tuple[Wish, RemoteTrack]]) -> None:
        saved = _save(db, [(wish.song.id, track) for wish, track in picks])
        for wish, track in picks:
            how = saved.get(wish.song.id)
            if how == "refused":  # the other kind of search may still show the right one
                wish.done.add(kind)
                memory.add(provider, wish.song, kind)
            else:
                settle(wish)
            if how:
                _note(report, how, wish.song, _song(track))

    keep(picks)
    for wish in unsure:
        # Look the other way too before asking.
        other = "title" if kind == "album" else "album"
        more = []
        if other not in wish.done and (other == "title" or wish.song.album):
            _, more = await _look(query, [wish], other, memory)
        if pick := _pick(wish, [*tracks, *more]):
            keep([(wish, pick)])
            continue
        maybe = _maybe(wish, [*tracks, *more])
        settle(wish)
        asked = _ask(db, provider, wish, maybe)
        if asked:
            _note(report, "asked", wish.song, _song(maybe[0]))
        elif asked is None:  # the answer may leave another candidate to ask about
            memory.add(provider, wish.song, "album", "title", failed=True)


async def _look(
    query: lookup.CatalogQueries, group: list[Wish], kind: str, memory: Searches
) -> tuple[Fit, list[RemoteTrack]]:
    """Search once. A search that fails is left alone for a day."""
    try:
        return await _results(query, group, kind)
    except ProviderRequestError as exc:
        if exc.status != 429 and not isinstance(exc, ProviderAuthExpired):
            for wish in group:
                wish.done.add(kind)
                memory.add(query.provider, wish.song, kind, failed=True)
        raise


async def _results(
    query: lookup.CatalogQueries, group: list[Wish], kind: str
) -> tuple[Fit, list[RemoteTrack]]:
    """What a search shows. For an album, also line the songs up with the likeliest lists.

    No more lists are read once each song has a track of its own album and length.
    """
    songs = [wish.song for wish in group]
    if kind == "title":
        return Fit(), await query.search(_title_term(songs[0]))
    fit = Fit()
    albums, tracks = await _search_albums(query, _album_term(songs))
    for album in _likely(songs, albums)[:ALBUMS_READ]:
        if fit.locked or all(
            (pick := _pick(wish, tracks, fit)) and same_album(wish.song.album, _song(pick).album)
            and abs(pick.duration_ms - wish.song.ms) <= CLOSE_MS
            for wish in group
        ):
            break
        listed = await _album_tracks(query, album)
        tracks = tracks + listed
        this = line_up(songs, _songs(listed))
        if this.evidence > fit.evidence:
            fit = this
    return fit, tracks


def _pick(wish: Wish, tracks: list[RemoteTrack], fit: Fit | None = None) -> RemoteTrack | None:
    """The release that is certainly this song."""
    usable = _usable(wish, tracks)
    for pair in fit.pairs if fit else ():
        if (
            pair.song.id == wish.song.id and pair.track.id in usable
            and sure(pair, locked=fit.locked)
        ):
            return usable[pair.track.id]
    best = best_single(wish.song, _songs(usable.values()))
    return usable[best.id] if best else None


def _usable(wish: Wish, tracks: Iterable[RemoteTrack]) -> dict[str, RemoteTrack]:
    """Tracks that play, were never kept apart from this song, and fit its rating.

    Apple says of each song that it plays, the others only of one that it does not. Nothing
    says whether an upload is explicit, so only an edited version is out. Only Apple calls a
    version clean. Elsewhere it is the one that is not marked as explicit.
    """
    rating = "unknown" if wish.own else lookup._source_rating(None, wish.row)
    return {
        track.catalog_id: track for track in tracks
        if track.raw_metadata.get("is_playable", track.provider != "apple") is not False
        and not (wish.own and track.content_rating == "clean")
        and (
            lookup._is_explicit_compatible(rating, track)
            or (rating == "clean" and track.provider != "apple" and track.explicit is False)
        )
        and not lookup._candidate_blocked(wish.row, track)
    }


def _maybe(wish: Wish, tracks: Iterable[RemoteTrack]) -> list[RemoteTrack]:
    """Tracks worth a question, the best first."""
    usable = _usable(wish, tracks)
    pairs = [
        Pair(wish.song, song, abs(wish.song.ms - song.ms),
             title_rank(wish.song.title, song.title), False)
        for song in _songs(usable.values()) if wish.song.ms and song.ms
    ]
    pairs = sorted(
        (pair for pair in pairs if worth_asking(pair)),
        key=lambda p: (-p.title, not same_album(p.song.album, p.track.album), p.gap),
    )
    return [usable[pair.track.id] for pair in pairs[:CANDIDATES]]


def _save(db: Database, picks: list[tuple[str, RemoteTrack]]) -> dict[str, str]:
    """Store finds like songs seen in a playlist, then link each one that did not bind."""
    if not picks:
        return {}
    try:
        with db.transaction(immediate=True) as conn:
            return _store(conn, picks)
    except RecoveryRequired:
        if len(picks) == 1:
            log.warning("A found release could not be stored.")
            return {}
        return {cid: how for pick in picks for cid, how in _save(db, [pick]).items()}


def _store(conn: sqlite3.Connection, picks: list[tuple[str, RemoteTrack]]) -> dict[str, str]:
    provider = picks[0][1].provider
    owners = index_fresh_tracks(
        conn, {provider: {"finder": ScopeTracks([track for _, track in picks])}},
        added=set(), routine=True,
    )
    saved = {}
    for cid, track in picks:
        owner = owners.get((provider, track.catalog_id))
        if not conn.execute(
            "SELECT 1 FROM track_provider_bindings WHERE provider=? AND catalog_id=? "
            "AND canonical_id=? AND status='active'", (provider, track.catalog_id, owner),
        ).fetchone():
            continue
        if owner in group_track_ids(conn, cid):  # the song itself, or linked to it already
            saved[cid] = "bound" if owner == cid else "linked"
            continue
        if _apart(conn, cid, owner):
            saved[cid] = "refused"
            continue
        try:
            link_canonical_aliases(conn, cid, owner)
            saved[cid] = "linked"
        except (ReviewConflict, ReviewRejected):
            continue
    return saved


def _apart(conn: sqlite3.Connection, left: str, right: str) -> bool:
    """Whether someone separated these two in the Library, or a known album lists both.

    Separating them leaves no exclusion. An album can have two versions of one song.
    """
    sides = [group_track_ids(conn, cid) for cid in (left, right)]
    if sides[0] == sides[1]:
        return False  # linked
    for (before,) in conn.execute(
        "SELECT before_json FROM recording_group_history WHERE action='unlink'"
    ):
        once = {member["canonical_id"] for member in json.loads(before)["members"]}
        if all(once & side for side in sides):
            return True
    one, two = ({
        (row[0], row[1]) for row in conn.execute(
            "SELECT provider, catalog_id FROM track_provider_bindings WHERE status='active' "
            "AND catalog_id != '' AND canonical_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(side)),),
        )
    } for side in sides)
    for provider, rows in conn.execute("SELECT provider, tracks_json FROM album_tracklists"):
        listed = {(provider, track.get("catalog_id")) for track in json.loads(rows or "[]")}
        if listed & (one - two) and listed & (two - one):
            return True
    return False


def _ask(db: Database, provider: str, wish: Wish, tracks: list[RemoteTrack]) -> bool | None:
    """Raise a question. None means that it has to wait for the answer to another one."""
    if not tracks:
        return False
    with db.transaction(immediate=True) as conn:
        if _asked(conn, provider, wish.song.id, tracks):
            return None
        if wish.own:
            # An upload's earlier empty result would block the question.
            conn.execute(
                "DELETE FROM track_provider_map WHERE canonical_id=? AND provider=? "
                "AND status='unavailable' AND match_tier='unmatched' "
                "AND catalog_id IS NULL AND library_item_id IS NULL",
                (wish.song.id, provider),
            )
        reason = "multiple_candidates" if len(tracks) > 1 else "album"
        return bool(lookup._save_review_conn(conn, dict(wish.row), provider, tracks, reason))


def _asked(
    conn: sqlite3.Connection, provider: str, cid: str, tracks: list[RemoteTrack]
) -> bool:
    """Whether Review has a question about these two songs, for another service or the other way.

    One answer settles both, and a second open question would rule out a Bind.
    """
    groups = dict(conn.execute("SELECT canonical_id, group_id FROM recording_group_members"))

    def pair(left: str | None, right: str | None) -> frozenset:
        return frozenset(groups.get(cid, cid) for cid in (left, right))

    pairs = {
        pair(source, candidate.get("canonical_id"))
        for source, found in conn.execute(
            "SELECT canonical_id, candidates_json FROM review_queue WHERE status='pending'"
        ) for candidate in json.loads(found or "[]")
    }
    owners = [row[0] for track in tracks for row in conn.execute(
        "SELECT canonical_id FROM track_provider_bindings WHERE provider=? AND catalog_id=?",
        (provider, track.catalog_id),
    )]
    return any(pair(cid, owner) in pairs for owner in owners)


def _note(report: dict, how: str, song: Song, track: Song) -> None:
    report[how].append({
        "song": f"{song.artist} — {song.title}", "album": song.album,
        "found": f"{track.artist} — {track.title}", "on": track.album,
        "id": song.id, "found_id": track.id,
        "gap_ms": track.ms - song.ms if song.ms and track.ms else None,
    })


def _song(track: RemoteTrack) -> Song:
    return Song(
        track.catalog_id, track.title, track.artist, track.album, track.duration_ms, track.isrc,
        str(track.raw_metadata.get("album_id") or ""),
    )


def _songs(tracks: Iterable[RemoteTrack]) -> list[Song]:
    # Of two equal lengths the first one wins, and an explicit version is the original.
    return [_song(track) for track in sorted(tracks, key=lambda t: t.explicit is not True)]


# --- Requests -------------------------------------------------------------------------


def _plain(text: str) -> list[str]:
    return re.sub(r"[^\w\s'’]", " ", text).split()


def _first_name(songs: Sequence[Song]) -> list[str]:
    artist = Counter(song.artist for song in songs).most_common(1)[0][0]
    return _plain(re.split(r"\s*(?:&|,|;|/| feat\.? | and )\s*", artist)[0])


def _album_term(songs: Sequence[Song]) -> str:
    album = Counter(song.album for song in songs).most_common(1)[0][0]
    name = _plain(re.sub(r"[(\[].*?[)\]]", " ", album)) or _plain(album)
    return " ".join(name[:12] + _first_name(songs))


def _title_term(song: Song) -> str:
    title = re.sub(r"\.(mp3|m4a|wav|flac)$|[(\[]\s*(feat|ft|with)\b.*?[)\]]", " ", song.title,
                   flags=re.IGNORECASE)
    return " ".join(_plain(title)[:12] + _first_name([song]))


def _likely(songs: Sequence[Song], albums: Iterable[Album]) -> list[Album]:
    """Albums worth a request for their tracks, the likeliest first."""
    name, artist = songs[0].album, " ".join(sorted({song.artist for song in songs}))
    fits = {}
    for album in albums:
        if album.size is not None and 5 * album.size < 4 * len(songs):
            continue
        # Several lengths in line are proof enough. Fewer also need the artist.
        if like_album(name, album.name) and (
            len(songs) > 2 or same_people(artist, album.artist)
        ):
            fits.setdefault(album.id, album)
    return sorted(
        fits.values(),
        key=lambda a: (not same_album(name, a.name), not same_people(artist, a.artist)),
    )


async def _search_albums(
    query: lookup.CatalogQueries, term: str
) -> tuple[list[Album], list[RemoteTrack]]:
    """Albums for a search, also those that only its songs name, and those songs."""
    if query.provider == "spotify":
        params = urlencode({"type": "album,track", "q": term, "limit": 10})
        body = await query.get(f"{lookup.SPOTIFY_ORIGIN}/v1/search?{params}")
        rows = _items(body, "albums", "items")
        rows += [row["album"] for row in _items(body, "tracks", "items") if row.get("album")]
        return [
            Album(row["id"], row["name"], _names(row.get("artists")), row.get("total_tracks"),
                  spotify_artwork_url(row))
            for row in rows if row.get("id") and row.get("name")
        ], lookup._spotify_tracks(body)
    raise ConnectorNotIncluded()


async def _album_tracks(query: lookup.CatalogQueries, album: Album) -> list[RemoteTrack]:
    try:
        if query.provider == "spotify":
            return await query.spotify_album_tracks(album.id, album.name, album.artwork)
        raise ConnectorNotIncluded()
    except (KeyError, IndexError, TypeError):
        return []
    except ProviderAuthExpired:
        raise
    except ProviderRequestError as exc:
        if exc.status == 429 or is_transient_provider_error(exc):
            raise
        return []  # one album that cannot be read must not stop the others


def _items(body: dict, kind: str, rows: str) -> list[dict]:
    return [row for row in (body.get(kind) or {}).get(rows) or [] if isinstance(row, dict)]


def _names(artists: Any) -> str:
    return ", ".join(a["name"] for a in artists or [] if a.get("name"))
