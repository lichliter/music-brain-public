"""A YouTube Music setVideoId is an occurrence, not a recording.

When that handle stays and the video id changes, the playlist did not remove
the previous recording and did not append the new one. Title, duration, and
ISRC are not evidence: another copy of the same edition can already sit on a
different handle. The previous recording stays on its row. The replacement
video is not matched, rebound, or pushed to peers, and it is not written back
onto the replaced handle.

A video that was already a Like stays a Like. Playlist uncertainty must not
rewrite or drop it, and it must not invent a Like for either recording.

A later likes-only read uses the hold stored on the playlist row. Each
physical replacement on that handle extends the veto even if the playlist
checkpoint no longer identifies the occurrence. A conflicting checkpoint
or simultaneous replacements leave the history ambiguous. The hold
releases only when that same read shows the handle on the kept video, a
complete Likes read confirms that video and each independently liked
replacement exactly once, and every Apple or Spotify copy already linked
to the row is in the read. Likes alone cannot settle the
playlist row. A projected checkpoint, a missing or partial playlist, or a peer
that is still absent keeps the row, so the absence recorded during the swap
is not a new deletion and the copy is not opened again when it returns.
An Apple stamp is cleared only when that copy's identity was in this read and
the stamp names this playlist. The Apple copy has to be one non-blank catalog
on the stored library handle. A missing, ambiguous, blank, or other-playlist
stamp stays.

Before any hold exists, a requested two-way playlist that is missing or
partial cannot separate a handle change from a real unlike. When its last
complete snapshot held the lost Like on a stable setVideoId and the same
Likes read also gained a video, that Likes read stays untrusted until a
complete playlist check. Only a guarded, positive-only Likes pass can use
an owned short playlist to rule out a hidden handle change. Its exact
checkpoint must still agree on every handle. The playlist stays unread,
and a possible replacement and its owners stay out of the sync.
A complete empty playlist, a likes-only request, an ignored playlist, an
unrelated missing playlist, or a loss with no gain follows normal sync rules.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Any

from music_brain.ingest.snapshots import _json_items
from music_brain.sync.snapshots import load_json
from music_brain.sync.ytm_private import _owned_remote


@dataclass(frozen=True)
class HeldOccurrence:
    playlist_id: str
    handle: str
    item_id: int | None
    kept_catalog: str
    replacement_catalogs: tuple[str, ...]
    ambiguous: bool
    retain_when_missing: bool = False
    # A collision including the original can be rechecked against this exact
    # pair. It remains ambiguous to all ordinary swap and projection paths.
    contention: str | None = None
    restored_handle: str | None = None  # read evidence only, never persisted


def _accumulate_replacements(
    prior: HeldOccurrence, current: HeldOccurrence,
) -> HeldOccurrence:
    """Extend a veto without changing the saved item, handle or kept video."""
    catalogs = dict.fromkeys(prior.replacement_catalogs + current.replacement_catalogs)
    # Different videos on separate reads can still identify one occurrence.
    # Never infer that history from a legacy or conflicting locator.
    ambiguous = (
        prior.ambiguous or current.ambiguous or prior.item_id is None
        or prior.item_id != current.item_id or prior.playlist_id != current.playlist_id
        or prior.handle != current.handle or prior.kept_catalog != current.kept_catalog
    )
    return replace(
        prior, replacement_catalogs=tuple(catalogs), ambiguous=ambiguous,
        contention=prior.contention if prior == current else None,
    )


@dataclass(frozen=True)
class HandleObservation:
    """Video ids actually returned for one setVideoId, before projection."""

    playlist_id: str
    handle: str
    catalogs: tuple[str, ...]


@dataclass(frozen=True)
class SwapPlan:
    holds: tuple[HeldOccurrence, ...] = ()
    # Keep the exact receipts so two reads cannot release different siblings
    # merely because both reported a release on the same playlist.
    releases: tuple[HeldOccurrence, ...] = ()
    rewrite: tuple[tuple[str, str], ...] = ()
    drop: frozenset[str] = frozenset()
    inject: frozenset[str] = frozenset()
    # Empty catalogs mark a projected or isolated read. It can supply a veto
    # through the holds, but cannot release an occurrence or authorize a write.
    observations: tuple[HandleObservation, ...] = ()
    # An isolated YTM copy also withholds its peers from discovery and planning.
    isolated_playlists: frozenset[str] = frozenset()

    @property
    def playlist_ids(self) -> frozenset[str]:
        return frozenset(hold.playlist_id for hold in self.holds)

    @property
    def release_playlists(self) -> frozenset[str]:
        return frozenset(hold.playlist_id for hold in self.releases)

    @property
    def released_item_ids(self) -> tuple[int, ...]:
        return tuple(sorted(h.item_id for h in self.releases if h.item_id is not None))

    @property
    def blocked_catalogs(self) -> frozenset[str]:
        """Video ids that must not be matched onto an existing recording."""
        return frozenset(catalog for catalog, _kept in self.rewrite) | self.drop

    def rewrite_map(self) -> dict[str, str]:
        return dict(self.rewrite)

    def mask_isolated_playlists(self, fresh: MappingLike) -> None:
        """Do not discover or append through another copy of a held playlist."""
        if self.isolated_playlists:
            for _, scopes in _mapping_items(fresh):
                for pid in self.isolated_playlists:
                    if (name := "playlist:" + pid) in scopes:
                        scopes[name] = None


def blocked_ytm_swap_catalogs(conn: sqlite3.Connection, fresh: MappingLike) -> frozenset[str]:
    plan = describe_ytm_video_swaps(conn, fresh)
    return plan.blocked_catalogs & {
        catalog for hold in plan.holds if not _keeps_its_song(conn, hold)
        for catalog in hold.replacement_catalogs
    }


def _keeps_its_song(conn: sqlite3.Connection, hold: HeldOccurrence) -> bool:
    """Whether this row is safe without a hold, because the per-song sync adopted its playlist.

    That sync's checkpoint keeps the song of a swapped row and notes whose the video is
    (``o``). A row that came to it without its song has no such note. It would take the
    song of the replacement, and the other services would get that song.
    """
    return conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM playlist_sync_state WHERE playlist_id=:playlist AND adopted_at != '')
          AND NOT EXISTS (
            SELECT 1 FROM playlist_sync_copies c, json_each(c.state_json, '$.entries') row
            WHERE c.playlist_id=:playlist AND c.provider='ytm'
              AND json_extract(row.value, '$.h')=:handle
              AND json_extract(row.value, '$.c') IS NOT :kept
              AND json_extract(row.value, '$.o') IS NULL
          )
        """,
        {"playlist": hold.playlist_id, "handle": hold.handle, "kept": hold.kept_catalog},
    ).fetchone()[0] == 1


def describe_ytm_video_swaps(
    conn: sqlite3.Connection, fresh: MappingLike, *,
    contention_window=None,
) -> SwapPlan:
    """Prove handle changes from a complete playlist read, and keep stored holds."""
    stored = _load_stored(conn)
    primaries = dict(conn.execute(
        "SELECT a.catalog_id, m.catalog_id FROM track_provider_aliases a "
        "JOIN track_provider_map m USING (canonical_id,provider) "
        "WHERE a.provider='ytm' AND m.status='active' AND m.catalog_id IS NOT NULL"
    ))
    pending: dict[str, dict[str, list[HeldOccurrence]]] = defaultdict(lambda: defaultdict(list))
    for hold in stored:
        pending[hold.playlist_id][hold.handle].append(hold)
    stored_ids = {hold.item_id for hold in stored if hold.item_id is not None}

    active: list[HeldOccurrence] = []
    released: list[HeldOccurrence] = []
    isolated: set[str] = set()
    observations: dict[tuple[str, str], tuple[str, ...]] = {}
    # Only a Like that was already on the last YouTube snapshot may be preserved.
    # Relabeling a brand-new video as that recording would publish a new Like.
    previously_liked = _liked_catalogs(conn)
    ytm = _scope_map(fresh.get("ytm"))
    likes = ytm.get("likes")

    for name, tracks in ytm.items():
        if not name.startswith("playlist:") or not _complete_tracks(tracks):
            continue
        playlist_id = name[9:]
        if playlist_id in isolated:
            # An unowned result cannot replace or release a stored hold.
            continue
        curr_groups = _current_groups(tracks)
        if _contested_groups(curr_groups):
            isolated.add(playlist_id)
        previous = _snapshot_rows(conn, playlist_id)
        held = pending.pop(playlist_id, {})
        if previous is None and not held:
            continue
        prev_groups, prev_protected = _previous_groups(previous or [])
        # Follow saved occurrences by their own locators, even when the checkpoint
        # has lost the row or now calls a replacement the original. A conflicting
        # checkpoint cannot supply playlist membership, ownership or release proof.
        aligned = _aligned_holds(held, previous or [])
        if len(aligned) != len(held) or any(
            len(curr_groups.get(handle, ())) > 1 for handle in held
        ):
            isolated.add(playlist_id)
        # A transient collision remains isolated until a guarded read
        # proves the exact original and the addition on separate handles.
        restored = None
        collision = next((h for group in held.values() for h in group if h.contention), None)
        if collision:
            if len(held) == 1 and playlist_id not in isolated:
                restored = _restored_pair(
                    conn, fresh, collision, likes, previously_liked,
                    contention_window,
                )
            if not restored:
                isolated.add(playlist_id)
        for handle, curr_rows in curr_groups.items():
            observations[(playlist_id, handle)] = (
                () if playlist_id in isolated else _observed_catalogs(curr_rows)
            )
        for handle, group in held.items():
            if restored:
                released.append(restored)
                continue
            rows = curr_groups.get(handle, [])
            seen = observations.get((playlist_id, handle), ())
            if (
                seen == (group[0].kept_catalog,)
                and _can_release_hold(conn, fresh, group, likes, previously_liked)
            ):
                released.extend(group)
                continue
            # Projection invalidates positive proof for the entire handle, but
            # cannot hide real siblings or contribute a replacement of its own.
            raw = tuple(_catalog(t.catalog_id) for t in rows if not _is_projected(t))
            for hold in group:
                replacements = tuple(c for c in raw if c != hold.kept_catalog)
                if replacements:
                    proven = (
                        handle in aligned and len(rows) == 1
                        and replacements[0] not in prev_protected
                    )
                    repeated = (
                        raw == (hold.kept_catalog, *hold.replacement_catalogs)
                        and len(rows) == len(raw) and handle in aligned
                    )
                    current = replace(
                        hold, replacement_catalogs=replacements, ambiguous=not proven,
                        contention=hold.contention if repeated else None,
                    )
                    hold = _accumulate_replacements(hold, current)
                elif not rows and playlist_id not in isolated:
                    hold = replace(hold, retain_when_missing=True)
                active.append(hold)

        # Only first-time swaps derive their kept identity from the checkpoint.
        for handle, prev_rows in prev_groups.items():
            curr_rows = curr_groups.get(handle, [])
            if handle in held or not curr_rows or any(_is_projected(t) for t in curr_rows):
                continue
            prev_cats = [row["catalog"] for row in prev_rows]
            curr_cats = [_catalog(track.catalog_id) for track in curr_rows]
            # A user-approved alias on the same handle is still this occurrence.
            if sorted(prev_cats) == sorted(curr_cats) or (
                len(prev_cats) == len(curr_cats) == 1
                and primaries.get(prev_cats[0], prev_cats[0])
                == primaries.get(curr_cats[0], curr_cats[0])
            ):
                continue
            new_catalog = curr_cats[0] if len(prev_rows) == 1 and len(curr_rows) == 1 else ""
            proven = bool(
                new_catalog and new_catalog != prev_cats[0] and new_catalog not in prev_protected
            )
            # A video previously on another handle makes ownership ambiguous.
            # It still vetoes a Like gain, even if that other handle also changed.
            replacements = tuple(dict.fromkeys(
                catalog for catalog in curr_cats if catalog and catalog not in prev_cats
            ))
            for row in prev_rows:
                # A second checkpoint handle cannot overwrite a saved locator.
                if row["item_id"] in stored_ids:
                    continue
                hold = HeldOccurrence(
                    playlist_id, handle, row["item_id"], row["catalog"], replacements,
                    not proven or row["item_id"] is None,
                )
                if (
                    not held and len(prev_rows) == len(replacements) == 1
                    and curr_cats == [hold.kept_catalog, replacements[0]]
                    and replacements[0] not in prev_protected
                ):
                    hold = replace(hold, contention=_pair_receipt(conn, fresh, hold, likes))
                active.append(hold)

    for pid, unread in pending.items():
        for group in unread.values():
            if any(h.contention for h in group):
                isolated.add(pid)
            active.extend(group)

    held_ids = {hold.item_id for hold in active if hold.item_id is not None}
    rewrite: dict[str, str] = {}
    drop: set[str] = set()
    inject: set[str] = set()
    for hold in active:
        if hold.kept_catalog and hold.kept_catalog in previously_liked:
            inject.add(hold.kept_catalog)
        for catalog in hold.replacement_catalogs:
            if not catalog or catalog == hold.kept_catalog:
                continue
            # Only the Likes checkpoint can establish an independent Like.
            # Another playlist may itself have lost this video in a swap.
            if catalog in previously_liked:
                inject.add(catalog)
                continue
            if (
                not hold.ambiguous
                and len(hold.replacement_catalogs) == 1
                and hold.kept_catalog in previously_liked
            ):
                rewrite[catalog] = hold.kept_catalog
            else:
                drop.add(catalog)
    observed = tuple(
        HandleObservation(playlist_id, handle, catalogs)
        for (playlist_id, handle), catalogs in sorted(observations.items())
    )
    return SwapPlan(
        tuple(active),
        tuple(hold for hold in released if hold.item_id not in held_ids),
        tuple(sorted(rewrite.items())),
        frozenset(drop),
        frozenset(inject),
        observed,
        frozenset(isolated),
    )


type MappingLike = Any


def _mapping_items(fresh: MappingLike):
    if isinstance(fresh, dict):
        return fresh.items()
    return ()


def _scope_map(scopes: Any) -> dict[str, Any]:
    return dict(scopes) if isinstance(scopes, dict) else {}


def _is_projected(track: object) -> bool:
    raw = getattr(track, "raw_metadata", None)
    return isinstance(raw, dict) and bool(raw.get("ytm_swap_projected"))


def _complete_tracks(tracks: object) -> bool:
    return isinstance(tracks, list) and not getattr(tracks, "unidentifiable_count", 0)


def _observed_catalogs(tracks: list[Any]) -> tuple[str, ...]:
    if any(_is_projected(track) for track in tracks):
        return ()
    return tuple(
        catalog
        for track in tracks
        if (catalog := _catalog(getattr(track, "catalog_id", None)))
    )


def _complete_checkpoint(conn, provider, scope):
    row = conn.execute(
        """SELECT snapshot_json FROM sync_snapshots
           WHERE provider=? AND scope=? AND latest_read_complete=1""", (provider, scope),
    ).fetchone()
    return _json_items(row[0]) if row else None


def _pair_receipt(conn, fresh, hold, likes):
    """Pin a one-row original and one exact, independently liked addition on both peers."""
    name = "playlist:" + hold.playlist_id
    apple = _scope_map(fresh.get("apple")).get(name)
    ytm = fresh["ytm"][name]
    videos = (hold.kept_catalog, *hold.replacement_catalogs)
    if (
        not hold.item_id or not _owned_remote(conn, name)
        or not _complete_tracks(apple) or len(apple) != 2 or len(ytm) != 2
        or tuple(t.catalog_id for t in ytm) != videos or ytm[0].library_item_id != hold.handle
        or apple[0].library_item_id == apple[1].library_item_id
        or not _likes_resolved(likes, [hold], set(videos))
        or getattr(likes, "ytm_parse_failures", 0)
    ):
        return None
    # Neither a new Like nor a different owner on the other checkpoint
    # can establish the independent origins of the two videos.
    owners = []
    for scope in ("likes", "live:likes"):
        items = _complete_checkpoint(conn, "ytm", scope)
        saved = []
        for video in videos:
            matches = [r for r in items or () if r.get("catalog_id") == video]
            if (
                len(matches) != 1 or not _catalog(matches[0].get("canonical_id"))
                or matches[0].get("ytm_swap_projected") or matches[0].get("ytm_like_disputed")
            ):
                return None
            saved.append(matches[0]["canonical_id"])
        if saved[0] == saved[1] or (owners and owners != saved):
            return None
        owners = saved

    proof = [hold.playlist_id, hold.item_id, owners, apple[1].library_item_id]
    for provider, tracks in (("ytm", ytm), ("apple", apple)):
        for track, owner in zip(tracks, owners, strict=True):
            if (
                track.provider != provider or _is_projected(track)
                or not track.library_item_id
                or _handle(track.library_item_id) != track.library_item_id
            ):
                return None
            primary = conn.execute(
                """SELECT canonical_id FROM track_provider_bindings
                   WHERE provider=? AND catalog_id=? AND status='active' AND id>0""",
                (provider, track.catalog_id),
            ).fetchall()
            if len(primary) != 1 or primary[0][0] != owner:
                return None
        remote = _playlist_remote(conn, hold.playlist_id, provider)
        handle = tracks[0].library_item_id
        links = conn.execute(
            """SELECT i.id,i.canonical_id,m.provider_item_id,i.provider_item_meta_json
               FROM playlist_items i
               LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider=?
               WHERE i.playlist_id=? AND i.deleted_at IS NULL""", (provider, hold.playlist_id),
        ).fetchall()
        if (
            not remote or len(links) != 1
            or links[0][:3] != (hold.item_id, owners[0], f"{remote}:{handle}")
        ):
            return None
        meta = load_json(links[0][3])
        if not isinstance(meta, dict) or ("ytm_video_swap" in meta) != bool(hold.contention):
            return None
        proof.extend([remote, tracks[1].catalog_id])
        for scope in (name, "live:" + name):
            items = _complete_checkpoint(conn, provider, scope)
            if (
                not items or len(items) != 1 or items[0].get("ytm_swap_projected")
                or type(items[0].get("item_id")) is not int or items[0]["item_id"] != hold.item_id
                or items[0].get("canonical_id") != owners[0]
                or items[0].get("catalog_id") != tracks[0].catalog_id
                or items[0].get("library_item_id") != handle
            ):
                return None
            proof.append(items)
    return hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()


def _restored_pair(conn, fresh, hold, likes, previously_liked, window):
    """Only a guarded read of the same pair on two distinct handles may propose release."""
    if not window:
        return None
    name = "playlist:" + hold.playlist_id
    rows = fresh["ytm"][name]
    if len(rows) != 2 or rows[1].library_item_id == hold.handle:
        return None
    restored = replace(hold, restored_handle=rows[1].library_item_id)
    if (
        _pair_receipt(conn, fresh, hold, likes) != hold.contention
        or not _release_evidence(conn, fresh, [hold], likes, previously_liked)
        or not _fresh_swap_rows((rows, likes, fresh["apple"][name]), window, pair=True)
    ):
        return None
    return restored


def _fresh_swap_rows(copies, window, *, pair=False, apple=False):
    start, end = window

    def acquired(stamp):
        return type(stamp) is int and start < stamp <= end

    for rows in copies:
        plain = type(rows) is list
        if plain:
            # Only a nonempty Apple playlist can prove acquisition without
            # a collection stamp outside the existing contested-pair path.
            if not pair and (not apple or not rows or any(t.provider != "apple" for t in rows)):
                return False
        elif not acquired(getattr(rows, "_read_id", None)):
            return False
        # A new collection may still contain rows from an earlier acquisition.
        for track in rows:
            if track.provider == "apple":
                if not acquired(getattr(track, "_apple_row_read_id", None)):
                    return False
                if plain and not hasattr(track, "_peer_read_id"):
                    continue
            stamp = "_ytm_row_read_id" if track.provider == "ytm" else "_peer_read_id"
            if not acquired(getattr(track, stamp, None)):
                return False
    return True


def _can_release_hold(
    conn: sqlite3.Connection,
    fresh: MappingLike,
    holds: list[HeldOccurrence],
    likes: object,
    previously_liked: set[str],
) -> bool:
    """True when this read settled the handle and every linked peer copy.

    A likes-only read has no playlist peers, so it cannot release the row.
    A partial or missing peer list cannot either. A provider that never held
    this occurrence is not required. A stored copy that is missing, ambiguous,
    or for another playlist is not agreement, and an Apple absence stamp is
    itself a link that has to be identified before the hold can end.
    """
    if len(holds) != 1 or any(
        hold.ambiguous or hold.retain_when_missing or hold.item_id is None for hold in holds
    ):
        return False
    return _release_evidence(conn, fresh, holds, likes, previously_liked)


def _release_evidence(conn, fresh, holds, likes, previously_liked):
    if not _likes_resolved(likes, holds, previously_liked):
        return False
    for hold in holds:
        if not _kept_row(conn, hold):
            return False
        item_id = int(hold.item_id) if hold.item_id is not None else 0
        for provider in ("apple", "spotify"):
            status, identity = _peer_claim(conn, provider, hold.playlist_id, item_id)
            if status == "ready":
                if identity is None or not _peer_observed(
                    fresh, provider, hold.playlist_id, identity
                ):
                    return False
                continue
            if status == "unknown" or (
                provider == "apple" and _apple_stamp(conn, hold.playlist_id, item_id)
            ):
                return False
    return True


def _likes_resolved(
    tracks: object, holds: list[HeldOccurrence], previously_liked: set[str]
) -> bool:
    """Require one undisputed physical Like for each video the hold protects."""
    if (
        not isinstance(tracks, list)
        or getattr(tracks, "unidentifiable_count", 0)
        or getattr(tracks, "ytm_header_gap", 0)
    ):
        return False
    kept = {h.kept_catalog for h in holds if h.kept_catalog}
    replacements = {video for h in holds for video in h.replacement_catalogs}
    watched = kept | replacements
    if not kept or not watched.isdisjoint(getattr(tracks, "ytm_rating_targets", ())):
        return False
    # A replacement without an independent Like must still be absent.
    # Check before projection can coalesce duplicates or inject a missing Like.
    expected = kept | (replacements & previously_liked)
    present: set[str] = set()
    for track in tracks:
        catalog = _catalog(getattr(track, "catalog_id", None))
        if catalog not in watched:
            continue
        if (
            catalog in present or _is_projected(track) or track.catalog_id != catalog
            or track.raw_metadata.get("ytm_like_disputed")
        ):
            return False
        present.add(catalog)
    return present == expected


def _catalog(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _handle(value: Any) -> str | None:
    handle = _catalog(value)
    if not handle or handle.startswith("pos:"):
        return None
    return handle


def _liked_catalogs(conn: sqlite3.Connection) -> set[str]:
    for scope in ("live:likes", "likes"):
        row = conn.execute(
            """
            SELECT snapshot_json FROM sync_snapshots
            WHERE provider='ytm' AND scope=? AND latest_read_complete=1
            """,
            (scope,),
        ).fetchone()
        if row is None:
            continue
        try:
            payload = json.loads(row[0])
        except json.JSONDecodeError:
            return set()
        entries = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            return set()
        return {
            catalog
            for entry in entries
            if isinstance(entry, dict) and (catalog := _catalog(entry.get("catalog_id")))
        }
    return set()


def _snapshot_rows(
    conn: sqlite3.Connection, playlist_id: str, provider: str = "ytm"
) -> list[dict[str, Any]] | None:
    for scope in (f"live:playlist:{playlist_id}", f"playlist:{playlist_id}"):
        row = conn.execute(
            """
            SELECT snapshot_json FROM sync_snapshots
            WHERE provider=? AND scope=? AND latest_read_complete=1
            """,
            (provider, scope),
        ).fetchone()
        if row is None:
            continue
        try:
            payload = json.loads(row[0])
        except json.JSONDecodeError:
            return None
        entries = payload.get("items") if isinstance(payload, dict) else payload
        if isinstance(entries, list):
            return [entry for entry in entries if isinstance(entry, dict)]
    return None


def _json_item_id(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _kept_row(conn: sqlite3.Connection, hold: HeldOccurrence) -> bool:
    item_id = int(hold.item_id) if hold.item_id is not None else 0
    row = conn.execute(
        """
        SELECT canonical_id FROM playlist_items
        WHERE id=? AND playlist_id=? AND deleted_at IS NULL
        """,
        (item_id, hold.playlist_id),
    ).fetchone()
    if row is None:
        return False
    return _same_recording(conn, row["canonical_id"], hold.kept_catalog)


def _same_recording(conn: sqlite3.Connection, canonical_id: object, kept_catalog: object) -> bool:
    kept = _catalog(kept_catalog)
    if not isinstance(canonical_id, str) or not canonical_id or not kept:
        return False
    owners = conn.execute(
        """
        SELECT canonical_id FROM track_provider_bindings
        WHERE provider='ytm' AND catalog_id=? AND status='active'
        """,
        (kept,),
    ).fetchall()
    return len(owners) == 1 and owners[0]["canonical_id"] == canonical_id


def _apple_stamp(conn: sqlite3.Connection, playlist_id: str, item_id: int) -> str | None:
    row = conn.execute(
        """
        SELECT json_extract(provider_item_meta_json, '$.apple_absent_from') AS absent
        FROM playlist_items
        WHERE id=? AND playlist_id=? AND deleted_at IS NULL
        """,
        (item_id, playlist_id),
    ).fetchone()
    if row is None or not isinstance(row["absent"], str):
        return None
    stamp = row["absent"].strip()
    return stamp or None


def _playlist_remote(conn: sqlite3.Connection, playlist_id: str, provider: str) -> str:
    rows = conn.execute(
        """
        SELECT provider_playlist_id FROM playlist_provider_map
        WHERE playlist_id=? AND provider=?
        """,
        (playlist_id, provider),
    ).fetchall()
    remotes = {
        row["provider_playlist_id"].strip()
        for row in rows
        if isinstance(row["provider_playlist_id"], str) and row["provider_playlist_id"].strip()
    }
    if len(remotes) != 1:
        return ""
    return next(iter(remotes))


def _peer_claim(
    conn: sqlite3.Connection, provider: str, playlist_id: str, item_id: int
) -> tuple[str, tuple[str, str] | None]:
    """``ready`` with one identity, ``unknown`` when a link is not provable, or ``absent``."""
    snapshot = _snapshot_rows(conn, playlist_id, provider)
    if snapshot is not None:
        matches = [
            (
                _catalog(entry.get("catalog_id")),
                _handle(entry.get("library_item_id")) or "",
            )
            for entry in snapshot
            if _json_item_id(entry.get("item_id")) == item_id
        ]
        if matches:
            identity = _usable_identity(provider, matches)
            if identity is None:
                return "unknown", None
            return "ready", identity
    maps = conn.execute(
        """
        SELECT m.provider_item_id, t.catalog_id, pm.provider_playlist_id AS remote_id
        FROM playlist_item_provider_map AS m
        JOIN playlist_items AS i ON i.id = m.playlist_item_id
        LEFT JOIN playlist_provider_map AS pm
          ON pm.playlist_id = i.playlist_id AND pm.provider = m.provider
        LEFT JOIN track_provider_map AS t
          ON t.canonical_id = i.canonical_id AND t.provider = m.provider AND t.status = 'active'
        WHERE m.playlist_item_id=? AND m.provider=?
        """,
        (item_id, provider),
    ).fetchall()
    if not maps:
        return "absent", None
    if len(maps) != 1:
        return "unknown", None
    identity = _identity_from_binding(provider, maps[0])
    if identity is None:
        return "unknown", None
    return "ready", identity


def _usable_identity(provider: str, matches: list[tuple[str, str]]) -> tuple[str, str] | None:
    unique = set(matches)
    if len(unique) != 1:
        return None
    catalog, handle = unique.pop()
    if provider == "apple":
        # A blank catalog cannot prove which recording returned on this handle.
        if not handle or not catalog:
            return None
        return catalog, handle
    if not catalog:
        return None
    return catalog, handle


def _identity_from_binding(provider: str, row: sqlite3.Row) -> tuple[str, str] | None:
    remote = row["remote_id"] if isinstance(row["remote_id"], str) else ""
    raw = row["provider_item_id"] if isinstance(row["provider_item_id"], str) else ""
    embedded, handle = _split_binding(raw, remote)
    catalog = _catalog(row["catalog_id"])
    if embedded and catalog and embedded != catalog:
        return None
    if provider == "apple":
        if not handle:
            return None
        resolved = catalog or embedded
        if not resolved:
            return None
        return resolved, handle
    resolved = embedded or catalog
    if not resolved:
        return None
    return resolved, handle


def _split_binding(provider_item_id: str, remote_id: str) -> tuple[str, str]:
    """Catalog embedded in a positional id, and a stable library handle."""
    prefix = f"{remote_id}:" if remote_id else ""
    if not prefix or not provider_item_id.startswith(prefix):
        return "", ""
    body = provider_item_id[len(prefix) :].split("#", 1)[0]
    position, separator, rest = body.partition(":")
    if separator and position.isdecimal():
        return rest.split("#", 1)[0].strip(), ""
    if body and not body.startswith("pos:"):
        return "", body
    return "", ""


def _peer_observed(
    fresh: MappingLike, provider: str, playlist_id: str, identity: tuple[str, str]
) -> bool:
    catalog, handle = identity
    if provider == "apple" and (not handle or not catalog):
        return False
    if not catalog and not handle:
        return False
    scopes = _scope_map(fresh.get(provider) if isinstance(fresh, dict) else None)
    tracks = scopes.get(f"playlist:{playlist_id}")
    if not _complete_tracks(tracks):
        return False
    found = 0
    for track in tracks:
        if _is_projected(track):
            continue
        seen_catalog = _catalog(getattr(track, "catalog_id", None))
        seen_handle = _handle(getattr(track, "library_item_id", None)) or ""
        if provider == "apple":
            if seen_handle != handle or not seen_catalog or seen_catalog != catalog:
                continue
        elif catalog:
            if seen_catalog != catalog:
                continue
            if handle and seen_handle and seen_handle != handle:
                continue
        elif seen_handle != handle:
            continue
        found += 1
    return found == 1


def _aligned_holds(
    held: dict[str, list[HeldOccurrence]], previous: list[dict[str, Any]],
) -> set[str]:
    """Only a unique, physical checkpoint row can corroborate a saved locator."""
    if not held:
        return set()
    handles = Counter(_handle(row.get("library_item_id")) for row in previous)
    items = Counter(_json_item_id(row.get("item_id")) for row in previous)
    aligned = set()
    for row in previous:
        handle = _handle(row.get("library_item_id"))
        if not handle or handle not in held or len(held[handle]) != 1:
            continue
        hold = held[handle][0]
        if (
            handles[handle] == items[hold.item_id] == 1
            and type(row.get("item_id")) is int and row["item_id"] == hold.item_id
            and row.get("catalog_id") == hold.kept_catalog
            and not row.get("ytm_swap_projected")
        ):
            aligned.add(handle)
    return aligned


def _previous_groups(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    protected: set[str] = set()
    for entry in rows:
        catalog = _catalog(entry.get("catalog_id"))
        handle = _handle(entry.get("library_item_id"))
        if catalog:
            protected.add(catalog)
        if not handle or not catalog:
            continue
        item_id = entry.get("item_id")
        grouped[handle].append(
            {
                "catalog": catalog,
                "item_id": item_id if type(item_id) is int and item_id > 0 else None,
            }
        )
    return grouped, protected


def _current_groups(tracks: list[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for track in tracks:
        handle = _handle(getattr(track, "library_item_id", None))
        if handle and _catalog(getattr(track, "catalog_id", None)):
            grouped[handle].append(track)
    return grouped


def _contested_groups(groups) -> bool:
    return any(
        len(group) > 1 and len(set(_observed_catalogs(group))) > 1
        for group in groups.values()
    )


def _load_stored(conn: sqlite3.Connection) -> list[HeldOccurrence]:
    rows = conn.execute(
        """
        SELECT id, playlist_id,
               json_extract(provider_item_meta_json, '$.ytm_video_swap') AS swap_json
        FROM playlist_items
        WHERE deleted_at IS NULL
          AND provider_item_meta_json IS NOT NULL
          AND json_valid(provider_item_meta_json)
          AND json_type(provider_item_meta_json, '$.ytm_video_swap') = 'object'
        """
    ).fetchall()
    holds: list[HeldOccurrence] = []
    for row in rows:
        raw = row["swap_json"]
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        handle = _handle(payload.get("handle"))
        kept = _catalog(payload.get("kept_catalog"))
        if not handle or not kept:
            continue
        raw_replacements = payload.get("replacements")
        replacements = (
            raw_replacements if isinstance(raw_replacements, list) else [raw_replacements]
        )
        catalogs = tuple(catalog for item in replacements if (catalog := _catalog(item)))
        valid = (
            bool(catalogs) and list(catalogs) == raw_replacements and kept not in catalogs
            and len(set(catalogs)) == len(catalogs)
        )
        contention = None
        if "contention" in payload:
            if (
                valid and len(catalogs) == 1 and type(payload.get("ambiguous")) is int
                and payload["ambiguous"] == 1 and handle == payload["handle"]
                and kept == payload["kept_catalog"] and isinstance(payload["contention"], str)
                and len(payload["contention"]) == 64
                and payload.keys() == {
                    "handle", "kept_catalog", "replacements", "ambiguous", "contention",
                }
            ):
                contention = payload["contention"]
            valid = False
        elif len(catalogs) > 1:
            valid = valid and payload.get("ambiguous") == 1 and payload.get("sequential") == 1
        else:
            valid = valid and payload.get("ambiguous") == 0
        holds.append(
            HeldOccurrence(
                row["playlist_id"],
                handle,
                int(row["id"]),
                kept,
                catalogs,
                not valid,
                contention=contention,
            )
        )
    return holds
