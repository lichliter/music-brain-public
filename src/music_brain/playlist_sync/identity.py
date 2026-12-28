"""Recording identity and add targets from stored bindings. Read-only."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Sequence

from music_brain.ingest.models import RemoteTrack
from music_brain.matching.matcher import title_features
from music_brain.matching.normalize import normalize_text
from music_brain.playlist_sync.reads import RawEntry
from music_brain.sync.known_ids import _catalog_holds
from music_brain.sync.snapshots import pending_review_blocks

HINT_DURATION_MS = 3000


class Identity:
    """Snapshot of bindings, recording groups and fill-in pointers for one run.

    A song is keyed by its recording group, or by its own canonical id when it
    has no group. An add uses the song's own exact release on the provider
    first (Bind), then an explicit fill-in pointer, then another release in the
    same recording group (Link). Only ``alike`` and ``hint`` read metadata, and
    they can only hold back an add.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        owners: dict[tuple[str, str], set[str]] = defaultdict(set)
        # Settled bindings only. A provisional review candidate is no identity.
        for provider, catalog, cid in conn.execute(
            "SELECT provider, catalog_id, canonical_id FROM track_provider_bindings "
            "WHERE catalog_id IS NOT NULL AND trim(catalog_id) != '' "
            "AND status IN ('active', 'unavailable')"
        ):
            owners[(provider, catalog)].add(cid)
        self.owners = {k: next(iter(v)) for k, v in owners.items() if len(v) == 1}
        self._placed = set().union(*owners.values())
        library: dict[str, set[str]] = defaultdict(set)
        for lib, cid in conn.execute(
            "SELECT library_item_id, canonical_id FROM track_provider_bindings "
            "WHERE provider='apple' AND status='active' AND library_item_id IS NOT NULL"
        ):
            library[lib].add(cid)
        self.apple_library = {k: next(iter(v)) for k, v in library.items() if len(v) == 1}
        self._labels = {}
        self._by_name: dict[tuple[str, str], list[tuple]] = defaultdict(list)
        for cid, artist, title, album, duration, norm_artist, norm_title in conn.execute(
            "SELECT canonical_id, display_artist, display_title, display_album, duration_ms, "
            "norm_artist, norm_title FROM tracks"
        ):
            self._labels[cid] = f"{artist} — {title}"
            if norm_artist and norm_title:
                self._by_name[norm_artist, norm_title].append(
                    (cid, artist or "", title or "", album or "", duration)
                )
        self.exists = set(self._labels)
        self.group: dict[str, str] = {}
        self.members: dict[str, list[str]] = defaultdict(list)
        for cid, group in conn.execute(
            "SELECT canonical_id, group_id FROM recording_group_members "
            "ORDER BY group_id, fallback_rank, canonical_id"
        ):
            self.group[cid] = group
            self.members[group].append(cid)
        self.bound: dict[tuple[str, str], str] = {}
        # A release last seen gone or unplayable is still that song where it is
        # already in a playlist, but it is never added. A linked one can fill in.
        gone = _catalog_holds(conn)
        # A song with an open question in Review is not added until it is answered.
        self.questioned = pending_review_blocks(conn)
        for cid, provider, catalog, playable, file in conn.execute(
            "SELECT canonical_id, provider, catalog_id, CASE WHEN json_valid(raw_json) "
            "THEN json_extract(raw_json, '$.is_playable') END, CASE WHEN json_valid(raw_json) "
            "AND provider='apple' AND json_extract(raw_json, '$.apple_cloud_status')='Purchased' "
            "THEN library_item_id END FROM track_provider_map "
            "WHERE status='active' AND catalog_id IS NOT NULL AND trim(catalog_id) != '' "
            "ORDER BY id"
        ):
            if file and self.apple_library.get(file) == cid:
                # Apple drops the store numbers of old purchases. The file itself stays.
                self.bound.setdefault((cid, provider), file)
                continue
            if playable == 0 or (provider, catalog) in gone:
                continue
            if self.owners.get((provider, catalog)) == cid:
                self.bound.setdefault((cid, provider), catalog)
        self.fallback = {
            (cid, provider): via
            for cid, provider, via in conn.execute(
                "SELECT canonical_id, provider, via_canonical_id FROM track_provider_fallbacks"
            )
        }

    def key(self, cid: str) -> str:
        group = self.group.get(cid)
        return f"g:{group}" if group else f"t:{cid}"

    def resolve(self, cid: str | None, provider: str, catalog: str | None) -> str | None:
        """The saved song, or the one that took over its ids after a Bind in Review.

        Review can leave the old song's record behind without any id of its own.
        """
        owner = self.owners.get((provider, catalog)) if catalog else None
        if cid in self.exists and (owner is None or cid in self._placed):
            return cid
        return owner

    def identify(self, provider: str, raw: RawEntry) -> str | None:
        if raw.catalog and (cid := self.owners.get((provider, raw.catalog))):
            return cid
        if provider == "apple":
            # A purchase whose catalog edition could not be resolved this run,
            # or a relinked catalog id, is still the library song bound before.
            return self.apple_library.get(raw.handle)
        return None

    def alike(self, track: RemoteTrack | None) -> frozenset[str]:
        """Every recording a row's tags fit.

        Same artist and title, the same version tags, and a duration within
        three seconds. Used only to avoid adding a song the copy already has
        under an id we cannot place, such as a personal upload.
        """
        if track is None or not track.title:
            return frozenset()
        features = title_features(track.artist or "", track.title, track.album or "")
        found = set()
        for cid, artist, title, album, duration in self._by_name.get(
            (normalize_text(features.artist), features.norm_title), ()
        ):
            if (
                not track.duration_ms or not duration
                or abs(track.duration_ms - duration) > HINT_DURATION_MS
            ):
                continue
            if title_features(artist, title, album).tags != features.tags:
                continue
            found.add(self.key(cid))
        return frozenset(found)

    def hint(self, track: RemoteTrack | None) -> str | None:
        """The one recording an unidentified row's tags name, or None."""
        found = self.alike(track)
        return next(iter(found)) if len(found) == 1 else None

    def target(self, provider: str, cids: Sequence[str]) -> tuple[str, str] | None:
        if not cids or cids[0] in self.questioned[provider]:
            return None
        cids = [cid for cid in cids if cid not in self.questioned[provider]]
        want = self.key(cids[0])
        for cid in cids:
            if catalog := self.bound.get((cid, provider)):
                return catalog, cid
        for cid in cids:
            via = self.fallback.get((cid, provider))
            if not via or self.key(via) != want or via in self.questioned[provider]:
                continue
            if catalog := self.bound.get((via, provider)):
                return catalog, via
        for cid in cids:
            group = self.group.get(cid)
            for member in self.members.get(group, ()) if group else ():
                catalog = self.bound.get((member, provider))
                if catalog and member not in self.questioned[provider]:
                    return catalog, member
        return None

    def label(self, cid: str | None) -> str:
        if not cid:
            return "(unidentified)"
        return self._labels.get(cid, cid)
