"""Pure planning for per-song playlist sync. No database or provider access.

Each provider copy is read as physical entries, one per occurrence. A copy is
compared with its own checkpoint, so a swapped video or a rebinding is not a
change. Our previous writes explain their own effects first. What remains is
the user's change, which moves one desired count per recording. Every copy is
then filled up to that count. A removal is only sent after a removal was seen,
so an unidentified or newly linked entry never deletes anything.

Liked songs are planned the same way, as a list that has each song once at most.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol

from music_brain.ingest.models import valid_library_song_id

PROVIDERS = ("spotify", "apple", "ytm")
# The id of the list of liked songs, in the app and on every service.
LIKES = "likes"
# complete: whole copy, every row has a handle. partial: whole copy, but a row
# lacks a handle or the total disagrees, so nothing missing counts as removed.
# unchanged: Spotify reported the same snapshot as our checkpoint.
USABLE = frozenset({"complete", "partial", "unchanged"})
# Half a day of runs, so that a service with a bad morning does not cost a song a week.
MAX_ADD_ATTEMPTS = 6
# Runs before a song that was given up on gets one more try. About a week.
RETRY_AFTER_RUNS = 84
# Stands for the tries of an add the service confirmed but never showed. It may be
# there under an id and name we do not recognise, so it is not sent again.
CONFIRMED_MISSING = 1_000_000


@dataclass
class Entry:
    """One physical occurrence in one provider copy.

    ``handle`` names the occurrence: a Spotify track id or local file uri, an
    Apple library song id, or a YouTube Music setVideoId. For a YouTube Music like
    it is the id that was liked. ``catalog`` is the provider id used for identity.
    ``cid`` is the canonical recording, or None while unidentified. ``new`` marks
    an unidentified entry that has not been shared yet. It is shared once
    identified, unless the song is already there.
    ``hint`` is the one recording an unidentified entry's tags point to. The entry
    stands in for it: that recording is not added to this copy beside it, and
    removing the last stand-in removes the song. ``owner`` is set when the id is
    not ``cid``'s own, as after YouTube Music swapped the video: the recording it
    belongs to, or "" if none. ``alike`` has every recording the tags fit, whatever
    the entry's id says. It only tells our own adds apart.
    """

    handle: str
    catalog: str | None
    cid: str | None
    new: bool = False
    hint: str | None = None
    owner: str | None = None
    alike: frozenset[str] = frozenset()

    def dump(self) -> dict:
        row: dict = {"h": self.handle}
        if self.catalog is not None:
            row["c"] = self.catalog
        if self.cid is not None:
            row["cid"] = self.cid
        if self.new:
            row["new"] = True
        if self.hint is not None and self.cid is None:
            row["k"] = self.hint
        if self.owner is not None:
            row["o"] = self.owner
        return row

    @classmethod
    def load(cls, row: Mapping) -> Entry:
        return cls(
            str(row["h"]), row.get("c"), row.get("cid"), bool(row.get("new")), row.get("k"),
            row.get("o"),
        )


@dataclass
class Op:
    """A write for one provider copy.

    For an add, ``ok`` means the provider confirmed it, and ``handle`` is the new
    entry if the provider named it. A removal names its physical entry, and ``ok``
    means a later read no longer showed that entry.
    """

    action: str
    cid: str | None
    catalog: str
    handle: str | None = None
    ok: bool = False

    def dump(self) -> dict:
        row: dict = {"a": self.action, "c": self.catalog}
        if self.cid is not None:
            row["cid"] = self.cid
        if self.handle is not None:
            row["h"] = self.handle
        if self.ok:
            row["ok"] = True
        return row

    @classmethod
    def load(cls, row: Mapping) -> Op:
        return cls(
            str(row["a"]), row.get("cid"), str(row["c"]), row.get("h"), bool(row.get("ok")),
        )


@dataclass
class Want:
    """Desired copies of one recording. ``provider``/``catalog`` re-find a merged id.

    ``key`` is the recording key when this was last saved, so a later Bind,
    Link or merge that joins two wanted songs is noticed.
    """

    n: int
    provider: str
    catalog: str | None
    key: str | None = None

    def dump(self) -> dict:
        row = {"n": self.n, "p": self.provider, "c": self.catalog}
        if self.key is not None:
            row["k"] = self.key
        return row

    @classmethod
    def load(cls, row: Mapping) -> Want:
        return cls(int(row["n"]), str(row["p"]), row.get("c"), row.get("k"))


@dataclass
class CopyState:
    """Checkpoint for one copy: entries seen before this run's writes, then those writes."""

    remote_id: str
    entries: list[Entry]
    pending: list[Op] = field(default_factory=list)
    # Catalog ids that were sent and did not appear, with the number of tries.
    failed_adds: dict[str, int] = field(default_factory=dict)
    # Recordings whose removal is still owed here. Rechecked on the next usable read.
    owed: dict[str, int] = field(default_factory=dict)
    snapshot_id: str | None = None
    # When this copy last got a write from us.
    sent_at: str | None = None
    # Removals over a safety limit, per recording. They wait for an approved apply.
    parked: dict[str, int] = field(default_factory=dict)

    @property
    def unseen(self) -> bool:
        """Whether a read still has to show one of our writes."""
        return any(op.action != "remove" or not op.ok for op in self.pending)

    def dump(self) -> dict:
        return {
            "v": 1,
            "entries": [e.dump() for e in self.entries],
            "pending": [op.dump() for op in self.pending],
            "failed_adds": dict(sorted(self.failed_adds.items())),
            "owed": dict(sorted(self.owed.items())),
            "snapshot_id": self.snapshot_id,
            "sent_at": self.sent_at,
            "parked": dict(sorted(self.parked.items())),
        }

    @classmethod
    def load(cls, remote_id: str, row: Mapping) -> CopyState:
        return cls(
            remote_id,
            [Entry.load(e) for e in row.get("entries", [])],
            [Op.load(op) for op in row.get("pending", [])],
            {str(k): int(v) for k, v in (row.get("failed_adds") or {}).items()},
            {str(k): int(v) for k, v in (row.get("owed") or {}).items()},
            row.get("snapshot_id"),
            row.get("sent_at"),
            {str(k): int(v) for k, v in (row.get("parked") or {}).items()},
        )


@dataclass
class CopyRead:
    remote_id: str
    status: str
    entries: list[Entry] = field(default_factory=list)
    reason: str | None = None
    snapshot_id: str | None = None
    # We wrote here moments ago and the service may still answer with the older
    # list, so what is missing proves nothing yet.
    settling: bool = False


class Identity(Protocol):
    def key(self, cid: str) -> str: ...

    def resolve(self, cid: str | None, provider: str, catalog: str | None) -> str | None: ...

    def target(self, provider: str, cids: Sequence[str]) -> tuple[str, str] | None: ...


@dataclass
class CopyPlan:
    adds: list[Op] = field(default_factory=list)
    removes: list[Op] = field(default_factory=list)
    # Recordings with no exact or linked release on this provider yet.
    waiting: list[str] = field(default_factory=list)
    # Adds that were sent repeatedly but never appeared.
    exhausted: list[str] = field(default_factory=list)
    unremovable: list[tuple[str | None, str]] = field(default_factory=list)
    # Spotify's version of the list after our writes, if nobody else changed it since the read.
    version: str | None = None


@dataclass
class PlaylistPlan:
    playlist_id: str
    mirror: bool
    bootstrap: bool
    desired: dict[str, Want]
    copies: dict[str, CopyPlan]
    states: dict[str, CopyState]
    statuses: dict[str, str]
    gained: dict[str, int]
    lost: dict[str, int]
    conflicts: list[str]
    bootstrap_removed: list[str]
    unidentified: dict[str, int]
    # Occurrences actually read per copy, without entries carried by a partial read.
    sizes: dict[str, int] = field(default_factory=dict)
    # What the user changed since the last run: the service, "add" or "remove", the song.
    changes: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass
class Diff:
    kept: list[Entry] = field(default_factory=list)
    # The kept entries this read actually returned, with their kept identity.
    present: list[Entry] = field(default_factory=list)
    # Identified occurrences present before and now. Not newly identified ones.
    persist: list[Entry] = field(default_factory=list)
    gains: list[Entry] = field(default_factory=list)
    losses: list[Entry] = field(default_factory=list)
    # Unidentified entries that are gone, but whose tags named a recording.
    stand_ins: list[Entry] = field(default_factory=list)
    late: list[Entry] = field(default_factory=list)


def physical_diff(
    prev: Sequence[Entry],
    cur: Sequence[Entry],
    *,
    losses_allowed: bool,
    removed: Mapping[str, int] | None = None,
) -> Diff:
    """Pair occurrences by handle. A kept handle keeps its earlier identity.

    YouTube Music can swap the video behind an occurrence. That is not a user
    change, and it may not refill the song. Even a partial read shows our own
    removals: a handle we removed that is now missing is gone, up to the number
    of removals sent for it.
    """
    removed = Counter(removed or {})
    before: dict[str, list[Entry]] = defaultdict(list)
    after: dict[str, list[Entry]] = defaultdict(list)
    for entry in prev:
        before[entry.handle].append(entry)
    for entry in cur:
        after[entry.handle].append(entry)
    diff = Diff()
    for handle in sorted(before.keys() | after.keys()):
        old_rows, new_rows = before.get(handle, []), after.get(handle, [])
        for old, now in zip(old_rows, new_rows, strict=False):
            entry = Entry(
                handle,
                now.catalog if now.catalog is not None else old.catalog,
                old.cid or now.cid,
                new=old.new and now.cid is None,
                hint=now.hint,
                owner=now.owner,
            )
            if now.cid != entry.cid:
                same_id = entry.catalog == old.catalog
                entry.owner = now.cid or (old.owner if same_id else "")
            diff.kept.append(entry)
            diff.present.append(entry)
            if old.new and now.cid is not None:
                diff.late.append(entry)
            elif entry.cid is not None:
                diff.persist.append(entry)
        for now in new_rows[len(old_rows):]:
            entry = replace(now, new=now.cid is None)
            diff.kept.append(entry)
            diff.present.append(entry)
            if entry.cid is not None:
                diff.gains.append(entry)
        for old in old_rows[len(new_rows):]:
            if losses_allowed or removed[handle] > 0:
                removed[handle] -= 1
                if old.cid is not None and not old.new:
                    diff.losses.append(old)
                elif old.cid is None and old.hint:
                    diff.stand_ins.append(old)
            else:
                # A partial read cannot prove a removal. Keep the entry.
                diff.kept.append(old)
                if old.cid is not None and not old.new:
                    diff.persist.append(old)
    return diff


def plan_playlist(
    playlist_id: str,
    *,
    mirror: bool,
    desired: Mapping[str, Want] | None,
    states: Mapping[str, CopyState | None],
    reads: Mapping[str, CopyRead],
    ident: Identity,
    seeds: Mapping[str, Sequence[Entry] | None] | None = None,
    unliked: frozenset[str] = frozenset(),
) -> PlaylistPlan:
    """Plan one playlist. ``desired=None`` adopts it from the copies as they are now.

    On adoption every copy is filled with each recording seen on any copy,
    once. Old sync glitches left whole duplicate runs behind, so a repeat
    already present is neither copied nor deleted; one added after adoption
    syncs like any other change. A seed is the older engine's last checkpoint
    for a copy. A recording that was in a seed and is now gone from that copy
    entirely was removed by the user, so it is removed elsewhere instead of
    filled back in.

    A song is liked or it is not, so in the list of likes a second liked release
    is no second like, and an unlike takes back every release of the song. Adopting
    likes never unlikes anything: the older checkpoint also has likes that were sent
    but never showed, so one that is gone now proves nothing. Songs in ``unliked``
    were unliked in the app before adoption. One that a service still has stays
    there, and it is not liked elsewhere unless that like is new.
    """
    once = playlist_id == LIKES
    sources = ("ytm",) if mirror else PROVIDERS
    targets = ("spotify", "apple") if mirror else PROVIDERS
    bootstrap = desired is None
    copies = [p for p in PROVIDERS if p in reads]
    usable = [p for p in copies if reads[p].status in USABLE]
    key = ident.key

    def resolved(provider: str, entry: Entry) -> Entry:
        """The entry as identified today.

        It moves with its id when a review gives that id to another song. Else
        deleting a wrong song would remove the right one from the other copies.
        """
        if entry.cid is None:
            return replace(entry)
        cid = ident.resolve(entry.cid, provider, entry.catalog)
        before = cid
        if entry.owner is not None:
            before = entry.owner and ident.resolve(entry.owner, provider, entry.catalog)
        now = ident.resolve(None, provider, entry.catalog)
        if now and before and now != before:
            return replace(entry, cid=now, owner=None)
        return replace(entry, cid=cid)

    def moved(provider: str, cid: str) -> set[str]:
        """The records that an owed song's rows count as today."""
        state = states.get(provider)
        rows = [e for e in state.entries if e.cid == cid] if state else []
        return {resolved(provider, e).cid or cid for e in rows} or {
            ident.resolve(cid, provider, None) or cid
        }

    want: dict[str, Want] = {}
    joined: dict[str, dict[str, list[tuple[str, Want]]]] = defaultdict(lambda: defaultdict(list))
    for cid, item in sorted((desired or {}).items()):
        if item.n <= 0:
            continue
        current = ident.resolve(cid, item.provider, item.catalog) or cid
        joined[key(current)][item.key or key(current)].append((current, item))
    for groups in joined.values():
        # Songs wanted separately that a Bind, Link or merge has since made one
        # recording: every copy held it once per old song, so it counts as the
        # larger old count, not the sum.
        _, best = max(
            (sum(item.n for _, item in rows), old) for old, rows in groups.items()
        )
        for current, item in groups[best]:
            if current in want:
                want[current].n += item.n
            else:
                want[current] = Want(item.n, item.provider, item.catalog)

    def want_counts() -> Counter[str]:
        counts: Counter[str] = Counter()
        for cid, item in want.items():
            if item.n > 0:
                counts[key(cid)] += item.n
        return counts

    before_counts = want_counts()
    new_states: dict[str, CopyState] = {}
    kept_counts: dict[str, Counter[str]] = {}
    observed: dict[str, list[Entry]] = {}
    present: dict[str, list[Entry]] = {}
    gain_ev: dict[str, Counter[str]] = {}
    loss_ev: dict[str, Counter[str]] = {}
    gain_src: dict[str, dict[str, list[Entry]]] = {}
    loss_src: dict[str, dict[str, list[Entry]]] = {}
    late_src: dict[str, list[tuple[str, Entry]]] = defaultdict(list)
    seed_loss: dict[str, Counter[str]] = {}
    seed_gain: dict[str, Counter[str]] = {}
    unidentified: dict[str, int] = {}
    hinted: dict[str, Counter[str]] = {}
    # Songs that may be there already: adds that a partial read could not confirm
    # or rule out, and entries that a list this soon after our removal still shows.
    in_flight: dict[str, Counter[str]] = {}

    for p in copies:
        read = reads[p]
        state = states.get(p)
        if p not in usable:
            if state is not None:
                new_states[p] = replace(
                    state, entries=list(state.entries), pending=list(state.pending),
                    failed_adds=dict(state.failed_adds), owed=dict(state.owed),
                    parked=dict(state.parked),
                )
            continue
        cur = [
            Entry(e.handle, e.catalog, e.cid, hint=e.hint, owner=e.owner, alike=e.alike)
            for e in read.entries
        ]
        unidentified[p] = sum(1 for e in cur if e.cid is None)
        if state is None:
            kept = [Entry(e.handle, e.catalog, e.cid, new=e.cid is None, hint=e.hint) for e in cur]
            seen_now = kept
            seed = (seeds or {}).get(p)
            if bootstrap and seed is not None and p in sources:
                # The seed is the last synced checkpoint, so it starts this one:
                # a swapped video keeps its identity, and an occurrence a
                # partial read could not show is carried. A partial read still
                # shows what was added since.
                # A match corrected since then is corrected here as well.
                prior = []
                for e in seed:
                    cid = ident.resolve(None, p, e.catalog) or resolved(p, e).cid
                    prior.append(Entry(e.handle, e.catalog, cid, new=cid is None))
                if once:
                    _claim_moved(cur, prior, key)
                diff = physical_diff(
                    prior, cur,
                    # Of the older likes, only those stay that the service confirmed.
                    losses_allowed=once or read.status == "complete",
                )
                seed_loss[p] = Counter(key(e.cid) for e in diff.losses if e.cid)
                seed_gain[p] = Counter(key(e.cid) for e in diff.gains if e.cid)
                kept, seen_now = diff.kept, diff.present
            new_states[p] = CopyState(read.remote_id, kept, snapshot_id=read.snapshot_id)
            kept_counts[p] = Counter(key(e.cid) for e in kept if e.cid)
            hinted[p] = Counter(e.hint for e in kept if e.cid is None and e.hint)
            present[p] = seen_now
            observed[p] = [e for e in seen_now if e.cid is not None]
            continue

        whole = read.status == "complete" and not read.settling
        unsure: list[Entry] = []
        if read.settling:
            # A list this soon may still show an entry we already saw gone.
            cur, unsure = _set_aside(cur, Counter(
                op.handle for op in state.pending if op.action == "remove" and op.ok
            ))
        _claim_own_adds(cur, state, key, lambda op, p=p: ident.resolve(op.cid, p, op.catalog))
        prior = [resolved(p, e) for e in state.entries]
        if once:
            _claim_moved(cur, prior, key)
        diff = physical_diff(
            prior, cur,
            losses_allowed=whole,
            # A removal that failed is owed, so its absence on a partial read
            # proves nothing.
            removed=Counter(
                op.handle for op in state.pending
                if op.action == "remove" and op.handle and op.cid not in state.owed and not op.ok
            ),
        )
        kept_counts[p] = Counter(key(e.cid) for e in diff.kept if e.cid)
        hinted[p] = Counter(e.hint for e in diff.kept if e.cid is None and e.hint)
        # Removals are chosen by the identity each occurrence was kept under.
        present[p] = diff.present
        observed[p] = [e for e in diff.present if e.cid is not None]
        gains = Counter(key(e.cid) for e in diff.gains if e.cid)
        losses = Counter(key(e.cid) for e in diff.losses if e.cid)
        base = Counter(key(e.cid) for e in diff.persist if e.cid) + losses
        # Entries carried past this read may already be gone, so they do not make a
        # song that was put back a second copy of itself.
        showing = Counter(key(e.cid) for e in diff.present if e.cid)
        failed = Counter(state.failed_adds)
        sent_add: Counter[str] = Counter()
        sent_remove: Counter[str] = Counter()
        landed: Counter[str] = Counter()
        added: dict[str, list[Op]] = defaultdict(list)
        carried: list[Op] = []
        gone = Counter(e.handle for e in diff.losses)
        for op in state.pending:
            cid = ident.resolve(op.cid, p, op.catalog)
            if cid is None:
                continue
            if op.action == "add":
                sent_add[key(cid)] += 1
                added[key(cid)].append(Op("add", cid, op.catalog, op.handle, op.ok))
            elif op.ok:
                if read.settling:
                    carried.append(op)
            else:
                sent_remove[key(cid)] += 1
                if gone[op.handle] > 0:
                    gone[op.handle] -= 1
                    landed[key(cid)] += 1
                elif read.settling and op.cid not in state.owed:
                    carried.append(op)  # still shown by a list that may be older
        gain_here: Counter[str] = Counter()
        loss_here: Counter[str] = Counter()
        stood_in = Counter(e.hint for e in diff.stand_ins)
        for k in sorted(set().union(gains, losses, sent_add, sent_remove, stood_in)):
            delta = gains[k] - losses[k]
            user = delta
            seen_add = min(max(user, 0), sent_add[k])
            user -= seen_add
            # The exact entry we removed is gone, so one in its place is the user's.
            seen_remove = max(min(max(-user, 0), sent_remove[k]), landed[k])
            user += seen_remove
            for op in added[k][:seen_add]:
                failed.pop(op.catalog, None)
            for op in added[k][seen_add:]:
                if whole and op.ok and not once:
                    failed[op.catalog] = CONFIRMED_MISSING
                elif whole or not (op.ok or read.settling):
                    # Not in the whole copy, or never confirmed. Retry, up to a limit.
                    failed[op.catalog] += 1
                else:
                    # This read may hide the add. Wait for a whole one rather
                    # than send it again and leave a duplicate.
                    carried.append(op)
            had = base[k] + seen_add - seen_remove
            now = base[k] + delta
            wanted = before_counts[k]
            # Filling a gap up to the desired count is not a new copy, and
            # removing a surplus nobody could delete is not a removal.
            if user > 0 and not wanted:
                gain_here[k] = min(user, showing[k])  # put back since it was removed
                if once:
                    gain_here[k] = min(gain_here[k], 1)
            elif user > 0 and not once:
                gain_here[k] = max(0, min(now, showing[k]) - max(had, wanted))
            elif user < 0:
                # A row tagged as this song is still here, so it was swapped for
                # another copy of itself, such as the user's own file.
                loss_here[k] = max(0, min(had, wanted) - now - hinted[p][k])
            if stood_in[k] and now <= 0 and not hinted[p][k]:
                loss_here[k] = max(loss_here[k], min(stood_in[k], wanted))
        in_flight[p] = Counter(key(op.cid) for op in carried if op.action == "add")
        in_flight[p].update(key(e.cid) for e in unsure if e.cid)
        if p in sources:
            gain_ev[p], loss_ev[p] = gain_here, loss_here
            gain_src[p] = _by_key(diff.gains, key)
            loss_src[p] = _by_key(diff.losses, key)
            for entry in diff.late:
                late_src[key(entry.cid)].append((p, entry))
        new_states[p] = replace(
            state, entries=diff.kept, pending=carried, failed_adds=dict(failed),
            owed=dict(state.owed), parked=dict(state.parked), snapshot_id=read.snapshot_id,
        )

    gained: Counter[str] = Counter()
    lost: Counter[str] = Counter()
    for p in sources:
        for k, n in gain_ev.get(p, Counter()).items():
            gained[k] = max(gained[k], n)
        for k, n in loss_ev.get(p, Counter()).items():
            lost[k] = max(lost[k], n)
    conflicts = sorted(k for k in gained if gained[k] > 0 and lost[k] > 0)
    changes = []
    for action, found, rows_of in (("add", gain_ev, gain_src), ("remove", loss_ev, loss_src)):
        for p, songs in found.items():
            changes.extend(
                (p, action, rows_of[p][k][0].cid)
                for k in sorted(songs) if songs[k] > 0 and rows_of[p].get(k)
            )

    removed: set[str] = set()
    if bootstrap:
        first: dict[str, tuple[str, Entry]] = {}
        for p in sources:
            if p not in usable:
                continue
            for entry in observed[p]:
                first.setdefault(key(entry.cid), (p, entry))
        for p, gone in seed_loss.items():
            for k in gone:
                if once or kept_counts[p][k] or hinted[p][k]:
                    continue
                if not any(g[k] for g in seed_gain.values()):
                    removed.add(k)
        for k in sorted(first):
            if k in removed or k in unliked and not any(g[k] for g in seed_gain.values()):
                continue
            p, entry = first[k]
            want[entry.cid] = Want(1, p, entry.catalog)
    else:
        for k in sorted(set(gained) | set(lost)):
            net = gained[k] - lost[k]
            if net > 0:
                p = next(p for p in sources if gain_ev.get(p, Counter())[k] == gained[k])
                entry = gain_src[p][k][0]
                item = want.setdefault(entry.cid, Want(0, p, entry.catalog))
                item.n += net
            elif net < 0:
                p = next(p for p in sources if loss_ev.get(p, Counter())[k] == lost[k])
                prefer = {e.cid for e in loss_src[p].get(k, ())}
                _reduce(want, key, k, -net, prefer)
        counts = want_counts()
        for k in sorted(late_src):
            if counts[k] == 0 and not lost[k]:
                p, entry = late_src[k][0]
                want[entry.cid] = Want(1, p, entry.catalog)
    after = want_counts()
    removal_keys = {k for k in set(gained) | set(lost) if gained[k] < lost[k]} | removed
    for state in new_states.values():
        for entry in state.entries:
            if entry.cid is None and entry.hint in removal_keys:
                # It stood in for a song that is gone. It must not bring it back.
                entry.new = False

    candidates: dict[str, list[str]] = defaultdict(list)
    for cid, _ in sorted(want.items(), key=lambda kv: (-kv[1].n, kv[0])):
        candidates[key(cid)].append(cid)
    for p in PROVIDERS:
        for entry in observed.get(p, ()):
            options = candidates[key(entry.cid)]
            if entry.cid not in options:
                options.append(entry.cid)
    removal_prefer = {
        k: {e.cid for src in loss_src.values() for e in src.get(k, ())} for k in removal_keys
    }

    rows: dict[str, dict[str, int]] = {p: {} for p in PROVIDERS}
    for p in copies:
        for i, entry in enumerate(reads[p].entries):
            if entry.cid:
                rows[p].setdefault(key(entry.cid), i)
    # A checkpoint may be from before the order was saved, so it is only a last resort.
    saved = {p for p in copies if reads[p].status == "unchanged"}

    def place(k: str) -> tuple[int, int, str]:
        """Where a song stands in the copy it comes from, or else in another one."""
        home = next(want[cid].provider for cid in candidates[k] if cid in want)
        order = sorted((home, *PROVIDERS), key=lambda p: p in saved)
        p = next((p for p in order if k in rows.get(p, ())), None)
        return (PROVIDERS.index(p), rows[p][k], k) if p else (len(PROVIDERS), 0, k)

    # New songs go out in that order, so the movements of a symphony stay in a row.
    # A list of likes starts with the newest one, so there the oldest goes first.
    in_order = sorted(after, key=place, reverse=once)

    plans: dict[str, CopyPlan] = {}
    for q in copies:
        if q not in targets:
            continue
        plan = plans[q] = CopyPlan()
        state = new_states.get(q)
        if state is None:
            continue
        if q not in usable:
            # Owe the removal until this copy can be read again.
            for k in sorted(removal_keys):
                cid = (
                    _representative(state, key, k, removal_prefer[k])
                    or next(iter(candidates.get(k, ())), None)
                )
                if cid is not None:
                    state.owed[cid] = after[k]
            continue
        # Review can move an owed song to another record. So does its parked mark,
        # or the removal would no longer wait for an approval.
        owed, state.owed = state.owed, {}
        owed_songs: dict[str, set[str]] = defaultdict(set)
        for cid in sorted(set().union(*(moved(q, cid) for cid in owed))):
            if not gained[key(cid)]:
                owed_songs[key(cid)].add(cid)
        state.parked = dict(Counter(
            now for cid, n in state.parked.items() for now in moved(q, cid) for _ in range(n)
        ))
        shown = Counter(key(e.cid) for e in observed[q])
        # New removals go first, so one that keeps failing cannot hold them up.
        for k in sorted(removal_keys | set(owed_songs), key=lambda k: (k not in removal_keys, k)):
            if once and after[k]:
                continue  # liked again
            # Only occurrences this read showed can be removed. One carried
            # past a partial read may already be gone, so owe the rest until a
            # read shows it again. Owe what the service cannot remove as well.
            surplus = shown[k] - after[k]
            # The release the owner dropped goes first, else one that stood in for it.
            here = {e.cid for e in observed[q] if key(e.cid) == k}
            dropped = removal_prefer.get(k) or owed_songs[k]
            dropped = dropped - want.keys() or dropped
            prefer = dropped & here or here - want.keys() or dropped
            ops: list[Op] = []
            if surplus > 0:
                ops, reason = (
                    _unlike(observed[q], k, key) if once
                    else choose_removals(q, observed[q], present[q], k, surplus, key, prefer)
                )
                plan.removes.extend(ops)
                if reason:
                    plan.unremovable.append((_representative(state, key, k, prefer), reason))
            if kept_counts[q][k] + in_flight.get(q, Counter())[k] - after[k] > len(ops):
                cid = _representative(state, key, k, prefer)
                if cid is not None:
                    state.owed[cid] = after[k]
        # Only songs still missing keep their count of failed tries.
        tries, state.failed_adds = state.failed_adds, {}
        for k in in_order:
            # An unidentified entry tagged as this recording already fills a
            # copy, and so does an earlier add still waiting for a whole read.
            need = (
                after[k] - kept_counts[q][k] - hinted[q][k]
                - in_flight.get(q, Counter())[k]
            )
            if need <= 0:
                continue
            held = Counter(e.cid for e in state.entries if e.cid and key(e.cid) == k)
            for wanted in candidates[k]:
                lacking = want[wanted].n - held[wanted] if wanted in want else 0
                if need <= 0 or lacking <= 0:
                    continue
                # Send the release this copy lacks, not another copy of one it has.
                found = ident.target(q, [wanted, *(c for c in candidates[k] if c != wanted)])
                if found is None:
                    plan.waiting.append(wanted)
                    continue
                catalog, cid = found
                if any(
                    catalog in (e.catalog, e.handle) and e.cid and key(e.cid) != k
                    for e in state.entries
                ):
                    # The id is here already, on a row that counts as another song.
                    continue
                # One linked release can stand in for several that q does not have.
                n = min(need, want[wanted].n - held[cid])
                if n <= 0:
                    continue
                # Tries count against the release sent, so a corrected match starts over.
                tried = tries.get(catalog, 0)
                if tried >= MAX_ADD_ATTEMPTS:
                    # Given up on for now. Count the runs, then allow one more try.
                    again = MAX_ADD_ATTEMPTS + RETRY_AFTER_RUNS <= tried < CONFIRMED_MISSING
                    tried = MAX_ADD_ATTEMPTS - 1 if again else tried + 1
                if tried:
                    state.failed_adds[catalog] = tried
                if tried >= MAX_ADD_ATTEMPTS:
                    plan.exhausted.append(wanted)
                    continue
                plan.adds.extend(Op("add", cid, catalog) for _ in range(n))
                held[cid] += n
                need -= n

    for p in usable:
        # Save the order of the read too, for a run that finds this copy unchanged.
        spot = {e.handle: i for i, e in reversed([*enumerate(reads[p].entries)])}
        new_states[p].entries.sort(key=lambda e: spot.get(e.handle, len(spot)))
    for cid, item in want.items():
        item.key = key(cid)
    return PlaylistPlan(
        playlist_id=playlist_id,
        mirror=mirror,
        bootstrap=bootstrap,
        desired=want,
        copies=plans,
        states=new_states,
        statuses={p: reads[p].status for p in copies},
        gained={k: gained[k] - lost[k] for k in gained if gained[k] > lost[k]},
        lost={k: lost[k] - gained[k] for k in lost if lost[k] > gained[k]},
        conflicts=conflicts,
        # What no copy has any more needs no removal.
        bootstrap_removed=sorted(k for k in removed if any(c[k] for c in kept_counts.values())),
        unidentified=unidentified,
        sizes={p: len(entries) for p, entries in present.items()},
        changes=changes,
    )


def _claim_own_adds(cur: Sequence[Entry], state: CopyState, key, resolve) -> None:
    """Keep the song we sent on the entry it became.

    A provider can show an add under another catalog id, which would look like
    a new song from the user and a failed add. YouTube Music names the entry it
    created. Elsewhere a new entry must be tagged as the song we sent.
    """
    # Apple can also list it as one more row of a library song that is there already.
    fresh, _ = _set_aside(cur, Counter(e.handle for e in state.entries))
    named: dict[str, str] = {}
    unnamed: dict[str, list[str]] = defaultdict(list)
    for op in state.pending:
        cid = resolve(op) if op.action == "add" else None
        if cid is None:
            continue
        if op.handle:
            named[op.handle] = cid
        else:
            unnamed[key(cid)].append(cid)

    def claim(entry: Entry, cid: str | None) -> None:
        if entry.cid != cid:
            entry.cid, entry.owner = cid, entry.cid or ""

    for entry in fresh:
        claim(entry, named.get(entry.handle, entry.cid))
    left = Counter({k: len(cids) for k, cids in unnamed.items()})
    others = []
    for entry in fresh:
        if entry.cid and left[key(entry.cid)] > 0:
            left[key(entry.cid)] -= 1
        else:
            others.append(entry)
    for entry in others:
        k = next((k for k in sorted(entry.alike) if left[k] > 0), None)
        if k is not None and entry.handle not in named:
            left[k] -= 1
            claim(entry, unnamed[k][0])


def _claim_moved(cur: Sequence[Entry], prior: Sequence[Entry], key) -> None:
    """Keep the song on the release that a service moved its like to.

    YouTube Music replaces the video of a song, and Apple and Spotify its store
    number. The old like is then gone, and a new one has the tags of the same song.
    """
    here = {e.handle for e in cur} | {e.catalog for e in cur}
    liked = {key(e.cid) for e in cur if e.cid}
    gone = {
        key(e.cid): e.cid for e in prior
        if e.cid and e.handle not in here and key(e.cid) not in liked
    }
    known = {e.handle for e in prior}
    for entry in cur:
        if entry.handle not in known:
            k = next((k for k in sorted(entry.alike) if k in gone), None)
            if k is not None:
                entry.cid, entry.owner = gone.pop(k), entry.cid or ""


def _set_aside(
    entries: Sequence[Entry], handles: Counter[str | None]
) -> tuple[list[Entry], list[Entry]]:
    """Split off the entries that have these handles, one for each time a handle is listed."""
    kept, aside = [], []
    for entry in entries:
        if handles[entry.handle] > 0:
            handles[entry.handle] -= 1
            aside.append(entry)
        else:
            kept.append(entry)
    return kept, aside


def confirm_writes(
    state: CopyState, seen: Sequence[Entry], provider: str, ident: Identity, *, adds: bool = True
) -> int:
    """Settle our own writes that a fresh read shows. Return how many adds it showed.

    An add moves from pending into the checkpoint. Until it has been seen, its
    absence means it failed and it is sent again. Once seen, a later absence is
    the user's removal. An entry we removed leaves the checkpoint, so the song
    counts as new if the user puts it back. Whatever else changed in this read is
    left for the next run to plan. Without ``adds``, so are all adds.
    """
    key = ident.key
    shown = Counter(e.handle for e in seen)
    for op in state.pending:
        if op.action == "remove" and not op.ok and op.cid not in state.owed:
            rows = [e for e in state.entries if e.handle == op.handle]
            if len(rows) > shown[op.handle]:
                state.entries.remove(rows[0])
                op.ok = True
    if not adds:
        return 0
    seen = [Entry(e.handle, e.catalog, e.cid, hint=e.hint, alike=e.alike) for e in seen]
    _claim_own_adds(seen, state, key, lambda op: ident.resolve(op.cid, provider, op.catalog))
    known = Counter(e.handle for e in state.entries)
    fresh: dict[str, list[Entry]] = defaultdict(list)
    for entry in seen:
        if known[entry.handle] > 0:
            known[entry.handle] -= 1
        elif entry.cid:
            fresh[key(entry.cid)].append(entry)
    left = []
    for op in state.pending:
        cid = ident.resolve(op.cid, provider, op.catalog) if op.action == "add" else None
        if cid is None or not fresh[key(cid)]:
            left.append(op)
            continue
        entry = fresh[key(cid)].pop()
        state.entries.append(replace(entry))
        state.failed_adds.pop(op.catalog, None)
    found = len(state.pending) - len(left)
    state.pending = left
    return found


def choose_removals(
    provider: str,
    identified: Sequence[Entry],
    every: Sequence[Entry],
    k: str,
    surplus: int,
    key,
    prefer: set[str],
) -> tuple[list[Op], str | None]:
    """Pick physical entries a provider can remove exactly. Return a reason for any shortfall."""
    mine = sorted(
        (e for e in identified if key(e.cid) == k),
        key=lambda e: (e.cid not in prefer, e.handle),
    )
    if surplus < len(mine):
        # Some stay. Another release must not go in place of one that cannot.
        mine = [e for e in mine if e.cid in prefer] or mine
        surplus = min(surplus, len(mine))
    ops: list[Op] = []
    reason = None
    if provider == "spotify":
        # Spotify removes every copy of a track id at once.
        copies = Counter(e.handle for e in every)
        left = surplus
        for handle in sorted(dict.fromkeys(e.handle for e in mine), key=copies.__getitem__):
            if copies[handle] <= left:
                ops.extend(
                    Op("remove", e.cid, e.catalog or handle, handle)
                    for e in mine if e.handle == handle
                )
                left -= copies[handle]
        if left:
            reason = "spotify_repeat"
    elif provider == "apple":
        catalogs = Counter(e.catalog for e in every if e.catalog)
        handles = Counter(e.handle for e in every)
        for e in mine:
            if len(ops) == surplus:
                break
            if not e.catalog or valid_library_song_id(e.catalog):
                reason = "apple_library_only"
            elif catalogs[e.catalog] != 1 or handles[e.handle] != 1:
                reason = "apple_repeat"
            else:
                ops.append(Op("remove", e.cid, e.catalog, e.handle))
        if len(ops) == surplus:
            reason = None
        elif reason is None:
            reason = "apple_unremovable"
    else:
        for e in mine:
            if len(ops) == surplus:
                break
            # A Recap row's synthetic key is no setVideoId.
            if e.catalog and not e.handle.startswith("v:"):
                ops.append(Op("remove", e.cid, e.catalog, e.handle))
        if len(ops) < surplus:
            reason = "ytm_unremovable"
    return ops, reason


def _unlike(identified: Sequence[Entry], k: str, key) -> tuple[list[Op], None]:
    """Take back the like of every release of a song. Each one is named by its own id."""
    return [
        Op("remove", e.cid, e.catalog or e.handle, e.handle)
        for e in identified if key(e.cid) == k
    ], None


def _by_key(entries: Sequence[Entry], key) -> dict[str, list[Entry]]:
    found: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        if entry.cid:
            found[key(entry.cid)].append(entry)
    return found


def _reduce(want: dict[str, Want], key, k: str, n: int, prefer: set[str]) -> None:
    for cid in sorted((c for c in want if key(c) == k), key=lambda c: (c not in prefer, c)):
        take = min(n, want[cid].n)
        want[cid].n -= take
        n -= take
        if want[cid].n <= 0:
            del want[cid]
        if n <= 0:
            return


def _representative(state: CopyState, key, k: str, prefer: set[str]) -> str | None:
    """A song of this recording that the copy has, or was sent and may have."""
    rows = (*state.entries, *state.pending)
    songs = (row.cid for row in rows if row.cid and key(row.cid) == k)
    return min(songs, key=lambda cid: cid not in prefer, default=None)
