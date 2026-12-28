"""Build canonical tracks, playlists, likes, and the review queue from dumps.

Re-running an audit with the same remote data refreshes rows in place. Resolved
review items and manually bound provider maps are left in place.
"""

import hashlib
import json
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import batched, chain, combinations
from typing import Any

from music_brain.constants import AUDIT_REASONS, PROVIDERS
from music_brain.db import Database, mark_snapshot_incomplete, utcnow
from music_brain.ingest.album_context import album_fields, positive
from music_brain.ingest.artwork import sanitize_artwork_url
from music_brain.ingest.models import (
    ProviderDump,
    RemotePlaylist,
    RemoteTrack,
    valid_library_song_id,
)
from music_brain.ingest.playback import complete_audio_observation, merge_playback, playback_fields
from music_brain.ingest.sanitize import scrub
from music_brain.ingest.snapshots import (
    _write_snapshot,
    apple_track_evidence,
    audited_like_owners,
    held_ytm_like_owners,
    held_ytm_like_videos,
    record_apple_append_evidence,
    retained_apple_library_rows,
    revoke_audited_likes,
    revoke_audited_mirrors,
    spotify_like_evidence,
    spotify_playlist_evidence,
)
from music_brain.ingest.snapshots import apple_playlist_handle as apple_playlist_handle
from music_brain.like_claims import project_likes
from music_brain.matching.artwork_similarity import (
    COVER_RANK,
    Verdict,
    compare_artwork_urls,
    load_cached_fingerprints,
    unique_cover_match,
)
from music_brain.matching.exclusions import Pair, linked_identities, load_exclusions, pair_excluded
from music_brain.matching.normalize import (
    Credits,
    album_guests,
    album_variant_compatible,
    album_versions_compatible,
    alternate_lead_spelling,
    artist_relation,
    artist_title,
    bilingual_names,
    credited_album_key,
    distinct_albums,
    extract_version_tags,
    hangul_romanizations,
    has_audio_suffix,
    library_title_key,
    localized_artist_pair,
    missing_artist,
    normalize_album,
    normalize_isrc,
    normalize_text,
    recording_edition,
    repeated_credit_title,
    session_metadata,
    short_release,
    split_credits,
    standard_repertoire,
    strip_classical_movement_numeral,
    title_aliases,
    versions_compatible,
)
from music_brain.matching.recording import recording_conflict, stored_recording
from music_brain.matching.recording_groups import (
    group_exclusions,
    group_track_ids,
    reconcile_bulk_fallbacks,
)
from music_brain.matching.tracklist_similarity import (
    TracklistContext,
    blocked_tracklist_tie,
    compare_binding_tracklists,
    compatible_tracks,
    load_cached_tracklist_context,
)
from music_brain.matching.uploads import (
    _APPLE_FILE_SLOT,
    APPLE_CLOUD_UPLOAD_OWNER,
    APPLE_UPLOAD_STATUSES,
    STANDALONE_YTM_INVENTORY,
    catalog_identity_owners,
    private_video_owners,
    remember_private_videos,
    strict_upload_pairs,
)
from music_brain.playlist_ownership import established_owner

type ProviderSlots = dict[str, dict[str, str | None]]

_RANK = {"spotify": 0, "apple": 1, "ytm": 2}
_CONFIDENCE = {"isrc": 1.0, "strict_meta": 0.9, "manual": 1.0, "unmatched": None}
_IN_CHUNK = 300
_APPLE_ORIGIN_SPLIT_VETO = "apple_origin_split_veto"
_REVIEW_REASONS = {
    "explicitness": "explicitness",
    "version": "version_mismatch",
    "artist": "artist_mismatch",
    "recording": "recording_mismatch",
    "album": "album_mismatch",
    "missing": "missing_metadata",
    "duration": "duration_mismatch",
}


@dataclass(frozen=True, slots=True)
class TitleFeatures:
    artist: str
    credits: Credits
    aliases: frozenset[str]
    roman: frozenset[str]
    movement_base: str | None
    norm_title: str
    standard_repertoire: bool
    tags: frozenset[str]

    @property
    def lookup_keys(self) -> frozenset[str]:
        return _lookup_keys(self.aliases, self.roman, self.movement_base)


def _lookup_keys(
    aliases: frozenset[str], roman: frozenset[str], movement_base: str | None
) -> frozenset[str]:
    if movement_base:
        return aliases | roman | {movement_base}
    return aliases | roman


@lru_cache(maxsize=32768)
def title_features(artist: str, title: str, album: str) -> TitleFeatures:
    """Immutable lookup keys shared by full audits and incremental catalog reads."""
    credit, title_core = artist_title(artist, title)
    core, credits = split_credits(credit, title_core)
    base, tags = extract_version_tags(core, album)
    aliases = title_aliases(base)
    if repeated_credit_title(title_core):
        # Keep the export as the primary key so the recovered title still
        # requires a unique variant match with compatible release evidence.
        base = title_core
        aliases = title_aliases(base) | (aliases if not tags else frozenset())
    return TitleFeatures(
        artist=credit,
        credits=credits,
        aliases=aliases,
        roman=hangul_romanizations(base),
        movement_base=strip_classical_movement_numeral(base),
        norm_title=normalize_text(base),
        standard_repertoire=standard_repertoire(artist, album, title),
        tags=tags,
    )


@dataclass
class Obs:
    provider: str
    catalog_id: str
    library_item_id: str | None
    isrc: str | None
    artist: str
    title: str
    album: str
    duration_ms: int | None
    added_at: str | None
    norm_artist: str
    norm_title: str
    aliases: frozenset[str]
    roman: frozenset[str]
    inferred_artist: bool
    standard_repertoire: bool
    credits: Credits
    norm_album: str
    credited_album: str
    album_guests: frozenset[frozenset[str]]
    tags: frozenset[str]
    artwork_url: str | None
    raw: dict[str, Any]
    explicit: bool | None = None
    content_rating: str | None = None
    audio_traits: tuple[str, ...] = ()
    liked: bool = False
    in_library: bool = False
    movement_base: str | None = None
    inherited_isrc: bool = False
    split_veto_owner: str | None = None

    @property
    def lookup_keys(self) -> frozenset[str]:
        return _lookup_keys(self.aliases, self.roman, self.movement_base)

    @property
    def title_single(self) -> bool:
        return self.norm_title == self.norm_album == self.credited_album

    @property
    def session_risk(self) -> bool:
        return self.standard_repertoire or session_metadata(self.title, self.album, self.artist)

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider, self.catalog_id)

    def recording(self) -> RemoteTrack:
        return RemoteTrack(
            provider=self.provider,
            catalog_id=self.catalog_id,
            isrc=self.isrc,
            artist=self.artist,
            title=self.title,
            album=self.album,
            duration_ms=self.duration_ms,
            explicit=self.explicit,
            content_rating=self.content_rating,
        )


@dataclass
class Group:
    canonical_id: str
    members: dict[str, Obs] = field(default_factory=dict)
    tiers: dict[str, str] = field(default_factory=dict)

    # Anchored members may be absent from a partial audit.
    persisted_keys: set[tuple[str, str]] = field(default_factory=set)
    preserved_evidence: tuple[RemoteTrack, ...] = ()
    alias_evidence: tuple[RemoteTrack, ...] = ()
    canonical_isrc: str | None = None
    # Only for exclusions. Sibling recordings never provide matching evidence.
    linked_keys: set[tuple[str, str]] | None = None

    def rep(self) -> Obs:
        return min(
            self.members.values(),
            key=lambda obs: (_RANK.get(obs.provider, 9), obs.catalog_id),
        )


@dataclass
class ApplyResult:
    likes: dict[str, set[str]]
    apple_library: set[str]


def apple_upload_conflicts(
    conn: sqlite3.Connection, tracks: Iterable[RemoteTrack], *,
    identities: Iterable[tuple[str, str]] = (),
) -> set[str]:
    """A verified library song vetoes a different catalog ID, never proves its presence."""
    claims = defaultdict(set)
    # The reader can retain a handle claim omitted from the deduplicated rows.
    for catalog, handle in identities:
        if valid_library_song_id(handle):
            claims[handle].add(catalog)
    for track in tracks:
        if not isinstance(track, RemoteTrack) or track.provider != "apple":
            continue
        # An untyped playlist expansion keeps the handle only in metadata.
        raw = track.raw_metadata
        for handle in (
            track.library_item_id, raw.get("library_id"), raw.get("library_item_id"),
            track.catalog_id,
        ):
            if valid_library_song_id(handle):
                claims[handle].add(track.catalog_id)
    if not claims:
        return set()
    conflicts = set()
    # Even a retired copy with no catalog number reserves its verified handle.
    for handle, catalog in conn.execute(
        f"""SELECT library_item_id, catalog_id FROM track_provider_bindings m
            WHERE {_APPLE_FILE_SLOT}
              AND library_item_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(claims)),),
    ):
        if claims[handle] != {catalog}:
            # A sparse repeat in another scope cannot clear the conflict.
            if catalog:
                conflicts.add(catalog)
            conflicts.update(claims[handle])
    return conflicts


def _hold_apple_conflicts(dump: ProviderDump, conflicts: set[str]) -> ProviderDump:
    """Keep last-good membership for affected scopes, including playlist occurrences."""
    updates = {}
    for field_name, complete in (
        ("liked_tracks", "favorites_complete"),
        ("extra_library_tracks", "library_complete"),
    ):
        rows = getattr(dump, field_name)
        kept = [t for t in rows if t.catalog_id not in conflicts]
        if len(kept) != len(rows):
            updates[field_name] = kept
            updates[complete] = False
    updates["playlists"] = [
        playlist.model_copy(update={"tracks": [], "tracks_complete": False, "apple_evidence": None})
        if any(t.catalog_id in conflicts for t in playlist.tracks) else playlist
        for playlist in dump.playlists
    ]
    return dump.model_copy(update=updates)


def guard_apple_playlist_handles(conn: sqlite3.Connection, tracks: Iterable[RemoteTrack]) -> None:
    """New playlist adoption must hold the whole group on a private handle conflict."""
    if apple_upload_conflicts(conn, tracks):
        from music_brain.routine.adoption import CatalogConflict

        raise CatalogConflict("apple")


def apply_dumps(
    db: Database,
    dumps: dict[str, ProviderDump],
    *,
    before_commit: Callable[[sqlite3.Connection, ApplyResult], None] | None = None,
    apple_pairings: dict[str, str] | None = None,
) -> ApplyResult:
    with db.transaction() as conn:
        apple_receipts = {}
        frozen_apple = {}
        purchases = {}
        conflicts = set()
        if "apple" in dumps:
            from music_brain.sync.apple_uploads import guard_apple_import

            apple = dumps["apple"]
            conflicts = apple_upload_conflicts(
                conn,
                chain(
                    apple.liked_tracks, apple.extra_library_tracks,
                    *(playlist.tracks for playlist in apple.playlists),
                ),
                identities=apple.like_identities,
            )
            if conflicts:
                apple = _hold_apple_conflicts(apple, conflicts)
            apple = guard_apple_import(
                conn, apple, receipts=apple_receipts, purchases=purchases, frozen=frozen_apple,
            )
            dumps = {**dumps, "apple": apple}
        frozen_ytm = {}
        ytm_receipts = {}
        ytm_veto_owners = set()
        # A held Like can still disprove an interrupted request's identity.
        identity_dumps = dumps
        raw_ytm = dumps.get("ytm")
        if raw_ytm is not None:
            from music_brain.ingest.ytm_receipts import (
                guard_ytm_import,
                remember_held_video_negatives,
            )

            ytm, returning = _check_ytm_destinations(conn, dumps)
            ytm, frozen_ytm, ytm_receipts, ytm_veto_owners = guard_ytm_import(
                conn, ytm, returning=returning,
            )
            dumps = {**dumps, "ytm": ytm}
        copies = CopyObservations()
        observations = _collect(dumps, copies=copies)
        remember_private_videos(conn, {
            obs.catalog_id for obs in observations
            if obs.provider == "ytm" and obs.key not in frozen_ytm and _personal_upload(obs)
        })
        held_likes = audited_like_owners(conn, identity_dumps)
        reserved, absent, veto_owners = _audit_recordings(conn, observations, copies)
        # A saved YTM occurrence can reserve a video without proving a binding.
        reserved.update(key for key, owner in frozen_ytm.items() if owner is None)
        # Frozen observations bypass _audit_ownership's private scan. Keep
        # their other provider slots even before the first live checkpoint.
        veto_owners.update(owner for owner in frozen_ytm.values() if owner is not None)
        veto_owners.update(frozen_apple.values())
        veto_owners.update(ytm_veto_owners)
        observations = [obs for obs in observations if obs.key not in reserved]
        # A Group has one writable slot per provider. Fold known aliases into
        # membership only after replacing those slots, even for private uploads.
        aliases = {
            (provider, catalog): cid
            for provider, catalog, cid in conn.execute(
                "SELECT provider, catalog_id, canonical_id FROM track_provider_aliases"
            )
        }
        # Legacy local bindings and verified Apple uploads still identify
        # occurrences. Keep every existing slot on these owners, even on a
        # partial read. Rebuilding a numeric Apple copy as a catalog primary
        # would discard its cloud classification and verified library handle.
        membership_keys = {
            (provider, catalog): cid
            for provider, catalog, cid in conn.execute(f"""
                SELECT provider, catalog_id, canonical_id
                FROM track_provider_map JOIN tracks t USING(canonical_id)
                WHERE status='active' AND catalog_id IS NOT NULL
                  AND (t.source_type='local' OR {APPLE_CLOUD_UPLOAD_OWNER})
            """)
        }
        membership_keys.update(
            (key, owner) for key, owner in frozen_ytm.items() if owner is not None
        )
        membership_keys.update(frozen_apple)
        aliases.update(membership_keys)
        alias_groups = [
            Group(aliases[obs.key], {obs.provider: obs})
            for obs in observations if obs.key in aliases
        ]
        evidence = _alias_evidence(conn, {
            obs.key: copies.binding_evidence(obs.recording().model_copy(update={
                "library_item_id": obs.library_item_id, "raw_metadata": obs.raw,
                "audio_traits": list(obs.audio_traits),
            }))
            for obs in observations if obs.key in aliases and obs.key not in frozen_ytm
        })
        observations = [obs for obs in observations if obs.key not in aliases]
        # An abbreviated observation can omit the private marker. A known
        # upload identity must never enter the catalog matching index.
        # Standalone shelf observations use the membership-only path below.
        # Regenerating their manual binding would erase its inventory origin
        # and let the next audit or fresh read pair it by metadata.
        upload_keys = set(map(tuple, conn.execute(f"""
            SELECT provider,catalog_id FROM track_provider_map JOIN tracks t USING(canonical_id)
            WHERE t.source_type='upload' AND status='active' AND provider IN ('apple','ytm')
              AND NOT {STANDALONE_YTM_INVENTORY}
        """)))
        private_videos = private_video_owners(conn)
        for obs in observations:
            if obs.key in upload_keys or (
                obs.provider == "ytm" and obs.catalog_id in private_videos
            ):
                obs.raw = dict(obs.raw, source_type="upload")
        personal = [obs for obs in observations if _personal_upload(obs)]
        catalog_observations = [obs for obs in observations if not _personal_upload(obs)]
        exclusions = load_exclusions(conn)
        slots, anchors = _audit_ownership(conn, observations, exclusions, held_likes | veto_owners)
        for obs in personal:
            if obs.key in anchors and obs.key not in absent:
                absent[obs.key] = obs.recording().model_copy(
                    update={"raw_metadata": {**obs.raw, "source_type": "upload"}}
                )
        groups, reviews = _match(
            catalog_observations,
            {key: cid for key, (cid, _) in anchors.items()},
            exclusions,
            slots,
            conn=conn,
            linked_keys=linked_identities(conn) if exclusions else None,
            recording_groups=dict(conn.execute(
                "SELECT canonical_id,group_id FROM recording_group_members"
            )),
            absent=absent,
            alias_evidence=evidence,
            review_pinned_titles={
                key for key, (_, tier) in anchors.items() if key[0] == "ytm" and tier != "manual"
            },
        )
        for group in groups:
            for provider, obs in group.members.items():
                if obs.key in anchors:
                    group.tiers[provider] = anchors[obs.key][1]
        # A private upload can already belong to a catalog recording whose
        # other services were read in this audit. Do not allocate a salted id.
        alias_owners = set(aliases.values())
        upload_matches = []
        for obs in personal:
            owner = anchors.get(obs.key)
            if owner and (owner[0] in alias_owners or obs.key not in upload_keys):
                alias_groups.append(Group(owner[0], {obs.provider: obs}))
            else:
                upload_matches.append(obs)
        uploads = _upload_groups(
            upload_matches, anchors, slots, {group.canonical_id for group in groups}, exclusions
        )
        groups.extend(uploads)
        incomplete = _incomplete_scope_catalogs(conn, dumps)
        incomplete.update(("apple", catalog) for catalog in conflicts)
        preserved_catalogs = incomplete | anchors.keys() | reserved | membership_keys.keys()
        # Ordinary audits omit the upload shelf. A video absent from Likes
        # and playlists can still be private. Keep only its existing binding,
        # without inferring membership or restoring a superseded physical ID.
        preserved_catalogs.update(
            ("ytm", video) for video in private_videos if isinstance(video, str) and video.strip()
        )
        _replace_tracks(conn, groups, set(dumps), preserved_catalogs)
        if raw_ytm is not None:
            remember_held_video_negatives(conn, raw_ytm.liked_tracks)
        reconcile_bulk_fallbacks(conn, utcnow())
        if uploads:
            reviews.extend(_upload_alias_reviews(conn, uploads, groups, exclusions))
        groups.extend(alias_groups)
        likes, apple_library = _like_sets(groups, conn)
        apple = dumps.get("apple")
        if apple is not None and not apple.favorites_complete:
            likes["apple"] = _snapshot_canonical_ids(conn, "apple", "likes")
        if apple is not None and not apple.library_complete:
            apple_library = _snapshot_canonical_ids(conn, "apple", "apple_library")
        # Once live reconciliation owns likes, an audit only records observations.
        # A stale copy on another provider must not clear a pending tombstone.
        if not conn.execute(
            "SELECT 1 FROM sync_snapshots WHERE scope IN ('live:likes','live:apple_library') "
            "UNION ALL SELECT 1 FROM like_fallback_claims LIMIT 1"
        ).fetchone():
            _replace_likes(conn, groups, likes)
        index = _index(groups)
        held = _replace_playlists(conn, dumps, index, apple_pairings, ytm_receipts)
        # Alias identities are review anchors, never writable matcher slots.
        review_anchors = anchors | {key: (cid, "manual") for key, cid in aliases.items()}
        _replace_reviews(
            conn, reviews, review_anchors, exclusions, catalog_observations, absent, incomplete
        )
        _replace_snapshots(
            conn, dumps, index, held, apple_receipts=apple_receipts, purchases=purchases,
            ytm_receipts=ytm_receipts,
        )
        _delete_orphan_tracks(conn, held, held_likes | ytm_veto_owners)
        result = ApplyResult(likes=likes, apple_library=apple_library)
        if before_commit is not None:
            before_commit(conn, result)
    return result


def _copy_clocks(row, raw):
    """Keep both ends of a duration range through same-ID deduplication."""
    if clock := positive(row.duration_ms):
        yield clock
    bounds = raw.get("_copy_duration_bounds")
    if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
        yield from (value for value in bounds if positive(value))


def _clock_conflict(track, *anchors):
    return any(
        abs(clock - anchor) > 3000
        for clock in _copy_clocks(track, track.raw_metadata)
        for anchor in anchors if positive(anchor)
    )


class CopyObservations:
    """Compare repeated observations before reducing them to one row per catalog ID."""

    def __init__(self):
        self._claims = {}

    @staticmethod
    def can_check_release(provider: str, catalog: str, raw: dict) -> bool:
        """Only real catalog observations can challenge an existing binding."""
        return bool(
            raw and not _private_source(raw)
            and not raw.get("retained_coverage") and not raw.get("rating_only")
            and not raw.get("ytm_swap_projected")
            and (
                playback_fields(raw) or raw.get("catalog_id") == catalog
                or (provider == "ytm" and raw.get("videoId") == catalog)
            )
        )

    def merge(self, first, raw: dict, track) -> dict:
        fresh = track.raw_metadata
        facts = merge_playback(raw, fresh)
        key = (track.provider, track.catalog_id)
        if key not in self._claims:
            self._claims[key] = {}
            self._record(key, first, raw)
        if not self._record(key, track, fresh):
            facts["copy_conflict"] = True
        # This is local provenance only. playback_fields excludes it from
        # public metadata and a later, genuinely complete read can heal.
        claims = self._claims[key]
        facts["_partial_copy"] = not claims.get("complete", False)
        if claims.get("min") != claims.get("max"):
            # Use a JSON array so an audit can sanitize a pre-merged
            # Favorite without converting the observed clocks to text.
            facts["_copy_duration_bounds"] = [claims["min"], claims["max"]]
        return facts

    def _record(self, key, row, raw):
        claims = self._claims[key]
        fields = album_fields(raw)
        # Retain the release labels separately from the normalized conflict
        # checks. A sparse library row can follow a detailed Favorite, or vice
        # versa. These fields never supply a candidate for automatic matching.
        if not (
            raw.get("retained_coverage") or raw.get("rating_only")
            or raw.get("ytm_swap_projected") or _private_source(raw)
        ):
            if complete_audio_observation(row, raw):
                claims["complete"] = True
            release = claims.setdefault("release", {})
            release.update(fields)
            for name in ("title", "artist", "album"):
                if (value := getattr(row, name)).strip():
                    release[name] = value
            if row.duration_ms and row.duration_ms > 0:
                release["duration_ms"] = row.duration_ms
        for name in ("title", "artist", "album"):
            fields[name] = normalize_text(getattr(row, name))
        fields["isrc"] = normalize_isrc(row.isrc)
        fields["explicit"] = row.explicit
        if row.audio_traits:
            fields["audio_traits"] = frozenset(row.audio_traits)
        for name, value in fields.items():
            if value not in (None, "") and claims.setdefault(name, value) != value:
                return False
        for clock in _copy_clocks(row, raw):
            claims["min"] = min(claims.get("min", clock), clock)
            claims["max"] = max(claims.get("max", clock), clock)
            if claims["max"] - claims["min"] > 3000:
                return False
        return True

    def binding_evidence(self, track: RemoteTrack) -> RemoteTrack:
        """Compare an established binding only, keeping this scope's own handle."""
        claims = self._claims.get((track.provider, track.catalog_id))
        if not claims or not (release := claims.get("release")):
            return track
        fields = {
            k: release[k] for k in ("artist", "title", "album", "duration_ms") if k in release
        }
        fields["raw_metadata"] = {**track.raw_metadata, **album_fields(release)}
        return track.model_copy(update=fields)

    def check_primary(
        self, track: RemoteTrack, saved: dict, *, anchor: dict, compare_copies: bool
    ) -> tuple[RemoteTrack, dict]:
        """A changed release on the same ID vetoes fills, without rewriting the anchor."""
        if not isinstance(saved, dict) or _private_source(saved):
            return track, {}
        current = self.binding_evidence(track)
        # Use the library identity to detect contrary new facts when this
        # primary never supplied the label, even if it is the only copy.
        prior = {**saved, **{k: v for k, v in anchor.items() if not saved.get(k)}}
        if _release_changed(current, prior) or _clock_conflict(
            current, saved.get("duration_ms"), anchor.get("duration_ms")
        ):
            return track.model_copy(update={
                "raw_metadata": {**track.raw_metadata, "copy_conflict": True}
            }), {}
        if not compare_copies or track.raw_metadata.get("copy_conflict"):
            return track, {}
        # A missing field on the old anchor cannot neutralize a new fact.
        # Supply it to this binding's release comparison, never to automatic
        # matching, membership, or another copy's own playback evidence.
        details = {
            **album_fields(current.raw_metadata),
            "artist": current.artist,
            "title": current.title,
            "album": current.album,
            "duration_ms": current.duration_ms,
            "isrc": normalize_isrc(current.isrc),
        }
        return track, {
            k: v for k, v in details.items() if v and saved.get(k) in (None, "")
        }


def _release_changed(track: RemoteTrack, saved: dict) -> bool:
    for name in ("artist", "title", "album"):
        old = saved.get(name)
        new = getattr(track, name)
        if isinstance(old, str) and old.strip() and new.strip() and old != new:
            if normalize_text(old) != normalize_text(new):
                return True
    code = normalize_isrc(track.isrc)
    if code and normalize_isrc(saved.get("isrc")) not in (None, code):
        return True
    old_slots = album_fields(saved)
    return any(
        key in old_slots and old_slots[key] != value
        for key, value in album_fields(track.raw_metadata).items()
    )


def _collect(
    dumps: dict[str, ProviderDump], *, copies: CopyObservations | None = None
) -> list[Obs]:
    found: dict[tuple[str, str], Obs] = {}
    copies = copies or CopyObservations()

    def add(track: RemoteTrack, *, liked: bool, in_library: bool) -> None:
        if track.raw_metadata.get("source_type") == "local":
            return
        if track.provider not in _RANK or not track.catalog_id:
            return
        key = (track.provider, track.catalog_id)
        current = found.get(key)
        # A playlist-only handle that stands in for a saved catalog song must
        # not become that song's library id. Favorites keep their own binding.
        library_item_id = (
            None if track.raw_metadata.get("retained_coverage") else track.library_item_id
        )
        if current is not None:
            if track.raw_metadata.get("source_type") == "upload":
                current.raw = dict(current.raw, source_type="upload")
            current.raw.update(copies.merge(current, current.raw, track))
            current.raw.update(album_fields(track.raw_metadata))
            current.liked = current.liked or liked
            current.in_library = current.in_library or in_library
            if not current.library_item_id and library_item_id:
                current.library_item_id = library_item_id
            if not current.isrc:
                current.isrc = normalize_isrc(track.isrc)
            if current.explicit is None:
                current.explicit = track.explicit
            if current.content_rating is None:
                current.content_rating = track.content_rating
            if not current.audio_traits:
                current.audio_traits = tuple(track.audio_traits)
            if not current.artwork_url:
                current.artwork_url = sanitize_artwork_url(track.artwork_url)
            return
        observed = _observation(track, liked=liked, in_library=in_library)
        observed.library_item_id = library_item_id
        found[key] = observed

    for provider in PROVIDERS:
        dump = dumps.get(provider)
        if dump is None:
            continue
        trust_likes = provider != "apple" or dump.favorites_complete
        for track in dump.liked_tracks:
            add(track, liked=trust_likes, in_library=False)
        for track in dump.extra_library_tracks:
            add(track, liked=False, in_library=True)
        # A retained Apple catalog copy proves membership only. Process it
        # after direct evidence so its saved clock can never replace a fresh
        # recording clock just because that playlist was listed first.
        retained = []
        for playlist in dump.playlists:
            session_playlist = standard_repertoire(playlist.name)
            for track in playlist.tracks:
                if (
                    provider == "apple" and track.raw_metadata.get("retained_coverage")
                    and not valid_library_song_id(track.catalog_id)
                ):
                    retained.append((track, session_playlist))
                    continue
                add(track, liked=False, in_library=False)
                if session_playlist and (obs := found.get((provider, track.catalog_id))):
                    obs.standard_repertoire = True
        for track, session_playlist in retained:
            key = (provider, track.catalog_id)
            if key not in found:
                add(track, liked=False, in_library=False)
            if session_playlist and (obs := found.get(key)):
                obs.standard_repertoire = True
    return list(found.values())


def _recording_labels(raw: dict) -> tuple[bool | None, str | None]:
    """Read public labels first, with the provider's legacy attributes as fallback."""
    rating = raw.get("content_rating") or raw.get("contentRating")
    explicit = raw.get("explicit")
    attrs = raw.get("attributes")
    if not isinstance(explicit, bool) and not rating and isinstance(attrs, dict):
        rating, explicit = attrs.get("contentRating"), attrs.get("explicit")
    return (
        explicit if isinstance(explicit, bool) else None,
        rating if isinstance(rating, str) else None,
    )


def _merge_rating(raw: dict, track: RemoteTrack) -> dict:
    rating = (track.content_rating or "").strip().lower()
    if rating not in {"explicit", "clean", "cleaned"}:
        rating = None
    merged = raw.copy()
    if not _private_source(raw):
        merged.update(merge_playback(raw, track.raw_metadata, observation=track))
        if track.provider == "apple" and track.audio_traits and playback_fields(track.raw_metadata):
            merged["audio_traits"] = list(track.audio_traits)
    if track.explicit is not None:
        merged["explicit"] = track.explicit
        # An obsolete explicit label would otherwise override a fresh false
        # flag, or a previous clean label could defeat a fresh explicit flag.
        _, prior = _recording_labels(raw)
        if not rating and prior and (prior.strip().lower() == "explicit") != track.explicit:
            merged.pop("content_rating", None)
            merged.pop("contentRating", None)
    if rating:
        merged["content_rating"] = rating
        if track.explicit is None and isinstance(raw.get("explicit"), bool):
            merged["explicit"] = rating == "explicit"
    return merged


@dataclass
class AliasEvidence:
    canonical_isrc: str | None
    recordings: list[RemoteTrack] = field(default_factory=list)


def _alias_evidence(
    conn: sqlite3.Connection,
    tracks: dict[tuple[str, str], RemoteTrack],
    *,
    added: set[str] | None = None,
    matching: bool = True,
) -> dict[str, AliasEvidence]:
    """Aliases can veto a match but never occupy a writable group slot."""
    evidence = {}
    check_clocks = any("_copy_duration_bounds" in t.raw_metadata for t in tracks.values())
    rows = conn.execute(
        "SELECT a.*, t.isrc, t.duration_ms AS anchor_clock "
        "FROM track_provider_aliases a JOIN tracks t USING (canonical_id)"
        if matching or check_clocks else "SELECT * FROM track_provider_aliases"
    )
    for row in rows:
        cid = row["canonical_id"]
        key = row["provider"], row["catalog_id"]
        if not matching and key not in tracks:
            continue
        try:
            payload = json.loads(row["raw_json"] or "{}")
        except ValueError:
            payload = {}
        raw = payload if isinstance(payload, dict) else {}
        fresh = tracks.get(key)
        if fresh and not (
            fresh.raw_metadata.get("retained_coverage")
            or fresh.raw_metadata.get("rating_only")
            or fresh.raw_metadata.get("ytm_swap_projected")
            or (key[0] == "apple" and raw.get("apple_cloud_status") in APPLE_UPLOAD_STATUSES)
        ):
            merged = _merge_rating(raw, fresh)
            if "_copy_duration_bounds" in fresh.raw_metadata and _clock_conflict(
                fresh, raw.get("duration_ms"), row["anchor_clock"]
            ):
                merged["copy_conflict"] = True
            # A legacy alias can have no document. Fill only from the exact
            # public ID we just read. Never overwrite a conflicting claim.
            if playback_fields(fresh.raw_metadata) and not _private_source(raw):
                merged.setdefault("catalog_id", fresh.catalog_id)
            merged.update(album_fields(fresh.raw_metadata))
            for name in ("artist", "title", "album", "duration_ms"):
                if value := getattr(fresh, name):
                    merged[name] = value
            if code := normalize_isrc(fresh.isrc):
                merged["isrc"] = code
            handle = row["library_item_id"]
            if fresh.provider == "apple" and fresh.library_item_id:
                handle = fresh.library_item_id
            if merged != raw or handle != row["library_item_id"]:
                if "artwork_url" in merged:
                    merged["artwork_url"] = sanitize_artwork_url(merged["artwork_url"])
                conn.execute(
                    "UPDATE track_provider_aliases SET raw_json=?, library_item_id=?, updated_at=? "
                    "WHERE id=?",
                    (json.dumps(scrub(merged, []), sort_keys=True), handle, utcnow(), row["id"]),
                )
                if added is not None:
                    added.add(cid)
            raw = merged
        if not matching:
            continue
        explicit, rating = _recording_labels(raw)
        if cid not in evidence:
            evidence[cid] = AliasEvidence(normalize_isrc(row["isrc"]))
        rec = stored_recording(raw)
        evidence[cid].recordings.append(
            rec.model_copy(
                update={
                    "provider": key[0],
                    "catalog_id": key[1],
                    "explicit": explicit if explicit is not None else rec.explicit,
                    "content_rating": rating or rec.content_rating,
                    "isrc": normalize_isrc(raw.get("isrc")),
                }
            )
        )
    if matching:
        for cid, isrc in conn.execute(
            "SELECT canonical_id, isrc FROM tracks WHERE isrc IS NOT NULL AND trim(isrc) != ''"
        ):
            if code := normalize_isrc(isrc):
                evidence.setdefault(cid, AliasEvidence(code))
    return evidence


def _private_source(raw: dict) -> str | None:
    nested = raw.get("raw_metadata") if isinstance(raw.get("raw_metadata"), dict) else {}
    for candidate in (raw.get("source_type"), nested.get("source_type")):
        if candidate in ("upload", "local"):
            return candidate
    if (
        raw.get("ytm_private_disputed")
        or raw.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or nested.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or "FEmusic_library_privately_owned_" in str(album_fields(raw).get("album_id"))
    ):
        return "upload"
    return None


def _retain_recording_evidence(obs: Obs, raw: dict) -> None:
    """An abbreviated read does not clear evidence from this exact recording."""
    if raw.get("catalog_id") and raw["catalog_id"] != obs.catalog_id:
        return
    obs.raw = {**album_fields(raw), **obs.raw, **merge_playback(raw, obs.raw, observation=obs)}
    if kind := _private_source(raw):
        obs.raw = {**obs.raw, "source_type": kind}
    if not obs.artwork_url:
        obs.artwork_url = sanitize_artwork_url(raw.get("artwork_url"))
    if not obs.isrc:
        obs.isrc = normalize_isrc(raw.get("isrc"))
    if not obs.audio_traits and isinstance(raw.get("audio_traits"), list):
        obs.audio_traits = tuple(s for s in raw["audio_traits"] if isinstance(s, str))
    if obs.explicit is None and not obs.content_rating:
        obs.explicit, obs.content_rating = _recording_labels(raw)


def _audit_recordings(
    conn: sqlite3.Connection, observations: list[Obs], copies: CopyObservations
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], RemoteTrack], set[str]]:
    """Keep known active labels when an abbreviated read omits them. Hold provisional IDs."""
    observed = {obs.key: obs for obs in observations}
    absent = {}
    reserved = set()
    veto_owners = set()
    for row in conn.execute("""
        SELECT b.provider, b.catalog_id, b.status, b.raw_json, t.source_type, b.id,
               b.canonical_id, t.display_artist, t.display_title, t.display_album, t.duration_ms,
               t.isrc
        FROM track_provider_bindings b
        LEFT JOIN tracks t USING(canonical_id)
        WHERE b.catalog_id IS NOT NULL
    """):
        provider, catalog, status, raw, track_source, binding = row[:6]
        key = provider, catalog
        if status != "active":
            # A provisional lookup ID cannot anchor a match or change owners,
            # even when it appears in the library under a different canonical.
            reserved.add(key)
            continue
        obs = observed.get(key)
        if not obs and raw is None and track_source not in ("upload", "local"):
            continue
        try:
            payload = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        # Pin the original primary even across omissions. A playable repeat can
        # refresh its evidence, but cannot reverse an operator's split veto.
        if binding > 0 and payload.get("catalog_hold") == _APPLE_ORIGIN_SPLIT_VETO:
            veto_owners.add(row["canonical_id"])
            if obs:
                obs.split_veto_owner = row["canonical_id"]
        private_kind = _private_source(payload) or (
            track_source if track_source in ("upload", "local") else None
        )
        explicit, rating = _recording_labels(payload)
        if obs:
            # Capture contradictions before the audit replaces the binding
            # and possibly its canonical display. Keep the actual observation
            # intact for matching. Aliases have their own evidence check.
            if (
                binding > 0 and not private_kind
                and copies.can_check_release(provider, catalog, obs.raw)
            ):
                artist, title, album, clock, code = row[7:]
                checked, _ = copies.check_primary(
                    obs.recording().model_copy(update={"raw_metadata": obs.raw}), payload,
                    anchor=dict(
                        artist=artist, title=title, album=album, duration_ms=clock, isrc=code
                    ),
                    compare_copies=False,
                )
                if checked.raw_metadata.get("copy_conflict"):
                    obs.raw["copy_conflict"] = True
            _retain_recording_evidence(obs, payload)
            if private_kind:
                obs.raw = {**obs.raw, "source_type": private_kind}
        elif (
            explicit is not None
            or rating
            or payload.get("title")
            or payload.get("isrc")
            or album_fields(payload)
            or private_kind
        ):
            # An absent anchor can veto a rating or release mismatch. Never
            # index it as a candidate, like or playlist occurrence.
            metadata = {
                name: payload[name]
                for name in ("artist", "title", "album", "isrc")
                if isinstance(payload.get(name), str)
            }
            duration = payload.get("duration_ms")
            raw_meta = album_fields(payload)
            if private_kind:
                raw_meta["source_type"] = private_kind
            absent[key] = RemoteTrack(
                provider=provider,
                catalog_id=catalog,
                explicit=explicit,
                content_rating=rating,
                duration_ms=duration if type(duration) is int else None,
                raw_metadata=raw_meta,
                **metadata,
            )
    return reserved, absent, veto_owners


def _stored_slots(conn: sqlite3.Connection) -> ProviderSlots:
    """An unavailable Apple file still occupies its slot, even without a catalog ID."""
    slots: ProviderSlots = {}
    for row in conn.execute(f"""
        SELECT t.canonical_id, m.provider, m.catalog_id FROM tracks t
        LEFT JOIN track_provider_map m ON t.canonical_id=m.canonical_id
          AND (m.status != 'unavailable' OR m.catalog_id IS NOT NULL OR m.match_tier='manual'
               OR {_APPLE_FILE_SLOT})
    """):
        owners = slots.setdefault(row["canonical_id"], {})
        if row["provider"]:
            owners[row["provider"]] = row["catalog_id"]
    return slots


def _audit_ownership(
    conn: sqlite3.Connection, observations: list[Obs], exclusions: set[Pair], held_owners: set[str]
) -> tuple[ProviderSlots, dict[tuple[str, str], tuple[str, str]]]:
    slots = _stored_slots(conn)
    # A catalog relink on the same Apple library song can retain its old
    # catalog id in the audited payload. The library identity corroborates
    # that alias even while the manually selected catalog slot stays fixed.
    library_aliases = {
        row["canonical_id"]: tuple(row)[1:]
        for row in conn.execute("""
            SELECT canonical_id, json_extract(raw_json, '$.catalog_id') AS old_catalog,
                   library_item_id, display_artist, display_title, display_album, duration_ms
            FROM track_provider_map JOIN tracks USING (canonical_id)
            WHERE provider='apple' AND status='active' AND library_item_id IS NOT NULL
              AND json_valid(raw_json) AND old_catalog != catalog_id
        """)
    }
    # Before the first live checkpoint a private YTM video may already
    # belong to a catalog owner. Pin all its slots, including on partial reads.
    private = {obs.key for obs in observations if _personal_upload(obs)}
    occupied = set(held_owners)
    if private:
        occupied.update(
            cid for cid, providers in slots.items()
            if any((p, catalog) in private for p, catalog in providers.items())
        )
    occupied.update(
        cid
        for (cid,) in conn.execute(f"""
        SELECT canonical_id FROM recording_group_members
        UNION SELECT canonical_id FROM track_provider_map m WHERE {_APPLE_FILE_SLOT}
        UNION SELECT canonical_id FROM track_provider_fallbacks
        UNION SELECT via_canonical_id FROM track_provider_fallbacks
        UNION SELECT binding_canonical_id FROM like_fallback_claims
        UNION SELECT logical_canonical_id FROM like_fallback_claims
    """)
    )
    # Keep both sides of explicit audit findings addressable across a refresh.
    occupied.update(cid for (cid,) in conn.execute(
        """
        WITH findings AS (
            SELECT canonical_id, candidates_json FROM review_queue
            WHERE status='pending' AND reason IN (SELECT value FROM json_each(?))
        )
        SELECT canonical_id FROM findings
        UNION SELECT json_extract(c.value, '$.canonical_id')
        FROM findings f, json_each(CASE WHEN json_valid(f.candidates_json)
                                      THEN f.candidates_json END) c
        WHERE c.type='object'
        """, (json.dumps(sorted(AUDIT_REASONS)),)
    ) if isinstance(cid, str) and cid)
    returning = set()
    for obs in observations:
        cid = _track_id(obs)
        if cid not in slots or slots[cid].get(obs.provider) == obs.catalog_id:
            continue
        identity = (
            obs.catalog_id,
            obs.library_item_id,
            obs.artist,
            obs.title,
            obs.album,
            obs.duration_ms,
        )
        if (
            obs.provider == "apple"
            and library_aliases.get(cid) == identity
            and not any(
                catalog and pair_excluded(exclusions, *obs.key, p, catalog)
                for p, catalog in slots[cid].items()
            )
        ):
            slots[cid][obs.provider] = obs.catalog_id
            continue
        returning.add(obs.key)
        salt = 0
        while cid in slots and slots[cid].get(obs.provider) != obs.catalog_id:
            occupied.add(cid)
            salt += 1
            cid = _track_id(obs, salt=salt)
    # A returning catalog may already own a salted id from an earlier audit.
    if returning:
        occupied.update(
            cid
            for cid, providers in slots.items()
            if any((p, catalog) in returning for p, catalog in providers.items())
        )
    excluded_keys = {key for pair in exclusions for key in pair}
    occupied.update(
        cid
        for cid, providers in slots.items()
        if any((p, catalog) in excluded_keys for p, catalog in providers.items())
    )
    # Keep the active source of a pending lookup and both sides of a manual
    # choice. Live checkpoints and displaced hash owners also retain their IDs.
    # An absent mirror copy keeps its occurrences and their catalog bindings
    # even before the first automatic sync has written a checkpoint.
    anchors = {
        (r["provider"], r["catalog_id"]): (r["canonical_id"], r["match_tier"])
        for r in conn.execute(
            """
            SELECT canonical_id, provider, catalog_id, match_tier FROM track_provider_map
            WHERE catalog_id IS NOT NULL AND status='active' AND (
                canonical_id IN (SELECT value FROM json_each(?))
                OR canonical_id IN (SELECT canonical_id FROM track_provider_bindings
                                    WHERE match_tier='manual' OR status='needs_review')
                -- The other side of a retargeted review must also keep its
                -- canonical ID when both recordings return in a full audit.
                OR canonical_id IN (
                    SELECT json_extract(c.value, '$.canonical_id')
                    FROM review_queue q, json_each(
                        CASE WHEN json_valid(q.candidates_json) THEN q.candidates_json END
                    ) c
                    WHERE q.status='pending' AND c.type='object'
                      AND q.canonical_id IN (
                          SELECT canonical_id FROM track_provider_bindings
                          WHERE match_tier='manual' AND status='active'
                      )
                )
                OR canonical_id IN (
                    SELECT i.canonical_id FROM playlists p JOIN playlist_items i USING (playlist_id)
                    WHERE p.sync_mode='from_ytm' AND p.deleted_at IS NULL AND i.deleted_at IS NULL)
                OR (EXISTS (SELECT 1 FROM sync_snapshots WHERE scope LIKE 'live:%')
                    AND (canonical_id IN (SELECT canonical_id FROM likes)
                         OR canonical_id IN (SELECT canonical_id FROM playlist_items)))
            )
        """,
            (json.dumps(sorted(occupied)),),
        )
    }
    return slots, anchors


def _match(
    observations: list[Obs],
    manual: dict[tuple[str, str], str],
    exclusions: set[tuple[tuple[str, str], tuple[str, str]]] | None = None,
    slots: ProviderSlots | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    session_artists: frozenset[str] = frozenset(),
    absent: dict[tuple[str, str], RemoteTrack] | None = None,
    alias_evidence: dict[str, AliasEvidence] | None = None,
    review_pinned_titles: set[tuple[str, str]] | None = None,
    recording_groups: dict[str, str] | None = None,
    linked_keys: dict[str, set[tuple[str, str]]] | None = None,
) -> tuple[list[Group], list[dict[str, Any]]]:
    blocked = exclusions or set()
    slots = slots or {}
    groups: list[Group] = []
    by_id: dict[str, Group] = {}
    by_key: dict[tuple[str, str], Group] = {}
    index = _GroupIndex(observations, slots)
    if conn is not None:
        index.tracklists = load_cached_tracklist_context(conn)
        index.covers = load_cached_fingerprints(conn, (obs.artwork_url for obs in observations))
    index.session_artists.update(session_artists)
    pending: list[tuple[Obs, list[Group], str]] = []
    release_pairs = []

    persisted = defaultdict(set)
    for key, cid in manual.items():
        persisted[cid].add(key)

    def create(obs: Obs, tier: str, canonical_id: str | None = None) -> Group:
        if canonical_id is None:
            salt = 0
            cid = _track_id(obs)
            while cid in by_id or (cid in slots and slots[cid].get(obs.provider) != obs.catalog_id):
                salt += 1
                cid = _track_id(obs, salt=salt)
        else:
            cid = canonical_id
        group = by_id.get(cid)
        if group is None:
            group = Group(canonical_id=cid, persisted_keys=persisted.get(cid, set()))
            if linked_keys:
                group.linked_keys = linked_keys.get(cid)
            if alias_evidence and cid in alias_evidence:
                group.alias_evidence = tuple(alias_evidence[cid].recordings)
                group.canonical_isrc = alias_evidence[cid].canonical_isrc
            if absent and group.persisted_keys:
                group.preserved_evidence = tuple(
                    absent[k] for k in group.persisted_keys if k in absent
                )
            groups.append(group)
            by_id[cid] = group
        if obs.provider not in group.members:
            _attach(group, obs, tier, index)
        else:
            index.observe(group, obs)
        by_key[obs.key] = group
        return group

    for obs in observations:
        if obs.key in manual:
            create(obs, "manual", manual[obs.key])

    remaining = [obs for obs in observations if obs.key not in by_key]
    remaining.sort(key=lambda obs: (_RANK[obs.provider], obs.catalog_id))
    for obs in remaining:
        candidates = [
            (
                group,
                _group_conflict(obs, group, same_isrc=True, index=index)
                or _third_provider_conflict(index, obs, group),
            )
            for group in _isrc_groups(index, obs)
            if not _excluded_group(obs, group, blocked)
        ]
        isrc_hits = [group for group, conflict in candidates if not conflict]
        if candidates and not isrc_hits:
            reasons = {
                _REVIEW_REASONS.get(reason, "multiple_candidates")
                for _, reason in candidates
                if reason
            }
            reason = reasons.pop() if len(reasons) == 1 else "multiple_candidates"
            # Report distinct releases after all slots have settled. They can
            # share providers and can already be independently anchored.
            if reason != "album_mismatch" or any(
                index.tracklist(obs, g) == "different" and not _different_release(obs, g)
                for g, _ in candidates
            ):
                pending.append((obs, [group for group, _ in candidates], reason))
            create(obs, "unmatched")
            continue
        if len(candidates) > 1 and _uncertain_tie(index, obs, [g for g, _ in candidates]):
            pending.append((obs, [g for g, _ in candidates], "multiple_candidates"))
            create(obs, "unmatched")
            continue
        if len(isrc_hits) == 1 and not obs.norm_title and len(candidates) > 1:
            pending.append((obs, [g for g, _ in candidates], "multiple_candidates"))
            create(obs, "unmatched")
            continue
        if len(isrc_hits) == 1:
            _attach(isrc_hits[0], obs, "isrc", index)
            by_key[obs.key] = isrc_hits[0]
            continue
        if len(isrc_hits) > 1:
            strict = [
                g
                for g in isrc_hits
                if obs.norm_title
                and _compare(obs, g.rep()) in {"match", "variant"}
                and obs.norm_album
                and g.rep().norm_album == obs.norm_album
            ]
            preferred = strict[0] if len(strict) == 1 else _same_release_copy(index, obs, strict)
            if preferred:
                _attach(preferred, obs, "isrc", index)
                by_key[obs.key] = preferred
                continue
            pending.append((obs, isrc_hits, "multiple_candidates"))
            create(obs, "unmatched")
            continue
        decision, chosen, reason_groups, reason = _classify(index, obs, blocked)
        if decision == "new" and not obs.album.strip():
            decision, chosen, reason_groups, reason = _library_title_match(
                index, obs, by_key, blocked
            )
        if decision == "merge" and chosen is not None:
            shared_isrc = obs.isrc and any(m.isrc == obs.isrc for m in chosen.members.values())
            if index.tracklist(obs, chosen) == "different" or (
                not shared_isrc
                and index.cover(obs, chosen) == "different"
                and not _different_release(obs, chosen)
            ):
                reason_groups, reason = [chosen], "album_mismatch"
                decision = "review"
            else:
                _attach(chosen, obs, "strict_meta", index)
                by_key[obs.key] = chosen
                continue
        source = create(obs, "unmatched")
        if reason == "duplicate_recording":
            (target,) = reason_groups
            peer = next(
                (m for m in target.members.values() if distinct_albums(obs.album, m.album)),
                target.rep(),
            )
            release_pairs.append((source, obs, target, peer))
        elif decision == "review" and reason is not None:
            pending.append((obs, reason_groups, reason))

    _second_pass(groups, pending, blocked)
    reviews = _finalize_reviews(index, groups, by_key, pending, blocked)
    reviews.extend(_release_reviews(index, blocked, recording_groups, release_pairs))
    if review_pinned_titles:
        # A live checkpoint may own each side of a split. An approved review
        # can move likes and playlist occurrences together without losing them.
        for (provider, _), videos in index.library_titles.items():
            if provider != "ytm" or len(videos) != 1:
                continue
            video = videos[0]
            if video.key not in review_pinned_titles:
                continue
            source = by_key[video.key]
            if set(slots.get(source.canonical_id, {})) != {"ytm"} or len(source.members) != 1:
                continue
            decision, target, candidates, reason = _library_title_match(
                index, video, by_key, blocked
            )
            if decision == "review" and reason == "missing_metadata" and len(candidates) == 1:
                target = candidates[0]
            if target is None:
                continue
            apple = target.members["apple"]
            if apple.key not in manual:
                # An unpinned Apple row already went through ordinary matching.
                # Do not replace a wider review with this single reverse pair.
                continue
            reviews.append(
                {
                    "review_id": _review_id(video, "missing_metadata", "apple"),
                    "source_provider": "ytm",
                    "target_provider": "apple",
                    "canonical_id": source.canonical_id,
                    "reason": "missing_metadata",
                    "source_track": _public_track(video, source.canonical_id),
                    "candidates": [_public_track(apple, target.canonical_id)],
                }
            )
    return groups, reviews


class _GroupIndex:
    """Canonical groups keyed by ISRC and normalized title for O(1) candidate lookup."""

    def tracklist(self, obs: Obs, group: Group):
        if (not self.tracklists.albums and not self.tracklists.refs
                and not obs.raw.get("total_tracks")):
            return "unknown"
        return compare_binding_tracklists(
            [_public_track(obs, "")],
            [*(_public_track(m, "") for m in group.members.values()),
             *group.preserved_evidence, *group.alias_evidence,
             *({"provider": p, "catalog_id": key} for p, key in group.persisted_keys
               if p not in group.members)],
            self.tracklists,
        ).verdict

    def compatible(self, obs, group):
        return compatible_tracks(
            [_public_track(obs, "")],
            [
                *(_public_track(m, "") for m in group.members.values()),
                *group.preserved_evidence,
                *group.alias_evidence,
            ],
            group.canonical_isrc,
        )

    def confirmed(self, obs, group):
        return (self.tracklist(obs, group) == "same" and self.cover(obs, group) == "same"
                and self.compatible(obs, group))

    def cover(self, obs: Obs, group: Group) -> Verdict:
        return compare_artwork_urls(
            [obs.artwork_url], (m.artwork_url for m in group.members.values()), self.covers
        )[0]

    def __init__(self, observations: list[Obs], slots: ProviderSlots) -> None:
        self.slots = slots
        self.covers = {}
        self.tracklists = TracklistContext()
        # Include future and occupied provider slots. Greedy iteration must not
        # make a single/album pair appear unique merely because one ID came first.
        self.provider_isrcs: dict[tuple[str, str], list[Obs]] = defaultdict(list)
        self.editions: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        self.release_credits: dict[tuple[str, str, str, str], set[str]] = defaultdict(set)
        self.catalog: dict[tuple[str, str], list[Obs]] = defaultdict(list)
        self.library_titles: dict[tuple[str, str], list[Obs]] = defaultdict(list)
        self.session_artists: set[str] = set()
        self.leads: dict[str, set[str]] = defaultdict(set)
        for obs in observations:
            if obs.isrc and not obs.inherited_isrc:
                self.provider_isrcs[obs.provider, obs.isrc].append(obs)
            if key := library_title_key(obs.artist, obs.title, obs.album):
                self.library_titles[obs.provider, key].append(obs)
            for key in obs.lookup_keys:
                self.catalog[obs.provider, key].append(obs)
            if obs.credits.listed:
                self.leads[obs.norm_title].update(obs.credits.listed[0])
                if obs.standard_repertoire:
                    self.session_artists.update(obs.credits.listed[0])
                for primary in obs.credits.listed[0]:
                    self.editions[obs.provider, obs.norm_title, primary].add(obs.catalog_id)
                    self.release_credits[obs.provider, obs.norm_title, primary, obs.norm_album].add(
                        obs.catalog_id
                    )
        self.by_isrc: dict[str, list[Group]] = defaultdict(list)
        self.by_rep: dict[str, list[Group]] = defaultdict(list)
        self._rep_keys: dict[int, frozenset[str]] = {}
        self._isrcs: dict[int, set[str]] = defaultdict(set)

    def accepts(self, group: Group, obs: Obs) -> bool:
        slot = self.slots.get(group.canonical_id, {})
        return obs.provider not in group.members and (
            obs.provider not in slot or slot[obs.provider] == obs.catalog_id
        )

    def unique_release(self, obs: Obs) -> bool:
        return bool(obs.credits.listed) and all(
            len(self.editions[obs.provider, obs.norm_title, name]) == 1
            for name in obs.credits.listed[0]
        )

    def unique_credit_listing(self, obs: Obs) -> bool:
        return all(
            len(self.release_credits[obs.provider, obs.norm_title, name, obs.norm_album]) == 1
            for name in obs.credits.listed[0]
        )

    def observe(self, group: Group, obs: Obs) -> None:
        if obs.isrc and obs.isrc not in self._isrcs[id(group)]:
            self._isrcs[id(group)].add(obs.isrc)
            self.by_isrc[obs.isrc].append(group)
        rep = group.rep()
        keys = rep.lookup_keys
        previous = self._rep_keys.get(id(group), frozenset())
        for key in previous - keys:
            self.by_rep[key].remove(group)
        for key in keys - previous:
            self.by_rep[key].append(group)
        self._rep_keys[id(group)] = keys

    def unique_variant(self, obs: Obs, peer: Obs) -> bool:
        # Check even future catalog IDs in the incoming provider's slot.
        for key in peer.aliases | peer.roman:
            for candidate in self.catalog[obs.provider, key]:
                if candidate is not obs and _compare(candidate, peer) in {
                    "match",
                    "variant",
                    "missing",
                }:
                    return False
        return True

    def rounded_release_safe(self, obs: Obs) -> bool:
        leads = obs.credits.listed[0]
        if leads & self.session_artists or self.leads[obs.norm_title] - leads:
            return False
        return not any(
            candidate is not obs
            and candidate.credits.listed
            and leads & candidate.credits.listed[0]
            for candidate in self.catalog[obs.provider, obs.norm_title]
        )


def _library_title_match(index: _GroupIndex, obs: Obs, by_key: dict, exclusions: set[Pair]):
    """Use literal titles even when another service supplies the display credit."""
    miss = ("new", None, [], None)
    key = library_title_key(obs.artist, obs.title, obs.album)
    if not key or obs.provider not in {"apple", "ytm"}:
        return miss
    other = "apple" if obs.provider == "ytm" else "ytm"
    peers = index.library_titles.get((other, key), ())
    possible = []
    for peer in peers:
        group = by_key.get(peer.key)
        if (
            group is None
            or not index.accepts(group, obs)
            or _excluded_group(obs, group, exclusions)
        ):
            continue
        apple, video = (obs, peer) if obs.provider == "apple" else (peer, obs)
        if (
            not apple.catalog_id.isdecimal()
            or has_audio_suffix(apple.title)
            or not missing_artist(video.artist)
            or not (
                has_audio_suffix(video.title) or (apple.inferred_artist and video.inferred_artist)
            )
            or video.raw.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
            or any(t.raw.get("source_type") in {"upload", "local"} for t in (apple, video))
            or not _rounded_clocks(apple, video)
            or (apple.isrc and video.isrc and apple.isrc != video.isrc)
        ):
            continue
        possible.append(group)
    if not possible:
        return miss
    # Both providers must be unique, including later IDs, regardless of input order.
    if len(peers) != 1 or len(index.library_titles[obs.provider, key]) != 1:
        return "review", None, possible, "multiple_candidates"
    group = possible[0]
    if conflict := _group_conflict(obs, group):
        return "review", None, possible, _REVIEW_REASONS[conflict]
    if any(
        (obs.provider, member.isrc) in index.provider_isrcs and member.isrc != obs.isrc
        for member in group.members.values()
    ):
        return miss
    # Identical embedded credits without a filename can still describe
    # different releases. Surface the pair even when the Spotify title uses
    # another script, but do not infer album agreement.
    if not has_audio_suffix(obs.title) and not has_audio_suffix(peers[0].title):
        return "review", None, possible, "missing_metadata"
    return "merge", group, [], None


def _release_review(a: str, left: Obs, b: str, right: Obs) -> dict[str, Any]:
    key = hashlib.sha256(json.dumps(sorted((a, b))).encode()).hexdigest()[:20]
    return {
        "review_id": f"rev_release_{key}",
        "source_provider": left.provider,
        "target_provider": right.provider,
        "canonical_id": a,
        "reason": "duplicate_recording",
        "source_track": _public_track(left, a),
        "candidates": [_public_track(right, b)],
    }


def _upload_alias_reviews(conn, uploads, groups, exclusions):
    """Compare across the boundary only after both releases have independent owners."""
    linked = {r[0] for r in conn.execute("""
        SELECT a.canonical_id FROM recording_group_members a
        JOIN recording_group_members b USING(group_id)
        JOIN tracks t ON t.canonical_id=b.canonical_id
        WHERE COALESCE(t.source_type,'catalog')='catalog'
    """)}
    catalog = defaultdict(list)
    for group in groups:
        for obs in _ordered(group):
            if not _personal_upload(obs) and obs.norm_title and obs.norm_artist:
                catalog[obs.norm_artist, obs.norm_title].append((group, obs))
    # A lookup can already be pending against a different primary on the
    # same release. Do not offer a second decision for the same owners.
    seen = {frozenset(pair) for pair in conn.execute("""
        SELECT q.canonical_id, json_extract(c.value,'$.canonical_id')
        FROM review_queue q, json_each(
            CASE WHEN json_valid(q.candidates_json) THEN q.candidates_json END
        ) c WHERE q.status='pending' AND c.type='object'
    """)}
    for upload in uploads:
        cid = upload.canonical_id
        if cid in linked:
            continue
        for left in _ordered(upload):
            for group, right in catalog.get((left.norm_artist, left.norm_title), ()):
                target = group.canonical_id
                pair = frozenset((cid, target))
                if pair in seen or _compare(left, right) not in {"match", "repackage"}:
                    continue
                if _group_conflict(left, group) or _group_conflict(right, upload):
                    continue
                if exclusions and group_exclusions(conn, group_track_ids(conn, cid, target)):
                    continue
                seen.add(pair)
                yield _release_review(cid, left, target, right)


def _release_reviews(
    index: _GroupIndex, exclusions: set[Pair], linked: dict[str, str] | None,
    metadata_pairs: list[tuple[Group, Obs, Group, Obs]],
) -> list[dict[str, Any]]:
    """Offer each sane cross-release pair once, including occupied provider slots."""
    reviews = []
    seen = set()

    def offer(source: Group, left: Obs, target: Group, right: Obs) -> None:
        a, b = source.canonical_id, target.canonical_id
        # Live indexing supplies the whole library as anchors. Only full
        # audits (which supply group membership) revisit two known owners.
        if linked is None and source.persisted_keys and target.persisted_keys:
            return
        if linked and a in linked and linked[a] == linked.get(b):
            return
        pair = tuple(sorted((a, b)))
        if pair in seen or any(
            _excluded_group(obs, target, exclusions) for obs in source.members.values()
        ):
            return
        seen.add(pair)
        reviews.append(_release_review(a, left, b, right))

    for comparison in metadata_pairs:
        offer(*comparison)
    for code, groups in index.by_isrc.items():
        for target, source in combinations(groups, 2):
            left = next(
                (o for o in source.members.values() if o.isrc == code and o.norm_album), None
            )
            right = next(
                (o for o in target.members.values() if o.isrc == code and o.norm_album), None
            )
            if not left or not right or not distinct_albums(left.album, right.album):
                continue
            if recording_conflict(left.recording(), right.recording(), same_isrc=True):
                continue
            offer(source, left, target, right)
    for groups in index.by_rep.values():
        for target, source in combinations(groups, 2):
            a, b = source.canonical_id, target.canonical_id
            if tuple(sorted((a, b))) in seen or (
                linked and a in linked and linked[a] == linked.get(b)
            ):
                continue
            matched = False
            for left in source.members.values():
                if not _different_release(left, target) or _group_conflict(left, target):
                    continue
                for right in target.members.values():
                    if not distinct_albums(left.album, right.album):
                        continue
                    kind = _compare(left, right)
                    if kind == "repackage":
                        if "ytm" in (left.provider, right.provider) and not (
                            index.rounded_release_safe(left) and index.rounded_release_safe(right)
                        ):
                            continue
                    elif kind == "album":
                        if not (
                            index.rounded_release_safe(left)
                            and index.rounded_release_safe(right)
                            and _artists(left, right) == "exact"
                            and left.norm_title == right.norm_title
                            and not (left.tags or right.tags)
                            and _rounded_clocks(left, right)
                            and left.credits.producers == right.credits.producers
                            and not (left.isrc and right.isrc and left.isrc != right.isrc)
                            and _rounded_repackage(left, right)
                        ):
                            continue
                    elif kind not in {"match", "variant"}:
                        continue
                    if kind in {"repackage", "album"} and not (
                        index.unique_release(left) and index.unique_release(right)
                    ):
                        continue
                    offer(source, left, target, right)
                    matched = True
                    break
                if matched:
                    break
    return reviews


def _second_pass(
    groups: list[Group],
    pending: list[tuple[Obs, list[Group], str]],
    exclusions: set[tuple[tuple[str, str], tuple[str, str]]],
) -> None:
    """Flag same-title conflicts that only became visible after an ISRC join.

    This pass does not merge. A unique-looking partner can still be one of
    several recordings that already failed the multiple-candidate guard.
    """
    # Only non-representative titles hidden by an ISRC/manual join can be new
    # evidence. Index them after all representative changes have settled.
    hidden: dict[tuple[str, str], list[Group]] = defaultdict(list)
    for group in groups:
        if len(group.members) < 2:
            continue
        rep = group.rep()
        visible = rep.aliases | rep.roman
        keys = {
            (member.norm_artist, member.norm_title)
            for member in group.members.values()
            if member.norm_artist and member.norm_title and member.norm_title not in visible
        }
        for key in keys:
            hidden[key].append(group)

    for group in groups:
        if len(group.members) != 1:
            continue
        provider, obs = next(iter(group.members.items()))
        if group.tiers.get(provider) == "manual":
            continue
        siblings = []
        for sibling in hidden.get((obs.norm_artist, obs.norm_title), ()):
            if provider in sibling.members:
                continue
            rep = sibling.rep()
            if (obs.aliases | obs.roman) & (rep.aliases | rep.roman):
                continue
            if not _excluded_group(obs, sibling, exclusions):
                siblings.append(sibling)
        reason = _sibling_reason(obs, siblings)
        if siblings and reason is not None:
            pending.append((obs, siblings, reason))


def _classify(
    index: _GroupIndex,
    obs: Obs,
    exclusions: set[tuple[tuple[str, str], tuple[str, str]]],
) -> tuple[str, Group | None, list[Group], str | None]:
    def accept(group: Group):
        # A unique repackage or corroborating third clock is still only evidence
        # for a recording link when the releases differ.
        if _different_release(obs, group) and not index.confirmed(obs, group):
            return "review", None, [group], "duplicate_recording"
        return "merge", group, [], None

    title_groups = [
        group for group in _title_groups(index, obs) if not _excluded_group(obs, group, exclusions)
    ]
    if not title_groups:
        return "new", None, [], None
    kinds = []
    for group in title_groups:
        kind = _group_relation(obs, group, index)
        if index.confirmed(obs, group):
            kind = "match"
        elif kind != "far":
            kind = _group_conflict(obs, group, index=index) or kind
        if len(group.persisted_keys) > len(group.members) and kind in {
            "match",
            "repackage",
            "variant",
        }:
            kind = _third_provider_conflict(index, obs, group) or kind
        # A weaker metadata link must not consume the slot for a later exact ISRC.
        if kind in {"match", "repackage", "variant"} and any(
            (obs.provider, m.isrc) in index.provider_isrcs and m.isrc != obs.isrc
            for m in group.members.values()
        ):
            kind = "reserved"
        # When YTM is already anchored, Spotify arrives before its exact
        # Apple peer. Check both against the anchor before taking its slot.
        if (
            kind in {"match", "repackage", "variant"}
            and obs.provider == "spotify"
            and obs.isrc
            and "ytm" in group.members
        ):
            video = group.members["ytm"]
            for peer in index.provider_isrcs.get(("apple", obs.isrc), ()):
                if kind != "variant" and not _uses_variant(peer, video):
                    continue
                if _excluded_group(peer, group, exclusions):
                    kind = "far"
                    break
                conflict = _group_conflict(peer, group) or _video_pair_conflict(
                    index, video, obs, peer
                )
                if conflict:
                    kind = conflict
                    break
        kinds.append((group, kind))
    plausible = [(g, kind) for g, kind in kinds if kind != "far"]
    variants = [group for group, kind in plausible if kind == "variant"]
    if variants:
        if len(variants) == 1 and all(k in {"variant", "album"} for _, k in plausible):
            # An anchor can reverse the comparison. An edition in a later
            # provider slot still matters when neither credit has an album.
            if (
                obs.inferred_artist
                and not obs.norm_album
                and any(
                    m.inferred_artist
                    and not m.norm_album
                    and not (index.unique_release(obs) and index.unique_release(m))
                    for m in variants[0].members.values()
                )
            ):
                return "review", None, [g for g, _ in plausible], "multiple_candidates"
            return accept(variants[0])
        # Prefer a fully literal release match over a possible alternate spelling.
        if not any(kind == "match" for _, kind in plausible):
            return "review", None, [g for g, _ in plausible], "multiple_candidates"
    if any(kind == "repackage" for _, kind in plausible):
        if len(plausible) == 1:
            group, _ = plausible[0]
            if index.unique_release(obs) and all(
                index.unique_release(m) for m in group.members.values()
            ):
                return accept(group)
            return "review", None, [group], "multiple_candidates"
        kinds = [(g, "album" if k == "repackage" else k) for g, k in kinds]
    matches = [group for group, kind in kinds if kind == "match"]
    contenders = [g for g, kind in kinds if kind in {"match", "album"}]
    if matches and _uncertain_tie(index, obs, contenders):
        return "review", None, contenders, "multiple_candidates"
    if len(matches) > 1:
        preferred = _same_release_copy(index, obs, matches)
        if preferred:
            return accept(preferred)
    if len(matches) == 1:
        return accept(matches[0])
    if len(matches) > 1:
        return "review", None, matches, "multiple_candidates"
    ambiguous = [group for group, kind in kinds if kind in {"reserved", "ambiguous"}]
    if ambiguous:
        return "review", None, ambiguous, "multiple_candidates"
    conflicts = [g for g, kind in kinds if kind in _REVIEW_REASONS]
    if not conflicts:
        return "new", None, [], None
    reasons = {_REVIEW_REASONS[kind] for _, kind in kinds if kind in _REVIEW_REASONS}
    if len(reasons) == 1:
        reason = reasons.pop()
        if len(conflicts) == 1 or reason not in {"album_mismatch", "missing_metadata"}:
            return "review", None, conflicts, reason
    return "review", None, conflicts, "multiple_candidates"


def _finalize_reviews(
    index: _GroupIndex,
    groups: list[Group],
    by_key: dict[tuple[str, str], Group],
    pending: list[tuple[Obs, list[Group], str]],
    exclusions: set[tuple[tuple[str, str], tuple[str, str]]],
) -> list[dict[str, Any]]:
    live = set(id(group) for group in groups)
    reviews: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_pairs: set[tuple[str, frozenset[tuple[str, str]]]] = set()
    for obs, candidates, reason in pending:
        source = by_key.get(obs.key)
        if source is None:
            continue
        if source.tiers.get(obs.provider) == "manual":
            continue
        targets: list[tuple[Group, Obs]] = []
        for group in candidates:
            if id(group) not in live or group is source:
                continue
            # One active catalog id per provider. A group that already holds any
            # provider on the source recording cannot accept this merge.
            if source.members.keys() & group.members.keys():
                continue
            for provider, member in group.members.items():
                if provider == obs.provider:
                    continue
                if pair_excluded(
                    exclusions,
                    obs.provider,
                    obs.catalog_id,
                    member.provider,
                    member.catalog_id,
                ):
                    continue
                targets.append((group, member))
        if not targets:
            continue
        targets.sort(key=lambda item: (_RANK.get(item[1].provider, 9), item[1].catalog_id))
        if reason == "multiple_candidates":
            targets.sort(key=lambda item: (
                COVER_RANK[index.tracklist(obs, item[0])], COVER_RANK[index.cover(obs, item[0])]
            ))
        target_provider = targets[0][1].provider
        pair = (
            reason,
            frozenset(
                [
                    (obs.provider, obs.catalog_id),
                    *[(member.provider, member.catalog_id) for _, member in targets],
                ]
            ),
        )
        if pair in seen_pairs:
            continue
        review_id = _review_id(obs, reason, target_provider)
        if review_id in seen:
            continue
        seen.add(review_id)
        seen_pairs.add(pair)
        reviews.append(
            {
                "review_id": review_id,
                "source_provider": obs.provider,
                "target_provider": target_provider,
                "canonical_id": source.canonical_id,
                "reason": reason,
                "source_track": _public_track(obs, source.canonical_id),
                "candidates": [
                    _public_track(member, group.canonical_id) for group, member in targets[:20]
                ],
            }
        )
    return reviews


def _incomplete_scope_catalogs(
    conn: sqlite3.Connection,
    dumps: dict[str, ProviderDump],
) -> set[tuple[str, str]]:
    """Retain bindings for last-good observations while a scope is incomplete."""
    kept: set[tuple[str, str]] = set()
    for provider, dump in dumps.items():
        scopes = []
        if provider == "apple":
            if not dump.favorites_complete:
                scopes.append("likes")
            if not dump.library_complete:
                scopes.append("apple_library")
        for playlist in dump.playlists:
            if not playlist.tracks_complete:
                playlist_id = _playlist_id_for(conn, playlist)
                if playlist_id:
                    scopes.append(f"playlist:{playlist_id}")
        for scope in scopes:
            row = conn.execute(
                "SELECT snapshot_json FROM sync_snapshots WHERE provider = ? AND scope = ?",
                (provider, scope),
            ).fetchone()
            if row is None:
                continue
            try:
                payload = json.loads(row["snapshot_json"])
            except json.JSONDecodeError:
                continue
            items = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                catalog_id = item.get("catalog_id")
                if isinstance(catalog_id, str) and catalog_id:
                    kept.add((provider, catalog_id))
    return kept


def _personal_upload(obs: Obs) -> bool:
    return obs.provider in {"apple", "ytm"} and obs.raw.get("source_type") == "upload"


def _persisted_source_type(
    group: Group, *, existing: str | None = None, catalog_identity: bool = False
) -> str:
    """Catalog wins over upload, including a library binding on a catalog recording."""
    if existing == "catalog" or catalog_identity:
        return "catalog"
    members = list(group.members.values())
    if members and all(_personal_upload(member) for member in members):
        return "upload"
    return "catalog"


def _upload_groups(
    uploads: list[Obs],
    anchors: dict[tuple[str, str], tuple[str, str]],
    slots: ProviderSlots,
    taken: set[str],
    exclusions: set[Pair],
) -> list[Group]:
    """Pair personal Apple library songs with YouTube uploads. Never touch Spotify."""
    if not uploads:
        return []
    apple = []
    ytm = []
    for obs in uploads:
        record = {
            "obs": obs,
            "id": obs.catalog_id,
            "artist": obs.artist,
            "title": obs.title,
            "album": obs.album,
            "duration_ms": obs.duration_ms,
        }
        if obs.provider == "apple" and valid_library_song_id(obs.catalog_id):
            apple.append(record)
        elif obs.provider == "ytm":
            ytm.append(record)
    used: set[int] = set()
    groups: list[Group] = []
    for song, video in strict_upload_pairs(apple, ytm):
        left = song["obs"]
        right = video["obs"]
        if pair_excluded(exclusions, *left.key, *right.key):
            continue
        canonical_id = _shared_upload_canonical(left, right, anchors, slots, taken)
        if canonical_id is None:
            continue
        used.add(id(left))
        used.add(id(right))
        taken.add(canonical_id)
        group = Group(canonical_id=canonical_id)
        _attach(group, left, "strict_meta")
        _attach(group, right, "strict_meta")
        groups.append(group)
    anchored_groups: dict[str, Group] = {}
    for obs in uploads:
        if id(obs) in used:
            continue
        # A partial read can omit the album or duration. Keep previously
        # paired identities together without relaxing the test for new pairs.
        owner = anchors.get(obs.key)
        if owner and owner[0] in anchored_groups:
            _attach(anchored_groups[owner[0]], obs, owner[1])
            continue
        canonical_id = _solo_upload_canonical(obs, anchors, slots, taken)
        taken.add(canonical_id)
        group = Group(canonical_id=canonical_id)
        _attach(group, obs, owner[1] if owner else "unmatched")
        if owner:
            anchored_groups[canonical_id] = group
        groups.append(group)
    return groups


def _solo_upload_canonical(obs: Obs, anchors, slots: ProviderSlots, taken: set[str]) -> str:
    anchored = anchors.get(obs.key)
    if anchored and anchored[0] not in taken:
        slot = slots.get(anchored[0], {})
        if slot.get(obs.provider, obs.catalog_id) == obs.catalog_id:
            return anchored[0]
    salt = 0
    canonical_id = _track_id(obs)
    while canonical_id in taken or (
        canonical_id in slots
        and slots[canonical_id].get(obs.provider, obs.catalog_id) != obs.catalog_id
    ):
        salt += 1
        canonical_id = _track_id(obs, salt=salt)
        if salt > 20:
            break
    return canonical_id


def _shared_upload_canonical(
    apple: Obs, ytm: Obs, anchors, slots: ProviderSlots, taken: set[str]
) -> str | None:
    apple_id = anchors.get(apple.key, (None,))[0]
    ytm_id = anchors.get(ytm.key, (None,))[0]
    if apple_id and ytm_id and apple_id != ytm_id:
        return None
    canonical_id = apple_id or ytm_id
    if canonical_id is None or canonical_id in taken:
        canonical_id = _solo_upload_canonical(apple, {}, slots, taken)
        if slots.get(canonical_id, {}).get("ytm", ytm.catalog_id) != ytm.catalog_id:
            return None
        return canonical_id
    slot = slots.get(canonical_id, {})
    if slot.get("apple", apple.catalog_id) != apple.catalog_id:
        return None
    if slot.get("ytm", ytm.catalog_id) != ytm.catalog_id:
        return None
    return canonical_id


def _replace_tracks(
    conn: sqlite3.Connection,
    groups: list[Group],
    providers: set[str],
    preserved_catalogs: set[tuple[str, str]] | None = None,
) -> None:
    seen: set[tuple[str, str]] = set(preserved_catalogs or ())
    now = utcnow()
    existing_source = {
        row["canonical_id"]: row["source_type"]
        for row in conn.execute("SELECT canonical_id, source_type FROM tracks")
    }
    catalog_identities = catalog_identity_owners(conn)
    for group in groups:
        rep = group.rep()
        isrc = next((member.isrc for member in _ordered(group) if member.isrc), None)
        if any(alias.isrc and alias.isrc != isrc for alias in group.alias_evidence):
            isrc = None
        duration = rep.duration_ms
        if duration is None:
            duration = next(
                (member.duration_ms for member in _ordered(group) if member.duration_ms), None
            )
        source_type = _persisted_source_type(
            group,
            existing=existing_source.get(group.canonical_id),
            catalog_identity=group.canonical_id in catalog_identities,
        )
        conn.execute(
            """
            INSERT INTO tracks (
                canonical_id, isrc, norm_artist, norm_title, norm_album,
                display_artist, display_title, display_album, duration_ms,
                source_type, artwork_url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical_id) DO UPDATE SET
                isrc = COALESCE(excluded.isrc, tracks.isrc),
                norm_artist = excluded.norm_artist,
                norm_title = excluded.norm_title,
                norm_album = excluded.norm_album,
                display_artist = excluded.display_artist,
                display_title = excluded.display_title,
                display_album = excluded.display_album,
                duration_ms = excluded.duration_ms,
                source_type = CASE
                    WHEN tracks.source_type = 'catalog' OR excluded.source_type = 'catalog'
                    THEN 'catalog'
                    ELSE excluded.source_type
                END,
                artwork_url = COALESCE(excluded.artwork_url, tracks.artwork_url),
                updated_at = excluded.updated_at
            """,
            (
                group.canonical_id,
                isrc,
                rep.norm_artist,
                rep.norm_title,
                rep.norm_album,
                rep.artist,
                rep.title,
                rep.album,
                duration,
                source_type,
                _artwork_for(group),
                now,
            ),
        )
    manual_slots = {
        (row["canonical_id"], row["provider"])
        for row in conn.execute(
            "SELECT canonical_id, provider FROM track_provider_map WHERE match_tier = 'manual'"
        )
    }
    for batch in batched(groups, _IN_CHUNK):
        _replace_map_batch(conn, batch, manual_slots, seen, now)
    for provider in providers:
        rows = conn.execute(
            f"""
            SELECT id, catalog_id, match_tier, library_item_id, status, raw_json
            FROM track_provider_map m
            WHERE provider = ? AND NOT {_APPLE_FILE_SLOT}
            """,
            (provider,),
        ).fetchall()
        for row in rows:
            if row["match_tier"] == "manual" or row["status"] == "needs_review":
                continue
            catalog_id = row["catalog_id"] or ""
            if (provider, catalog_id) in seen:
                continue
            if _is_catalog_lookup_row(row):
                continue
            conn.execute("DELETE FROM track_provider_map WHERE id = ?", (row["id"],))


def _replace_map_batch(
    conn: sqlite3.Connection,
    groups: tuple[Group, ...],
    manual_slots: set[tuple[str, str]],
    seen: set[tuple[str, str]],
    now: str,
) -> None:
    updates = []
    inserts = []
    catalogs: dict[str, list[str]] = defaultdict(list)
    canonicals: dict[str, list[str]] = defaultdict(list)
    for group in groups:
        for obs in _ordered(group):
            seen.add(obs.key)
            cid = group.canonical_id
            tier = group.tiers.get(obs.provider, "unmatched")
            document = _retained_library_document(conn, obs, cid) or _public_track(obs, cid)
            if obs.split_veto_owner == cid:
                document["catalog_hold"] = _APPLE_ORIGIN_SPLIT_VETO
            payload = json.dumps(document, sort_keys=True)
            if tier == "manual":
                updates.append((obs.library_item_id, payload, now, obs.provider, obs.catalog_id))
            elif (cid, obs.provider) not in manual_slots:
                catalogs[obs.provider].append(obs.catalog_id)
                canonicals[obs.provider].append(cid)
                inserts.append(
                    (
                        cid,
                        obs.provider,
                        obs.catalog_id,
                        obs.library_item_id,
                        tier,
                        _CONFIDENCE.get(tier),
                        payload,
                        now,
                    )
                )

    # A group has one slot per provider and observations have unique catalog
    # keys. Clear both old owners before inserting the new assignments in order.
    for column, by_provider in (("catalog_id", catalogs), ("canonical_id", canonicals)):
        for provider, values in by_provider.items():
            marks = ",".join("?" for _ in values)
            conn.execute(
                f"DELETE FROM track_provider_map WHERE provider = ? AND {column} IN ({marks}) "
                "AND match_tier != 'manual' AND status != 'needs_review'",
                (provider, *values),
            )
    conn.executemany(
        """
        UPDATE track_provider_map
        SET library_item_id = ?, status = 'active', raw_json = ?, updated_at = ?
        WHERE provider = ? AND catalog_id = ? AND match_tier = 'manual' AND status = 'active'
        """,
        updates,
    )
    conn.executemany(
        """
        INSERT INTO track_provider_map (
            canonical_id, provider, catalog_id, library_item_id, match_tier,
            match_confidence, status, raw_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        inserts,
    )


def _replace_likes(
    conn: sqlite3.Connection,
    groups: list[Group],
    likes: dict[str, set[str]],
) -> None:
    desired: set[str] = set()
    for canonical_ids in likes.values():
        desired.update(canonical_ids)
    now = utcnow()
    added_at = _liked_at(groups)
    conn.executemany(
        """
        INSERT INTO likes (canonical_id, is_liked, liked_at, updated_at, deleted_at)
        VALUES (?, 1, ?, ?, NULL)
        ON CONFLICT(canonical_id) DO UPDATE SET
            is_liked = 1,
            liked_at = COALESCE(likes.liked_at, excluded.liked_at),
            updated_at = excluded.updated_at,
            deleted_at = NULL
        """,
        ((cid, added_at.get(cid), now) for cid in sorted(desired)),
    )
    touched = [group.canonical_id for group in groups]
    # A playlist occurrence can touch a held video's owner without establishing an unlike.
    protected = desired | held_ytm_like_owners(conn)
    stale = [canonical_id for canonical_id in touched if canonical_id not in protected]
    for batch in _chunks(stale, _IN_CHUNK):
        marks = ",".join("?" for _ in batch)
        conn.execute(
            f"""
            UPDATE likes
            SET is_liked = 0, deleted_at = ?, updated_at = ?
            WHERE deleted_at IS NULL AND canonical_id IN ({marks})
            """,
            (now, now, *batch),
        )


def _has_shared_playlist_history(conn: sqlite3.Connection, pid: str) -> bool:
    """Only the original per-provider audit occurrences and snapshots can be split safely."""
    shared = conn.execute(
        """
        SELECT 1 FROM sync_snapshots s WHERE scope='live:playlist:' || :pid OR (
            scope='playlist:' || :pid AND NOT EXISTS (
                SELECT 1 FROM playlist_provider_map p
                WHERE p.playlist_id=:pid AND p.provider=s.provider))
        UNION ALL SELECT 1 FROM pending_playlist_writes WHERE scope='playlist:' || :pid
        UNION ALL SELECT 1 FROM playlist_items i
        LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
        LEFT JOIN playlist_provider_map p ON p.playlist_id=i.playlist_id
            AND p.provider=json_extract(i.provider_item_meta_json, '$.provider')
        WHERE i.playlist_id=:pid AND (
            instr(json_extract(i.provider_item_meta_json, '$.catalog_id'),
                  p.provider_playlist_id || ':') IS NOT 1
            OR EXISTS (SELECT 1 FROM json_each(i.provider_item_meta_json)
                       WHERE key NOT IN ('provider','catalog_id'))
            OR (m.id IS NULL AND i.deleted_at IS NULL)
            OR (m.id IS NOT NULL AND (
                m.provider IS NOT json_extract(i.provider_item_meta_json, '$.provider')
                OR m.provider_item_id IS NOT json_extract(i.provider_item_meta_json,
                                                           '$.catalog_id'))))
        LIMIT 1
        """,
        {"pid": pid},
    ).fetchone()
    return shared is not None


def _mixed_playlist_ownership(
    links: list[sqlite3.Row],
    dumps: dict[str, ProviderDump],
) -> dict[str, dict[tuple[str, str], bool]]:
    observed = {
        (p.provider, p.provider_playlist_id): p for dump in dumps.values() for p in dump.playlists
    }
    copies = defaultdict(dict)
    for row in links:
        key = row["provider"], row["provider_playlist_id"]
        playlist = observed.get(key)
        owner = playlist.is_owner if playlist else row["is_owner"]
        collab = playlist.is_collaborative if playlist else row["is_collaborative"]
        copies[row["playlist_id"]][key] = established_owner(key[0], owner, collab)
    return {
        pid: members for pid, members in copies.items()
        if any(members.values()) and not all(members.values())
    }


def _split_mixed_ownership(
    conn: sqlite3.Connection,
    links: list[sqlite3.Row],
    dumps: dict[str, ProviderDump],
    existing: dict[tuple[str, str], str],
) -> set[str]:
    """Separate followed copies before name pairing, keeping the owner's ID and settings."""
    held = set()
    for pid, members in _mixed_playlist_ownership(links, dumps).items():
        # Older audits could let the followed member overwrite the unlocked default.
        # Restore it even if only the followed provider participated in this audit.
        conn.execute(
            "UPDATE playlists SET sync_mode='two_way' WHERE playlist_id=? AND sync_mode_locked=0",
            (pid,),
        )
        if _has_shared_playlist_history(conn, pid):
            held.add(pid)
            continue
        for key, owned in members.items():
            if owned:
                continue
            # The original ID may itself be the digest of the now-followed copy.
            # Allocate once and anchor subsequent audits to its persistent provider map.
            separate = "pl_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO playlists(playlist_id,name,description,sync_mode) "
                "SELECT ?,name,description,'ignored' FROM playlists WHERE playlist_id=?",
                (separate, pid),
            )
            conn.execute(
                "UPDATE playlist_provider_map SET playlist_id=? WHERE provider=? "
                "AND provider_playlist_id=?",
                (separate, *key),
            )
            conn.execute(
                "UPDATE playlist_items SET playlist_id=? WHERE playlist_id=? "
                "AND json_extract(provider_item_meta_json,'$.provider')=?",
                (separate, pid, key[0]),
            )
            conn.execute(
                "UPDATE sync_snapshots SET scope=? WHERE scope=? AND provider=?",
                ("playlist:" + separate, "playlist:" + pid, key[0]),
            )
            existing[key] = separate
    return held


def _replace_playlists(
    conn: sqlite3.Connection,
    dumps: dict[str, ProviderDump],
    index: dict[tuple[str, str], str],
    apple_pairings: dict[str, str] | None,
    ytm_receipts: dict,
) -> set[str]:
    links = conn.execute("SELECT * FROM playlist_provider_map").fetchall()
    existing = {(row["provider"], row["provider_playlist_id"]): row["playlist_id"] for row in links}
    if apple_pairings is not None and apple_pairings != {
        remote: pid for (provider, remote), pid in existing.items() if provider == "apple"
    }:
        raise ValueError("Apple playlist pairing changed during the audit.")
    # A one-way mirror is an explicit set of remote IDs. Refresh the observed
    # ownership flags, but never split, name-pair or detach these copies.
    mirrors = {
        row[0]
        for row in conn.execute("SELECT playlist_id FROM playlists WHERE sync_mode='from_ytm'")
    }
    ordinary = [row for row in links if row["playlist_id"] not in mirrors]
    held = _split_mixed_ownership(conn, ordinary, dumps, existing)
    # A mirror can have shared occurrences or an unconfirmed first write
    # before any live checkpoint exists. Keep those bindings for reconciliation.
    protected_items = held | {pid for pid in mirrors if _has_shared_playlist_history(conn, pid)}
    planned = _plan_playlists(dumps, existing, held, mirrors)
    linked_ids = set(existing.values()) | mirrors
    seen: set[tuple[str, str]] = set()
    now = utcnow()
    for plan in planned:
        # After a split, a returning playlist's digest can still identify the other
        # canonical. A derived ID alone cannot reclaim that canonical or its history.
        if plan["playlist_id"] in linked_ids and not _existing_ids(plan["members"], existing):
            plan["playlist_id"] = "pl_" + uuid.uuid4().hex
        # A mirror takes its name only from YouTube. An ordinary playlist on
        # a history hold still takes its name only from an owned copy.
        conn.execute(
            """
            INSERT INTO playlists (
                playlist_id, name, description, sync_mode, updated_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, NULL)
            ON CONFLICT(playlist_id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                sync_mode = CASE
                    WHEN playlists.sync_mode_locked = 1 THEN playlists.sync_mode
                    ELSE excluded.sync_mode
                END,
                updated_at = excluded.updated_at,
                deleted_at = NULL
            WHERE NOT (excluded.sync_mode = 'ignored' AND ?)
              AND (playlists.sync_mode != 'from_ytm'
                   OR (playlists.deleted_at IS NULL AND ? = 'ytm'))
            """,
            (
                plan["playlist_id"],
                plan["name"],
                plan["description"],
                plan["sync_mode"],
                now,
                plan["playlist_id"] in held,
                plan["members"][0].provider,
            ),
        )
        for playlist in plan["members"]:
            seen.add((playlist.provider, playlist.provider_playlist_id))
            _upsert_playlist_map(conn, plan["playlist_id"], playlist, now)
            if plan["playlist_id"] in mirrors and not playlist.tracks_complete:
                mark_snapshot_incomplete(conn, playlist.provider, "playlist:" + plan["playlist_id"])
            if (
                plan["playlist_id"] not in protected_items
                and not conn.execute(
                    "SELECT 1 FROM playlist_items WHERE playlist_id=? "
                    "AND json_extract(provider_item_meta_json, '$.live')=1 "
                    "UNION ALL SELECT 1 FROM sync_snapshots WHERE scope=? LIMIT 1",
                    (plan["playlist_id"], "live:playlist:" + plan["playlist_id"]),
                ).fetchone()
            ):
                _refresh_items(conn, plan["playlist_id"], playlist, index, now, ytm_receipts)
    for provider in dumps:
        rows = conn.execute(
            """
            SELECT id, playlist_id, provider_playlist_id, is_owner, is_collaborative
            FROM playlist_provider_map
            WHERE provider = ?
            """,
            (provider,),
        ).fetchall()
        for row in rows:
            if row["playlist_id"] in held or (provider, row["provider_playlist_id"]) in seen:
                continue
            if row["playlist_id"] in mirrors:
                mark_snapshot_incomplete(conn, provider, "playlist:" + row["playlist_id"])
                continue
            remaining = conn.execute(
                "SELECT 1 FROM playlist_provider_map WHERE playlist_id = ? AND id != ?",
                (row["playlist_id"], row["id"]),
            ).fetchone()
            # A detached followed copy can have a new canonical ID and still own
            # unique occurrence bindings. Keep its identity on the tombstone so
            # the same remote ID can return without duplicating those occurrences.
            if remaining or established_owner(provider, row["is_owner"], row["is_collaborative"]):
                conn.execute("DELETE FROM playlist_provider_map WHERE id = ?", (row["id"],))
            if remaining is None:
                conn.execute(
                    """
                    UPDATE playlists
                    SET deleted_at = ?, updated_at = ?
                    WHERE playlist_id = ? AND deleted_at IS NULL
                    """,
                    (now, now, row["playlist_id"]),
                )
    return held


def _refresh_items(
    conn: sqlite3.Connection,
    playlist_id: str,
    playlist: RemotePlaylist,
    index: dict[tuple[str, str], str],
    now: str,
    ytm_receipts: dict,
) -> None:
    if not playlist.tracks_complete:
        return
    desired: list[tuple[str, int, str, str | None]] = []
    seen_ids: set[str] = set()
    for position, track in enumerate(playlist.tracks):
        canonical_id = index.get((playlist.provider, track.catalog_id))
        if not canonical_id:
            continue
        item_id = _occurrence_id(playlist, position, track)
        if item_id in seen_ids:
            item_id = f"{item_id}#{position}"
        seen_ids.add(item_id)
        desired.append((item_id, position, canonical_id, track.added_at))
    if playlist.provider == "ytm":
        from music_brain.ingest.ytm_receipts import refresh_owners

        receipts = ytm_receipts.get((playlist_id, playlist.provider_playlist_id), {})
        desired = refresh_owners(conn, playlist_id, playlist, receipts, desired)
        if desired is None:
            return
    rows = conn.execute(
        """
        SELECT pi.id, pi.position, pi.canonical_id, pip.provider, pip.provider_item_id
        FROM playlist_items AS pi
        JOIN playlist_item_provider_map AS pip ON pip.playlist_item_id = pi.id
        WHERE pi.playlist_id = ? AND pi.deleted_at IS NULL AND pip.provider = ?
        ORDER BY pi.position, pip.provider_item_id
        """,
        (playlist_id, playlist.provider),
    ).fetchall()
    current = tuple((row["provider_item_id"], row["position"], row["canonical_id"]) for row in rows)
    wanted = tuple(
        (item_id, position, canonical_id) for item_id, position, canonical_id, _added in desired
    )
    if current == wanted:
        return
    existing = {str(row["provider_item_id"]): row for row in rows}
    desired_ids = {item_id for item_id, _position, _canonical, _added in desired}
    for item_id, row in existing.items():
        if item_id in desired_ids:
            continue
        conn.execute(
            """
            DELETE FROM playlist_item_provider_map
            WHERE playlist_item_id = ? AND provider = ?
            """,
            (row["id"], playlist.provider),
        )
        conn.execute(
            """
            UPDATE playlist_items
            SET deleted_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, row["id"]),
        )
    for item_id, position, canonical_id, added_at in desired:
        row = existing.get(item_id)
        if row is not None:
            conn.execute(
                """
                UPDATE playlist_items
                SET canonical_id = ?, position = ?, added_at = ?, updated_at = ?, deleted_at = NULL
                WHERE id = ?
                """,
                (canonical_id, position, added_at, now, row["id"]),
            )
            continue
        _insert_playlist_item(
            conn, playlist_id, playlist.provider, item_id, position, canonical_id, added_at, now
        )


def _occurrence_id(playlist: RemotePlaylist, position: int, track: RemoteTrack) -> str:
    """Provider occurrence id scoped to ``provider_playlist_id``.

    Uses ``library_item_id`` (YTM ``setVideoId`` / Apple ``i.xxxx``) when
    present so reorders keep their mapping identity, while scoping by
    ``provider_playlist_id`` prevents collisions when two playlists share an id.
    """
    if track.library_item_id:
        return f"{playlist.provider_playlist_id}:{track.library_item_id}"
    return f"{playlist.provider_playlist_id}:{position}:{track.catalog_id}"


def _insert_playlist_item(
    conn: sqlite3.Connection,
    playlist_id: str,
    provider: str,
    item_id: str,
    position: int,
    canonical_id: str,
    added_at: str | None,
    now: str,
) -> None:
    cursor = conn.execute(
        """
        INSERT INTO playlist_items (
            playlist_id, canonical_id, position, added_at, updated_at, provider_item_meta_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            playlist_id,
            canonical_id,
            position,
            added_at,
            now,
            json.dumps({"provider": provider, "catalog_id": item_id}, sort_keys=True),
        ),
    )
    conn.execute(
        """
        INSERT INTO playlist_item_provider_map (
            playlist_item_id, provider, provider_item_id, updated_at
        ) VALUES (?, ?, ?, ?)
        """,
        (int(cursor.lastrowid), provider, item_id, now),
    )


def _is_catalog_lookup_row(row: sqlite3.Row) -> bool:
    """Catalog lookup rows are not library observations and must survive a later audit."""
    if row["library_item_id"] is not None:
        return False
    if row["status"] in {"unavailable", "needs_review"}:
        return True
    if row["status"] != "active":
        return False
    raw = row["raw_json"]
    if not isinstance(raw, str) or not raw:
        return False
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("origin") == "catalog_lookup"


def _review_recordings(source: dict, candidates: list[dict]) -> frozenset[tuple[str, str]]:
    return frozenset((t["provider"], t["catalog_id"]) for t in (source, *candidates))


def _refresh_anchored_reviews(
    conn: sqlite3.Connection,
    pending: list[sqlite3.Row],
    reviews: list[dict[str, Any]],
    anchors: dict[tuple[str, str], tuple[str, str]],
    exclusions: set[Pair],
    observations: list[Obs],
    absent: dict[tuple[str, str], RemoteTrack],
    incomplete: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Retain actionable choices the matcher skipped after an ownership checkpoint."""
    generated = {
        (r["source_provider"], r["source_track"]["catalog_id"], r["target_provider"]): r
        for r in reviews if r["reason"] != "duplicate_recording"
    }
    saved = []
    for row in pending:
        try:
            source = json.loads(row["source_track_json"])
            candidates = json.loads(row["candidates_json"])
        except (TypeError, ValueError):
            continue
        if (
            not isinstance(source, dict)
            or source.get("origin") == "catalog_lookup"
            or not isinstance(source.get("catalog_id"), str)
            or not isinstance(candidates, list)
        ):
            continue
        key = row["source_provider"], source["catalog_id"]
        # A partial read can miss either side even before the first live
        # checkpoint. The active-owner check below distinguishes a retained
        # mapping from one actually removed by a complete read.
        partial = bool(incomplete) and (
            key in incomplete
            or any(
                isinstance(c, dict)
                and isinstance(c.get("provider"), str)
                and isinstance(c.get("catalog_id"), str)
                and (c["provider"], c["catalog_id"]) in incomplete
                for c in candidates
            )
        )
        fresh = generated.get((*key, row["target_provider"]))
        if fresh:
            if fresh["canonical_id"] == row["canonical_id"]:
                fresh["review_id"] = row["review_id"]
            # An anchored source skips ordinary ranking. Its one literal
            # title suggestion cannot replace a wider saved choice. Validate
            # those candidates first and use the suggestion as a fallback.
            if (key not in anchors and not partial) or not candidates:
                continue
        # The resolver can intentionally prune the last ranked choice while
        # leaving a different researched recording for an open provider slot.
        manual_source = anchors.get(key) == (row["canonical_id"], "manual")
        research_only = (not candidates or manual_source) and bool(row["research_json"])
        # A prior merge can occupy the source provider on a ranked target.
        # Keep that explicit alias choice through subsequent full audits.
        anchored_target = any(
            isinstance(c, dict)
            and isinstance(c.get("provider"), str)
            and isinstance(c.get("catalog_id"), str)
            and (c["provider"], c["catalog_id"]) in anchors
            for c in candidates
        )
        if key not in anchors and not (partial or research_only or anchored_target):
            continue
        saved.append(
            {
                "review_id": row["review_id"],
                "reason": row["reason"],
                "source_provider": key[0],
                "target_provider": row["target_provider"],
                "canonical_id": row["canonical_id"],
                "source_track": {**source, "provider": key[0], "canonical_id": row["canonical_id"]},
                "candidates": candidates,
                "research_only": research_only,
                "manual_source": manual_source,
            }
        )

    if not saved and (not anchors or not reviews) and not any(
        r["reason"] == "duplicate_recording" for r in reviews
    ):
        return reviews

    # A partial dump can omit an active owner or one of its manual bindings.
    # Read only the involved groups, after _replace_tracks. These identities
    # constrain reviews without contributing likes or playlist occurrences.
    choices = [*saved, *reviews]
    ids = {r["canonical_id"] for r in choices}
    ids.update(
        c["canonical_id"]
        for r in choices
        for c in r["candidates"]
        if isinstance(c, dict) and isinstance(c.get("canonical_id"), str)
    )
    observed = {obs.key: obs for obs in observations}
    active = defaultdict(set)
    ratings = defaultdict(list)
    for cid, provider, catalog in conn.execute(
        """
        SELECT canonical_id, provider, catalog_id FROM track_provider_bindings
        WHERE canonical_id IN (SELECT value FROM json_each(?))
          AND status='active' AND catalog_id != ''
        """,
        (json.dumps(list(ids)),),
    ):
        active[cid].add((provider, catalog))
        key = provider, catalog
        obs = observed.get(key)
        if obs and (obs.explicit is not None or obs.content_rating):
            ratings[cid].append(obs.recording())
        elif key in absent:
            ratings[cid].append(absent[key])

    def rating_conflict(left: str, right: str) -> bool:
        return any(
            recording_conflict(a, b) == "explicitness"
            for a in ratings[left]
            for b in ratings[right]
        )

    reasons = {_review_recordings(r["source_track"], r["candidates"]): r["reason"] for r in reviews}
    kept = []
    for review in choices:
        cid = review["canonical_id"]
        key = review["source_provider"], review["source_track"]["catalog_id"]
        source = active[cid]
        if key not in source:
            continue
        # A manual link can carry an unrelated pending choice after a merge.
        # Refresh that saved choice without generating new ones for manual links.
        # Release comparisons retain both owners. Manual assignments and occupied
        # slots only preclude an ordinary join, not a link between releases.
        release = review["reason"] == "duplicate_recording"
        if not release and anchors.get(key) == (cid, "manual") and not review.get("manual_source"):
            continue
        current = []
        for item in review["candidates"]:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("provider", "catalog_id")
            ):
                continue
            other = item["provider"], item["catalog_id"]
            if not isinstance(item.get("canonical_id"), str):
                if review.get("manual_source") and not any(
                    pair_excluded(exclusions, *a, *other) for a in source
                ):
                    current.append(item)
                continue
            target = active[item["canonical_id"]]
            if (
                other not in target
                or cid == item["canonical_id"]
                or any(pair_excluded(exclusions, *a, *b) for a in source for b in target)
            ):
                continue
            if obs := observed.get(other):
                item = _public_track(obs, item["canonical_id"])
            current.append(item)
        if not release and any(p == review["target_provider"] for p, _ in source):
            continue
        if not (current or review.get("research_only")):
            continue
        if obs := observed.get(key):
            review["source_track"] = _public_track(obs, cid)
        review["candidates"] = current
        identity = _review_recordings(review["source_track"], current)
        review["reason"] = reasons.get(identity, review["reason"])
        if current and all(
            isinstance(target_id := c.get("canonical_id"), str) and rating_conflict(cid, target_id)
            for c in current
        ):
            review["reason"] = "explicitness"
        elif review["reason"] == "explicitness" and current and key in observed:
            # Both owners may be pinned, so no newly ranked comparison is
            # available when a past rating disagreement is corrected.
            peer = observed.get((current[0]["provider"], current[0]["catalog_id"]))
            if len({c.get("canonical_id") for c in current}) > 1:
                review["reason"] = "multiple_candidates"
            elif peer:
                review["reason"] = _REVIEW_REASONS.get(
                    _compare(observed[key], peer), "missing_metadata"
                )
        kept.append(review)
    return kept


def _replace_reviews(
    conn: sqlite3.Connection,
    reviews: list[dict[str, Any]],
    anchors: dict[tuple[str, str], tuple[str, str]],
    exclusions: set[Pair],
    observations: list[Obs],
    absent: dict[tuple[str, str], RemoteTrack],
    incomplete: set[tuple[str, str]],
) -> None:
    pending = []
    research = {}
    covered = set()
    for row in conn.execute("SELECT * FROM review_queue"):
        if row["research_json"] is not None:
            research[row["review_id"]] = row["research_json"]
        if row["status"] == "pending" and not _preserve_catalog_review(conn, row):
            pending.append(row)
            continue
        if _is_auto_slot_filled(row):
            continue
        # A new reason or direction can change the ID of an existing decision.
        # A pending catalog lookup also has its own lifecycle outside this audit.
        try:
            source = json.loads(row["source_track_json"])
            covered.update(
                _review_recordings(source, [c]) for c in json.loads(row["candidates_json"])
            )
        except (ValueError, KeyError, TypeError):
            continue
    reviews = _refresh_anchored_reviews(
        conn, pending, reviews, anchors, exclusions, observations, absent, incomplete
    )
    conn.executemany(
        "DELETE FROM review_queue WHERE review_id = ?", ((r["review_id"],) for r in pending)
    )
    offered = set()
    now = utcnow()
    for review in reviews:
        # A single saved choice can cover several reversed comparisons. Keep
        # the original direction and research, pruning only the duplicate pairs.
        current = {}
        for candidate in review["candidates"]:
            pair = _review_recordings(review["source_track"], [candidate])
            # Another member of the same recording can represent a reversed
            # comparison. Its catalog ID differs, but the merge is identical.
            merge = frozenset((review["canonical_id"], candidate.get("canonical_id")))
            if pair not in covered and merge not in offered:
                current[pair] = candidate
        if review["candidates"] and not any(
            c["provider"] == review["target_provider"] for c in current.values()
        ):
            continue
        existing = conn.execute(
            "SELECT status, resolution_json FROM review_queue WHERE review_id = ?",
            (review["review_id"],),
        ).fetchone()
        if existing is not None:
            if _is_auto_slot_filled(existing):
                conn.execute(
                    "DELETE FROM review_queue WHERE review_id = ?",
                    (review["review_id"],),
                )
            else:
                continue
        covered.update(current)
        offered.update(
            frozenset((review["canonical_id"], c["canonical_id"]))
            for c in current.values() if c.get("canonical_id")
        )
        conn.execute(
            """
            INSERT INTO review_queue (
                review_id, source_provider, target_provider, canonical_id,
                source_track_json, candidates_json, reason, status, created_at, research_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                review["review_id"],
                review["source_provider"],
                review["target_provider"],
                review["canonical_id"],
                json.dumps(review["source_track"], sort_keys=True),
                json.dumps(list(current.values()), sort_keys=True),
                review["reason"],
                now,
                research.get(review["review_id"]),
            ),
        )


def _is_auto_slot_filled(row: sqlite3.Row) -> bool:
    raw = row["resolution_json"]
    if not isinstance(raw, str) or not raw:
        return False
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(payload, dict)
        and payload.get("action") == "slot_filled"
        and bool(payload.get("auto"))
    )


def _preserve_catalog_review(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Audit findings are explicit decisions, independent of the lookup lifecycle."""
    if row["reason"] in AUDIT_REASONS:
        return True
    try:
        source = json.loads(row["source_track_json"]) if row["source_track_json"] else None
    except json.JSONDecodeError:
        source = None
    canonical = row["canonical_id"]
    provider = row["target_provider"]
    is_catalog_origin = isinstance(source, dict) and source.get("origin") == "catalog_lookup"
    if not is_catalog_origin:
        if not isinstance(canonical, str) or not canonical or not isinstance(provider, str):
            return False
        legacy = conn.execute(
            """
            SELECT 1 FROM track_provider_map
            WHERE canonical_id = ? AND provider = ?
              AND status = 'needs_review'
            """,
            (canonical, provider),
        ).fetchone()
        if legacy is None:
            return False
    if not isinstance(canonical, str) or not canonical or not isinstance(provider, str):
        return True
    mapped = conn.execute(
        """
        SELECT library_item_id, raw_json
        FROM track_provider_map
        WHERE canonical_id = ? AND provider = ? AND status = 'active'
        """,
        (canonical, provider),
    ).fetchone()
    if mapped is None:
        return True
    if mapped["library_item_id"] is not None:
        return False
    raw = mapped["raw_json"]
    if isinstance(raw, str) and raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("origin") == "catalog_lookup":
            return True
    return False


def _replace_snapshots(
    conn: sqlite3.Connection,
    dumps: dict[str, ProviderDump],
    index: dict[tuple[str, str], str],
    held: set[str] | frozenset[str] = frozenset(),
    *,
    apple_receipts=None,
    purchases=None,
    ytm_receipts=None,
) -> None:
    from music_brain.ingest.apple import retained_purchase_row
    from music_brain.sync import apple_positional_purchase

    now = utcnow()
    for provider, dump in dumps.items():
        if provider == "apple" and not dump.favorites_complete:
            mark_snapshot_incomplete(conn, provider, "likes")
        else:
            _write_snapshot(
                conn,
                provider,
                "likes",
                project_likes(
                    conn,
                    provider,
                    "likes",
                    [_like_row(track, index, purchases) for track in dump.liked_tracks],
                ),
                now,
                held_videos=held_ytm_like_videos(conn) if provider == "ytm" else (),
            )
        if provider == "apple" and dump.library_complete:
            _write_snapshot(
                conn,
                provider,
                "apple_library",
                project_likes(
                    conn,
                    provider,
                    "apple_library",
                    [_like_row(track, index) for track in dump.extra_library_tracks],
                ),
                now,
            )
        elif provider == "apple":
            mark_snapshot_incomplete(conn, provider, "apple_library")
    # A later audit can put a Like back before the next live run. Retire
    # contradicted receipts in the transaction that records this observation.
    revoke_audited_likes(conn, captured_at=now)
    observed_playlists = defaultdict(dict)
    for provider, dump in dumps.items():
        for playlist in dump.playlists:
            canonical_id = _playlist_id_for(conn, playlist)
            if canonical_id is None or canonical_id in held:
                continue
            if provider == "ytm" and (ytm_receipts or {}).get(
                (canonical_id, playlist.provider_playlist_id), {}
            ) is None:
                continue  # The public playlist returned without its occurrence map.
            if provider == "apple":
                evidence = playlist.apple_evidence
                if evidence is None and playlist.tracks_complete:
                    evidence = apple_track_evidence(playlist.tracks)
                if evidence is not None:
                    record_apple_append_evidence(conn, canonical_id, evidence)
                if not playlist.tracks_complete:
                    mark_snapshot_incomplete(conn, provider, f"playlist:{canonical_id}")
            if not playlist.tracks_complete:
                continue
            observed_playlists[provider][f"playlist:{canonical_id}"] = playlist.tracks
            items = []
            for position, track in enumerate(playlist.tracks):
                if provider == "apple" and (prior := retained_purchase_row(track)):
                    items.append(prior)
                    continue
                item = {
                    "position": position,
                    "library_item_id": track.library_item_id,
                    "catalog_id": track.catalog_id,
                    "canonical_id": index.get((provider, track.catalog_id)),
                    "artist": track.artist,
                    "title": track.title,
                    **spotify_playlist_evidence(track),
                }
                purchased = track.raw_metadata.get("resolved_purchase")
                if isinstance(purchased, str) and purchased:
                    item["resolved_purchase"] = purchased
                if track.raw_metadata.get("removal_unverified"):
                    item["removal_unverified"] = True
                items.append(item)
            if provider == "apple":
                key = canonical_id, playlist.provider_playlist_id
                for pos, prior in (apple_receipts or {}).get(key, {}).items():
                    item = items[pos]
                    physical = prior.get("binding_canonical_id", prior["canonical_id"])
                    if (
                        item["canonical_id"] == physical
                        and item["catalog_id"] == prior["catalog_id"]
                    ):
                        if apple_positional_purchase.witness(playlist.tracks[pos]):
                            # This read confirmed presence, not an occurrence handle.
                            items[pos] = dict(prior)
                        else:
                            items[pos] = {**prior, **item, "canonical_id": prior["canonical_id"]}
                items = retained_apple_library_rows(conn, canonical_id, items)
            elif provider == "ytm":
                remote = playlist.provider_playlist_id
                receipts = (ytm_receipts or {}).get((canonical_id, remote), {})
                for item in items:
                    handle = item["library_item_id"]
                    if handle and (prior := receipts.get(f"{remote}:{handle}")):
                        item.update(prior)
            _write_snapshot(
                conn,
                provider,
                f"playlist:{canonical_id}",
                {"warning": playlist.warning, "items": items},
                now,
            )
    revoke_audited_mirrors(conn, observed_playlists)


def _check_ytm_destinations(
    conn: sqlite3.Connection, dumps: dict[str, ProviderDump],
) -> tuple[ProviderDump, dict[str, str]]:
    """Check detached occurrences before their tracks can enter the matcher.

    A playlist can return under a peer's ID by name pairing. A missing provider
    map alone does not make that destination free of audit or live receipts.
    """
    from music_brain.ingest.ytm import _loses_handles, _unmapped_history

    dump = dumps["ytm"]
    links = conn.execute("SELECT * FROM playlist_provider_map").fetchall()
    existing = {(row["provider"], row["provider_playlist_id"]): row["playlist_id"] for row in links}
    returning = {
        p.provider_playlist_id for p in dump.playlists
        if p.tracks_complete and ("ytm", p.provider_playlist_id) not in existing
    }
    if not returning:
        return dump, {}
    mirrors = {pid for pid, in conn.execute(
        "SELECT playlist_id FROM playlists WHERE sync_mode='from_ytm'"
    )}
    ordinary = [row for row in links if row["playlist_id"] not in mirrors]
    held = {
        pid for pid in _mixed_playlist_ownership(ordinary, dumps)
        if _has_shared_playlist_history(conn, pid)
    }
    linked = set(existing.values()) | mirrors
    occupied = {pid for (provider, _), pid in existing.items() if provider == "ytm"}
    # Audit keys and private pins can outlive the item map. They veto both a
    # different remote by name and a different destination for this remote.
    prior_remotes = defaultdict(set)
    prior_destinations = defaultdict(set)
    for pid, audit_key, pin_key in conn.execute(
        """SELECT playlist_id,
                  CASE WHEN deleted_at IS NULL
                       AND json_extract(provider_item_meta_json,'$.provider')='ytm'
                       THEN coalesce(json_extract(provider_item_meta_json,'$.catalog_id'),'')
                  END AS audit_key,
                  json_extract(provider_item_meta_json,'$.ytm_private.provider_item_id') AS pin_key
           FROM playlist_items WHERE json_valid(provider_item_meta_json)
             AND (audit_key IS NOT NULL OR pin_key IS NOT NULL)"""
    ):
        for key in (audit_key, pin_key):
            if key is not None:
                remote = key.partition(":")[0] if isinstance(key, str) and ":" in key else None
                prior_remotes[pid].add(remote)
                prior_destinations[remote].add(pid)
    # An interrupted append can be the only record of an empty playlist's
    # remote ID. An interrupted create still needs the audit to find that ID.
    for pid, remote in conn.execute(
        """SELECT substr(scope,10),remote_id FROM pending_playlist_writes
           WHERE provider='ytm' AND remote_id IS NOT NULL AND scope GLOB 'playlist:*'"""
    ):
        prior_remotes[pid].add(remote)
        prior_destinations[remote].add(pid)

    def conflicts(pid, playlist):
        # Historical keys can rule out a new destination, never
        # establish ownership or cause a pairing on their own.
        remote = playlist.provider_playlist_id
        if (
            _unmapped_history(conn, remote) - {pid} or pid in occupied
            or prior_destinations.get(remote, set()) - {pid}
            or prior_remotes.get(pid, set()) - {remote}
        ):
            return True
        if pid is None:
            return False
        if any(t.library_item_id is None for t in playlist.tracks) and _loses_handles(
            conn, pid, remote, playlist.tracks
        ):
            return True
        return conn.execute(
            """SELECT 1 FROM playlist_items i JOIN playlist_item_provider_map m
                 ON m.playlist_item_id=i.id
               WHERE i.playlist_id=? AND m.provider='ytm' AND i.deleted_at IS NULL
                 AND instr(m.provider_item_id, ? || ':') != 1 LIMIT 1""",
            (pid, remote),
        ).fetchone() is not None

    # Filtering a rejected copy can affect the next name pairing. Recheck
    # the remaining destinations until no additional copy needs to be held.
    while returning:
        blocked = set()
        destinations = {}
        for plan in _plan_playlists({**dumps, "ytm": dump}, existing, held, mirrors):
            pid = plan["playlist_id"]
            if pid in linked and not _existing_ids(plan["members"], existing):
                # _replace_playlists will assign a new ID on a digest collision.
                pid = None
            for playlist in plan["members"]:
                remote = playlist.provider_playlist_id
                if playlist.provider != "ytm" or remote not in returning:
                    continue
                if conflicts(pid, playlist):
                    blocked.add(remote)
                elif pid is not None:
                    # Renamed peers can route two different remotes to the
                    # same canonical. Neither page can prove the other's read.
                    if pid in destinations:
                        blocked.update((destinations[pid], remote))
                    destinations[pid] = remote
        if not blocked:
            return dump, {remote: pid for pid, remote in destinations.items()}
        returning -= blocked
        dump = dump.model_copy(update={"playlists": [
            p.model_copy(update={"tracks_complete": False})
            if p.provider_playlist_id in blocked else p for p in dump.playlists
        ]})
    return dump, {}


def _plan_playlists(
    dumps: dict[str, ProviderDump],
    existing: dict[tuple[str, str], str],
    held: set[str],
    mirrors: set[str],
) -> list[dict[str, Any]]:
    owned: dict[str, list[RemotePlaylist]] = defaultdict(list)
    incomplete_ytm_names = set()
    separate: list[tuple[RemotePlaylist, str]] = []
    for provider in PROVIDERS:
        dump = dumps.get(provider)
        if dump is None:
            continue
        for playlist in dump.playlists:
            pid = existing.get((playlist.provider, playlist.provider_playlist_id))
            if provider == "ytm" and pid is None and not playlist.tracks_complete:
                # Warnings and privacy vetoes survive in the dump. An ignored
                # placeholder would prevent pairing on the first complete read.
                incomplete_ytm_names.add(normalize_text(playlist.name))
                continue
            if pid in mirrors:
                separate.append((playlist, "from_ytm"))
            elif established_owner(playlist.provider, playlist.is_owner, playlist.is_collaborative):
                if pid in held:
                    separate.append((playlist, "two_way"))
                else:
                    owned[normalize_text(playlist.name)].append(playlist)
            else:
                separate.append((playlist, "ignored"))
    planned: list[dict[str, Any]] = []
    for name, members in owned.items():
        by_provider: dict[str, list[RemotePlaylist]] = defaultdict(list)
        for playlist in members:
            by_provider[playlist.provider].append(playlist)
        # An incomplete YouTube read carries forward ownership to preserve
        # existing links. It can still make a name ambiguous, never pair it.
        if (
            any(len(bucket) > 1 for bucket in by_provider.values())
            or "ytm" in by_provider and name in incomplete_ytm_names
            or any(not playlist.tracks_complete for playlist in by_provider.get("ytm", ()))
        ):
            for playlist in members:
                separate.append((playlist, "two_way"))
            continue
        split = _existing_ids(members, existing)
        if len(split) > 1:
            for playlist in members:
                separate.append((playlist, "two_way"))
            continue
        planned.append(_plan_from(members, "two_way", split[0] if split else None))
    for playlist, sync_mode in separate:
        found = existing.get((playlist.provider, playlist.provider_playlist_id))
        planned.append(_plan_from([playlist], sync_mode, found))
    return planned


def _plan_from(
    members: list[RemotePlaylist],
    sync_mode: str,
    canonical_id: str | None,
) -> dict[str, Any]:
    primary = min(
        members, key=lambda playlist: (_RANK[playlist.provider], playlist.provider_playlist_id)
    )
    return {
        "playlist_id": canonical_id or _playlist_digest(primary),
        "name": primary.name or "Untitled playlist",
        "description": primary.description or "",
        "sync_mode": sync_mode,
        "members": members,
    }


def _upsert_playlist_map(
    conn: sqlite3.Connection,
    playlist_id: str,
    playlist: RemotePlaylist,
    now: str,
) -> None:
    row = conn.execute(
        """
        SELECT id, playlist_id FROM playlist_provider_map
        WHERE provider = ? AND provider_playlist_id = ?
        """,
        (playlist.provider, playlist.provider_playlist_id),
    ).fetchone()
    if row is None and playlist.provider == "apple":
        # Adoption's catalog projection keeps one row per ID. An earlier
        # occurrence can be the only one that still carries the handle.
        guard_apple_playlist_handles(conn, playlist.tracks)
    if row is not None and row["playlist_id"] != playlist_id:
        other = conn.execute(
            """
            SELECT id FROM playlist_provider_map
            WHERE playlist_id = ? AND provider = ? AND id != ?
            """,
            (playlist_id, playlist.provider, row["id"]),
        ).fetchone()
        if other is not None:
            return
        conn.execute(
            """
            UPDATE playlist_provider_map
            SET playlist_id = ?, is_owner = ?, is_collaborative = ?, snapshot_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                playlist_id,
                int(playlist.is_owner),
                int(playlist.is_collaborative),
                playlist.snapshot_id,
                now,
                row["id"],
            ),
        )
        return
    if row is not None:
        conn.execute(
            """
            UPDATE playlist_provider_map
            SET is_owner = ?, is_collaborative = ?, snapshot_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                int(playlist.is_owner),
                int(playlist.is_collaborative),
                playlist.snapshot_id,
                now,
                row["id"],
            ),
        )
        return
    occupied = conn.execute(
        """
        SELECT id FROM playlist_provider_map
        WHERE playlist_id = ? AND provider = ?
        """,
        (playlist_id, playlist.provider),
    ).fetchone()
    if occupied is not None:
        return
    conn.execute(
        """
        INSERT INTO playlist_provider_map (
            playlist_id, provider, provider_playlist_id, is_owner,
            is_collaborative, snapshot_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            playlist_id,
            playlist.provider,
            playlist.provider_playlist_id,
            int(playlist.is_owner),
            int(playlist.is_collaborative),
            playlist.snapshot_id,
            now,
        ),
    )


def _delete_orphan_tracks(conn: sqlite3.Connection, held: set[str], held_likes: set[str]) -> None:
    conn.execute(
        """
        DELETE FROM tracks
        WHERE canonical_id NOT IN (SELECT canonical_id FROM track_provider_bindings)
          AND canonical_id NOT IN (SELECT value FROM json_each(?))
          AND canonical_id NOT IN (SELECT canonical_id FROM recording_group_members)
          AND canonical_id NOT IN (SELECT canonical_id FROM track_provider_fallbacks)
          AND canonical_id NOT IN (SELECT via_canonical_id FROM track_provider_fallbacks)
          AND canonical_id NOT IN (SELECT logical_canonical_id FROM like_fallback_claims)
          AND canonical_id NOT IN (SELECT binding_canonical_id FROM like_fallback_claims)
          AND canonical_id NOT IN (SELECT canonical_id FROM likes WHERE deleted_at IS NOT NULL)
          AND canonical_id NOT IN (
              SELECT canonical_id FROM playlist_items WHERE deleted_at IS NOT NULL)
          AND canonical_id NOT IN (
              SELECT canonical_id FROM playlist_items
              WHERE playlist_id IN (SELECT value FROM json_each(?)))
          AND NOT (EXISTS (SELECT 1 FROM sync_snapshots WHERE scope LIKE 'live:%')
                   AND (canonical_id IN (SELECT canonical_id FROM likes) OR
                        canonical_id IN (SELECT canonical_id FROM playlist_items)))
          AND canonical_id NOT IN (
              SELECT canonical_id FROM review_queue
              WHERE canonical_id IS NOT NULL AND status != 'pending'
          )
        """,
        (json.dumps(sorted(held_likes)), json.dumps(sorted(held))),
    )


def _like_sets(groups: list[Group], conn) -> tuple[dict[str, set[str]], set[str]]:
    likes = {provider: set() for provider in PROVIDERS}
    apple_library: set[str] = set()
    claimed = defaultdict(set)
    for p, name, catalog, cid in conn.execute(
        "SELECT provider,scope,physical_catalog_id,logical_canonical_id FROM like_fallback_claims"
    ):
        claimed[p, name, catalog].add(cid)
    for group in groups:
        for provider, obs in group.members.items():
            if obs.liked:
                likes[provider].update(
                    claimed.get((provider, "likes", obs.catalog_id), [group.canonical_id])
                )
            if provider == "apple" and obs.in_library:
                apple_library.update(
                    claimed.get((provider, "apple_library", obs.catalog_id), [group.canonical_id])
                )
    return likes, apple_library


def _liked_at(groups: list[Group]) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for group in groups:
        for obs in _ordered(group):
            if obs.liked and obs.added_at and group.canonical_id not in found:
                found[group.canonical_id] = obs.added_at
    return found


def _index(groups: list[Group]) -> dict[tuple[str, str], str]:
    return {obs.key: group.canonical_id for group in groups for obs in group.members.values()}


def _isrc_groups(index: _GroupIndex, obs: Obs) -> list[Group]:
    if not obs.isrc:
        return []
    return [group for group in index.by_isrc.get(obs.isrc, []) if index.accepts(group, obs)]


def _video_pair_conflict(index: _GroupIndex, video: Obs, left: Obs, right: Obs) -> str | None:
    # As in _group_relation, one variant makes the stricter release checks
    # apply to both members of the ISRC pair, regardless of arrival order.
    for member in (left, right):
        comparison = _indexed_variant(index, member, video)
        if comparison != "variant":
            return comparison
    return None


def _third_provider_conflict(index: _GroupIndex, obs: Obs, group: Group) -> str | None:
    if index.confirmed(obs, group):
        return None
    # A partial audit can omit either half of the existing pair. Check the
    # complete triangle without making the absent track a candidate.
    if len(group.members) < 2 and len(group.persisted_keys) < 2:
        return None
    members = {**group.members, obs.provider: obs}
    for prior in group.preserved_evidence:
        if not prior.title:
            return "missing"
        members[prior.provider] = _observation(prior)
    if members.keys() != {"apple", "spotify", "ytm"}:
        return "missing"
    video, left, right = members["ytm"], members["spotify"], members["apple"]
    if not (
        _uses_variant(left, video) or _uses_variant(right, video) or _uses_variant(left, right)
    ):
        return None
    # YouTube often has no recording code. It cannot vouch for two
    # conflicting catalog IDs when one catalog was omitted from the audit.
    if group.preserved_evidence and obs.provider != "ytm":
        peer = right if obs is left else left
        if obs.isrc and obs.isrc == peer.isrc:
            if conflict := recording_conflict(obs.recording(), peer.recording(), same_isrc=True):
                return conflict
        else:
            comparison = _indexed_variant(index, obs, peer)
            if comparison != "variant":
                return "recording" if comparison == "far" else comparison
    conflict = _video_pair_conflict(index, video, left, right)
    return "recording" if conflict == "far" else conflict


def _different_release(obs: Obs, group: Group) -> bool:
    return any(
        distinct_albums(obs.album, other.album)
        for other in (*group.members.values(), *group.preserved_evidence)
    )


def _cover_release(index: _GroupIndex, obs: Obs, group: Group) -> bool:
    members = [*group.members.values(), *group.preserved_evidence]
    if not obs.isrc or not obs.norm_album or index.cover(obs, group) != "same":
        return False
    if any((item.raw.get("source_type") or "catalog") != "catalog"
           for item in (obs, *group.members.values())):
        return False
    if group.canonical_isrc and group.canonical_isrc != obs.isrc:
        return False
    if any(normalize_isrc(m.isrc) not in (None, obs.isrc) for m in members):
        return False
    for prior in (*group.preserved_evidence, *group.alias_evidence):
        if (
            (prior.raw_metadata.get("source_type") or "catalog") != "catalog"
            or recording_conflict(obs.recording(), prior, same_isrc=True)
            or (prior.album and not album_versions_compatible(obs.album, prior.album))
        ):
            return False
    albums = [m.album for m in members if normalize_album(m.album)]
    return bool(albums) and all(album_versions_compatible(obs.album, a) for a in albums) and (
        any(not distinct_albums(obs.album, a) for a in albums)
        or all(album_variant_compatible(obs.album, a) for a in albums)
    )


def _group_conflict(
    obs: Obs, group: Group, *, same_isrc: bool = False, index: _GroupIndex | None = None
) -> str | None:
    # A representative without a rating cannot vouch for a known clean/explicit
    # disagreement with another active member of the same canonical recording.
    incoming = obs.recording()
    if index is not None:
        verdict = index.tracklist(obs, group)
        if verdict == "different":
            return "album"
        if verdict == "same":
            if not index.compatible(obs, group):
                return "recording"
            if index.cover(obs, group) == "same":
                return None
    if group.canonical_isrc and obs.isrc and group.canonical_isrc != obs.isrc:
        return "recording"
    if group.alias_evidence:
        # Missing labels on the incoming song cannot reconcile two contradictory
        # recordings already attached to the group.
        evidence = [
            incoming, *(member.recording() for member in group.members.values()),
            *group.preserved_evidence, *group.alias_evidence,
        ]
        codes = {code for t in evidence if (code := normalize_isrc(t.isrc))}
        if group.canonical_isrc:
            codes.add(group.canonical_isrc)
        if len(codes) > 1:
            return "recording"
        for left, right in combinations(evidence, 2):
            if conflict := recording_conflict(left, right):
                return conflict
    for member in group.members.values():
        conflict = recording_conflict(incoming, member.recording(), same_isrc=same_isrc)
        if conflict:
            return conflict
    for prior in group.preserved_evidence:
        if conflict := recording_conflict(incoming, prior):
            return conflict
    if same_isrc and _different_release(obs, group):
        if index is None or not _cover_release(index, obs, group):
            return "album"
    return None


def _title_groups(index: _GroupIndex, obs: Obs) -> list[Group]:
    if not obs.norm_artist or not obs.norm_title:
        return []
    found = {}
    for key in sorted(obs.lookup_keys):
        for group in index.by_rep.get(key, []):
            if index.accepts(group, obs):
                found[group.canonical_id] = group
    return list(found.values())


def _sibling_reason(obs: Obs, groups: list[Group]) -> str | None:
    kinds: list[str] = []
    for group in groups:
        for provider, member in group.members.items():
            if provider == obs.provider:
                continue
            if member.norm_artist != obs.norm_artist or member.norm_title != obs.norm_title:
                continue
            kinds.append(_group_conflict(obs, group) or _compare(obs, member))
    for kind in ("explicitness", "version", "artist", "recording", "duration"):
        if kind in kinds:
            return _REVIEW_REASONS[kind]
    return None


def _uncertain_tie(index, obs, groups):
    if len(groups) < 2:
        return False
    verdicts = [index.tracklist(obs, g) for g in groups]
    if "same" not in verdicts:
        return False
    return blocked_tracklist_tie(
        verdicts,
        [index.cover(obs, g) for g in groups],
        [obs.recording()],
        [
            *(m.recording() for g in groups for m in g.members.values()),
            *(p for g in groups for p in g.preserved_evidence),
            *(a for g in groups for a in g.alias_evidence),
        ],
        *(g.canonical_isrc for g in groups if g.canonical_isrc),
    )


def _same_release_copy(index: _GroupIndex, obs: Obs, groups: list[Group]) -> Group | None:
    if obs.norm_album and all(g.rep().norm_album == obs.norm_album for g in groups):
        if chosen := unique_cover_match(groups, [index.cover(obs, g) for g in groups]):
            evidence = [
                obs.recording(),
                *(member.recording() for group in groups for member in group.members.values()),
                *(prior for group in groups for prior in group.preserved_evidence),
                *(alias for group in groups for alias in group.alias_evidence),
            ]
            known_isrcs = {code for item in evidence if (code := normalize_isrc(item.isrc))}
            for group in groups:
                if code := normalize_isrc(group.canonical_isrc):
                    known_isrcs.add(code)
            # A shared cover cannot resolve competing ISRCs or competing clean/explicit copies.
            if len(known_isrcs) <= 1 and not any(
                recording_conflict(left, right) for left, right in combinations(evidence, 2)
            ):
                return chosen
    # First prefer a literal release/title over an edition-stripped equivalent.
    # For copies of one ISRC the displayed credit can also identify the release.
    literal = [g for g in groups if normalize_text(g.rep().album) == normalize_text(obs.album)]
    if (
        len(literal) == 1
        and normalize_text(literal[0].rep().title) == normalize_text(obs.title)
        and all(g.rep().norm_album == obs.norm_album for g in groups)
    ):
        return literal[0]
    isrcs = {g.rep().isrc for g in groups}
    if len(isrcs) != 1 or None in isrcs:
        return None
    hits = [
        g
        for g in groups
        if normalize_text(g.rep().title) == normalize_text(obs.title)
        and g.rep().norm_album == obs.norm_album
    ]
    return hits[0] if len(hits) == 1 else None


def _indexed_variant(index: _GroupIndex, obs: Obs, peer: Obs) -> str:
    kind = _variant_relation(obs, peer)
    if kind == "variant" and not (
        index.unique_variant(obs, peer) and index.unique_variant(peer, obs)
    ):
        return "ambiguous"
    return kind


def _group_relation(obs: Obs, group: Group, index: _GroupIndex) -> str:
    rep = group.rep()
    members = list(group.members.values())
    if any(_uses_variant(obs, member) for member in members):
        # No transitive merge through a different translation, edition or album.
        for member in members:
            comparison = _indexed_variant(index, obs, member)
            if comparison != "variant":
                return comparison
        return "variant"
    kind = _compare(obs, rep)
    original = _literal_group_relation(obs, group, index, kind)
    if original == "repackage" and len(members) == 1 and "ytm" in (obs.provider, rep.provider):
        if not all(index.rounded_release_safe(m) for m in (obs, rep)):
            return "album"
    if original != "album":
        return original
    comparisons = [(m, kind if m is rep else _compare(obs, m)) for m in members]
    if not any(k == "album" for _, k in comparisons):
        return original
    if not all(index.rounded_release_safe(m) for m in [obs, *members] if m.credits.listed):
        return "album"
    if not all(
        _artists(obs, m) == "exact"
        and obs.norm_title == m.norm_title
        and not (obs.tags or m.tags)
        and _rounded_clocks(obs, m)
        and obs.credits.producers == m.credits.producers
        and not (obs.isrc and m.isrc and obs.isrc != m.isrc)
        and (k == "match" or (k in {"album", "repackage"} and _rounded_repackage(obs, m)))
        for m, k in comparisons
    ):
        return "album"
    if (
        len(members) == 2
        and obs.provider == "ytm"
        and obs.title_single
        and not short_release(obs.album)
        and not any(short_release(m.album) for m in members)
        and members[0].norm_album == members[1].norm_album
    ):
        # The established three-clock check above owns unlabelled YTM title singles.
        return "album"
    return "repackage"


def _literal_group_relation(obs: Obs, group: Group, index: _GroupIndex, kind: str) -> str:
    rep = group.rep()
    if kind == "match":
        # Additional catalog IDs may be visited later. A packaging-only match
        # must be unique on both sides before it can consume a provider slot.
        for member in group.members.values():
            newly_equivalent = (
                obs.norm_album == member.norm_album and obs.credited_album != member.credited_album
            )
            if newly_equivalent and obs.isrc and member.isrc and obs.isrc != member.isrc:
                return "recording"
            if newly_equivalent or (member is rep and _artists(obs, rep) == "subset"):
                if not (index.unique_credit_listing(obs) and index.unique_credit_listing(member)):
                    return "ambiguous"
    others = [member for member in group.members.values() if member is not rep]
    if not others:
        return "artist" if kind == "truncated" else kind
    # There are three services and the incoming provider has an empty slot.
    (other,) = others
    other_kind = _compare(obs, other) if _titles_compatible(obs, other) else "far"
    same_isrc = bool(rep.isrc and rep.isrc == other.isrc)

    conflicting_fourth = kind == "truncated"
    if conflicting_fourth:
        # A fourth YTM credit disagrees. Require independent corroboration from
        # the third service and an unambiguous lead/title on all three.
        delta = _duration_delta(obs, other)
        if not (
            same_isrc
            and not _album_credits_conflict(obs, other)
            and not _album_credits_conflict(obs, rep)
            and other.norm_title == obs.norm_title
            and other.norm_album == obs.norm_album
            and other.credits.listed
            and not other.credits.guests
            and (not other.credits.producers or other.credits.producers == obs.credits.producers)
            and other.credits.listed[0] & obs.credits.listed[0]
            and any(x & y for x in obs.credits.listed[1:3] for y in other.credits.listed[1:])
            and delta is not None
            and delta <= 1000
            and all(index.unique_release(m) for m in (obs, rep, other))
        ):
            return "artist"
        kind = "match"
    elif same_isrc and kind == other_kind == "album" and _corroborated_single(obs, rep, other):
        return "repackage"
    elif kind == "album" and other_kind == "match" and _artists(obs, rep) == "exact":
        # The alternate release can confirm the spelling on the third service.
        kind = "match" if same_isrc else "repackage"

    if kind not in {"match", "repackage"}:
        return kind
    if not _tags_compatible(obs, other):
        return "version"
    if not _titles_compatible(obs, other):
        if not (same_isrc and bilingual_names(obs.title) & bilingual_names(other.title)):
            return "recording"
    other_artists = _artists(obs, other)
    if other_artists not in {"exact", "subset"} and not conflicting_fourth:
        # A confirmed recording sometimes lists just its lead on one service.
        # Explicit, conflicting guest or producer credits still require review.
        only_lead = (
            len(other.credits.listed) == 1
            and not other.credits.guests
            and not other.credits.producers
            and not _album_credits_conflict(obs, other)
            and obs.credits.listed
            and other.credits.listed[0] & obs.credits.listed[0]
        )
        if not (
            same_isrc
            and only_lead
            and _artists(obs, rep) == "exact"
            and obs.norm_album == other.norm_album
        ):
            return "artist"
    delta = _duration_delta(obs, other)
    rep_delta = _duration_delta(obs, rep)
    if delta is None or rep_delta is None:
        return "missing"
    if max(delta, rep_delta) > 3000:
        return "duration"
    if kind == "repackage" and other_kind not in {"match", "repackage"}:
        return "album"
    if not same_isrc and rep.norm_album != other.norm_album:
        # A third service joining a metadata-only single/album pair must agree
        # with both performers and clocks, regardless of which release it lists.
        if (
            other_kind not in {"match", "repackage"}
            or max(delta, rep_delta) > 1000
            or _artists(obs, other) != "exact"
            or _artists(obs, rep) != "exact"
            or rep.norm_title != other.norm_title
            or not _repackage(rep, other, _duration_delta(rep, other))
        ):
            return "album"
        return "repackage"
    return kind


def _album_credits_conflict(left: Obs, right: Obs) -> bool:
    return bool(
        left.norm_album == right.norm_album
        and left.album_guests
        and right.album_guests
        and left.album_guests != right.album_guests
    )


def _artists(left: Obs, right: Obs) -> str:
    relation = artist_relation(
        left.credits, right.credits, same_listing=left.norm_artist == right.norm_artist
    )
    if (
        relation == "different"
        and "ytm" in (left.provider, right.provider)
        and not (left.inferred_artist or right.inferred_artist)
        and alternate_lead_spelling(left.credits, right.credits)
    ):
        relation = "lead_spelling"
    if relation != "different" and _album_credits_conflict(left, right):
        return "conflict"
    return relation


def _corroborated_single(obs: Obs, rep: Obs, other: Obs) -> bool:
    # An unlabelled, eponymous YTM release needs two independent catalog clocks
    # on the same ISRC. Both must predict its exact rounded-up second.
    if (
        obs.provider != "ytm"
        or not obs.title_single
        or rep.norm_album != other.norm_album
        or rep.norm_title != other.norm_title
        or not obs.duration_ms
        or not rep.duration_ms
        or not other.duration_ms
        or abs(rep.duration_ms - other.duration_ms) > 1
    ):
        return False
    if any(m.tags or session_metadata(m.title, m.album, m.artist) for m in (obs, rep, other)):
        return False
    return all(
        (m.duration_ms + 999) // 1000 * 1000 == obs.duration_ms and _artists(obs, m) == "exact"
        for m in (rep, other)
    )


def _four_displayed_credits(left: Obs, right: Obs) -> bool:
    short, full = (left, right) if left.provider == "ytm" else (right, left)
    a, b = short.credits, full.credits
    return (
        short.provider == "ytm"
        and len(a.listed) == 4
        and len(b.listed) > 4
        and not a.guests
        and not b.guests
        and bool(a.producers)
        and a.producers == b.producers
        and all(x & y for x, y in zip(a.listed[:3], b.listed[:3], strict=True))
    )


def _repackage(left: Obs, right: Obs, delta: int | None) -> bool:
    # Clock agreement alone cannot distinguish recordings from different sessions.
    if delta is None or left.tags or right.tags:
        return False
    if not (short_release(left.album) or short_release(right.album)):
        return False
    if any(session_metadata(m.title, m.album, m.artist) for m in (left, right)):
        return False
    if "ytm" in (left.provider, right.provider):
        # Whole-second clocks alone are weak. Require a title single.
        return _rounded_clocks(left, right) and (left.title_single or right.title_single)
    return delta <= 1


def _rounded_clocks(left: Obs, right: Obs) -> bool:
    if "ytm" not in (left.provider, right.provider):
        return False
    ytm, precise = (left, right) if left.provider == "ytm" else (right, left)
    ms = precise.duration_ms
    return bool(ms and ms > 0 and ytm.duration_ms in {ms // 1000 * 1000, (ms + 999) // 1000 * 1000})


def _rounded_repackage(left: Obs, right: Obs) -> bool:
    if not (left.norm_album and right.norm_album and _rounded_clocks(left, right)):
        return False
    if left.session_risk or right.session_risk:
        return False
    # A title single on the precise catalog or labelled single/EP is affirmative
    # packaging. For unlabelled albums, require an independently corroborated
    # collaboration (a listed performer on one side and guest on the other).
    precise = right if left.provider == "ytm" else left
    return (
        short_release(left.album)
        or short_release(right.album)
        or precise.title_single
        or (
            (left.title_single or right.title_single)
            and all(len(m.credits.listed) >= 2 for m in (left, right))
        )
        or any(
            g & p
            for a, b in ((left, right), (right, left))
            for g in a.credits.guests
            for p in b.credits.listed[1:]
        )
    )


def _same_ep_label(left: Obs, right: Obs) -> bool:
    # "Paper Sky EP" vs "Paper Sky - EP". A bare EP alone must not
    # identify an unlabelled album, or count as single/album evidence.
    return (
        left.norm_album != right.norm_album
        and normalize_text(left.album).endswith(" ep")
        and normalize_text(left.album) == normalize_text(right.album)
    )


def _variant_relation(left: Obs, right: Obs) -> str:
    artists = _artists(left, right)
    localized = artists == "lead_spelling" or (
        artists == "different"
        and localized_artist_pair(left.artist, right.artist)
        and not (
            left.credits.guests
            or right.credits.guests
            or left.credits.producers
            or right.credits.producers
        )
    )
    inferred = left.inferred_artist or right.inferred_artist
    same_title = left.norm_title == right.norm_title
    roman = right.norm_title in left.roman or left.norm_title in right.roman
    if not same_title:
        if inferred or (roman and localized):
            return "far"
        shared = left.aliases & right.aliases
        # Two bilingual titles sharing only one side can be different songs.
        if not (
            roman or left.norm_title in shared or right.norm_title in shared or len(shared) >= 2
        ):
            return "far"
    if artists not in {"exact", "spelling"} and not localized:
        if roman and artists in {"conflict", "subset"} and left.norm_album == right.norm_album:
            return "artist"
        return "far"
    if (
        left.inferred_artist
        and right.inferred_artist
        and normalize_text(left.title) != normalize_text(right.title)
    ):
        return "far"
    if left.tags != right.tags:
        return "version"
    if left.credits.producers != right.credits.producers:
        return "artist"
    if "classical_movement" in left.tags:
        return "recording"
    delta = _duration_delta(left, right)
    if left.isrc and right.isrc and left.isrc != right.isrc:
        # Different regional ISRCs can label the same literal release. A guest
        # spelling alone may differ if two precise catalogs agree to 1 ms.
        if not (
            artists == "spelling"
            and same_title
            and not inferred
            and {left.provider, right.provider} == {"apple", "spotify"}
            and left.isrc[:2] != right.isrc[:2]
            and not (left.session_risk or right.session_risk)
            and set(left.credits.listed[1:] + left.credits.guests)
            & set(right.credits.listed[1:] + right.credits.guests)
            and delta is not None
            and delta <= 1
        ):
            return "recording"
    both_albums = bool(left.norm_album and right.norm_album)
    if both_albums and not _same_ep_label(left, right):
        if left.norm_album != right.norm_album:
            return "album"
        if recording_edition(left.album) != recording_edition(right.album):
            return "version"
    if not both_albums and (not inferred or artists == "spelling"):
        return "missing"
    if inferred and (left.session_risk or right.session_risk):
        return "recording"
    if delta is None:
        return "missing"
    ceiling = 2000 if roman or localized or inferred else 3000
    if artists == "lead_spelling" or (inferred and not both_albums):
        ceiling = 1000
    return "variant" if delta <= ceiling else "duration"


def _movement_numeral_equivalent(left: Obs, right: Obs) -> bool:
    """True when exactly one side omits a Roman-numeral movement prefix before a named subtitle."""
    return (
        left.norm_title != right.norm_title
        and bool(left.movement_base) != bool(right.movement_base)
        and (left.movement_base == right.norm_title or right.movement_base == left.norm_title)
    )


def _titles_compatible(left: Obs, right: Obs) -> bool:
    return left.norm_title == right.norm_title or _movement_numeral_equivalent(left, right)


def _tags_compatible(left: Obs, right: Obs) -> bool:
    if _movement_numeral_equivalent(left, right):
        return versions_compatible(
            left.tags - {"classical_movement"},
            right.tags - {"classical_movement"},
        )
    return versions_compatible(left.tags, right.tags)


def _uses_variant(left: Obs, right: Obs) -> bool:
    return (
        not _titles_compatible(left, right)
        or left.inferred_artist
        or right.inferred_artist
        or localized_artist_pair(left.artist, right.artist)
        or _artists(left, right) in {"spelling", "lead_spelling"}
        or _same_ep_label(left, right)
    )


def _compare(left: Obs, right: Obs) -> str:
    if _uses_variant(left, right):
        return _variant_relation(left, right)
    relation = _artists(left, right)
    delta = _duration_delta(left, right)
    albums_match = bool(left.norm_album) and left.norm_album == right.norm_album
    if relation == "different":
        if not (
            albums_match
            and delta is not None
            and delta <= 1000
            and _four_displayed_credits(left, right)
        ):
            return "far"
        relation = "truncated"
    if relation == "subset":
        if not albums_match:
            return "far"
        if "ytm" not in (left.provider, right.provider) and not (
            left.credits.guests or right.credits.guests
        ):
            return "far"
    if relation == "conflict":
        if not albums_match:
            return "far"
        return "artist" if _tags_compatible(left, right) else "version"
    if not _tags_compatible(left, right):
        return "version"
    if relation != "exact" and (
        "classical_movement" in left.tags or "classical_movement" in right.tags
    ):
        return "artist"
    if not left.norm_album or not right.norm_album or delta is None:
        return "missing"
    if ("remaster" in left.tags) != ("remaster" in right.tags) and (
        not albums_match or delta > 3000
    ):
        return "version"
    if not albums_match:
        return "repackage" if relation == "exact" and _repackage(left, right, delta) else "album"
    if delta <= 3000:
        return "truncated" if relation == "truncated" else "match"
    return "duration" if delta <= 15000 else "far"


def _duration_delta(left: Obs, right: Obs) -> int | None:
    if (
        not left.duration_ms
        or not right.duration_ms
        or min(left.duration_ms, right.duration_ms) < 0
    ):
        return None
    return abs(left.duration_ms - right.duration_ms)


def _attach(group: Group, obs: Obs, tier: str, index: _GroupIndex | None = None) -> None:
    if obs.provider in group.members and group.members[obs.provider] is not obs:
        return
    group.members[obs.provider] = obs
    if group.linked_keys is not None:
        group.linked_keys.add(obs.key)
    if index is not None:
        index.observe(group, obs)
    if group.tiers.get(obs.provider) == "manual":
        return
    group.tiers[obs.provider] = tier
    if tier == "isrc":
        for provider, member in group.members.items():
            if group.tiers.get(provider) == "manual":
                continue
            if member.isrc and member.isrc == obs.isrc:
                group.tiers[provider] = "isrc"
        return
    if tier == "strict_meta":
        for provider, current in list(group.tiers.items()):
            if current == "unmatched":
                group.tiers[provider] = "strict_meta"


def metadata_relation(
    *,
    artist: str,
    title: str,
    album: str,
    duration_ms: int | None,
    provider: str = "",
    other_provider: str = "",
    other_artist: str,
    other_title: str,
    other_album: str,
    other_duration_ms: int | None,
) -> str:
    """Tier-2 relation between two recordings. ``far`` means it is not the same song."""
    left = _observation(
        RemoteTrack(
            provider=provider,
            catalog_id="",
            artist=artist,
            title=title,
            album=album,
            duration_ms=duration_ms,
        )
    )
    right = _observation(
        RemoteTrack(
            provider=other_provider,
            catalog_id="",
            artist=other_artist,
            title=other_title,
            album=other_album,
            duration_ms=other_duration_ms,
        )
    )
    if not left.norm_artist or not left.norm_title:
        return "far"
    kind = _compare(left, right)
    if kind == "truncated":
        kind = "artist"
    return _REVIEW_REASONS[kind] if kind in {"artist", "recording"} else kind


def _observation(track: RemoteTrack, *, liked: bool = False, in_library: bool = False) -> Obs:
    features = title_features(track.artist, track.title, track.album)
    return Obs(
        provider=track.provider,
        catalog_id=track.catalog_id,
        library_item_id=track.library_item_id,
        isrc=normalize_isrc(track.isrc),
        artist=track.artist or "",
        title=track.title or "",
        album=track.album or "",
        duration_ms=track.duration_ms,
        added_at=track.added_at,
        norm_artist=normalize_text(features.artist),
        inferred_artist=features.artist != track.artist,
        aliases=features.aliases,
        movement_base=features.movement_base,
        roman=features.roman,
        standard_repertoire=features.standard_repertoire,
        credits=features.credits,
        norm_title=features.norm_title,
        norm_album=normalize_album(track.album),
        album_guests=album_guests(track.album),
        credited_album=credited_album_key(track.album),
        tags=features.tags,
        artwork_url=sanitize_artwork_url(track.artwork_url),
        raw=scrub(track.raw_metadata, []),
        explicit=track.explicit,
        content_rating=track.content_rating,
        audio_traits=tuple(track.audio_traits),
        liked=liked,
        in_library=in_library,
    )


def _artwork_for(group: Group) -> str | None:
    for member in _ordered(group):
        if member.artwork_url:
            return member.artwork_url
    return None


def _excluded_group(
    obs: Obs,
    group: Group,
    exclusions: set[tuple[tuple[str, str], tuple[str, str]]],
) -> bool:
    if not exclusions:
        return False
    keys = group.persisted_keys.union(member.key for member in group.members.values())
    if group.linked_keys:
        keys.update(group.linked_keys)
    keys.update((alias.provider, alias.catalog_id) for alias in group.alias_evidence)
    return any(pair_excluded(exclusions, *obs.key, *key) for key in keys)


def _ordered(group: Group) -> list[Obs]:
    return sorted(
        group.members.values(), key=lambda obs: (_RANK.get(obs.provider, 9), obs.catalog_id)
    )


def _retained_library_document(
    conn: sqlite3.Connection, obs: Obs, canonical_id: str
) -> dict | None:
    """Reuse the stored library document when this read only confirmed its owner.

    A coverage row is not a new catalog match. Replacing that document drops
    ``apple_library_only`` and the omission hold that depends on it.
    """
    raw = obs.raw if isinstance(obs.raw, dict) else {}
    if raw.get("retained_coverage") is not True or not valid_library_song_id(obs.catalog_id):
        return None
    rows = conn.execute(
        """
        SELECT canonical_id, raw_json FROM track_provider_bindings
        WHERE provider=? AND catalog_id=? AND status='active'
        """,
        (obs.provider, obs.catalog_id),
    ).fetchall()
    if len(rows) != 1 or rows[0]["canonical_id"] != canonical_id:
        return None
    try:
        prior = json.loads(rows[0]["raw_json"]) if isinstance(rows[0]["raw_json"], str) else None
    except json.JSONDecodeError:
        return None
    if not isinstance(prior, dict) or prior.get("apple_library_only") is not True:
        return None
    return prior


def _public_track(obs: Obs, canonical_id: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        **album_fields(obs.raw),
        **playback_fields(obs.raw),
        "canonical_id": canonical_id,
        "provider": obs.provider,
        "catalog_id": obs.catalog_id,
        "library_item_id": obs.library_item_id,
        "isrc": obs.isrc,
        "artist": obs.artist,
        "title": obs.title,
        "album": obs.album,
        "duration_ms": obs.duration_ms,
        "artwork_url": obs.artwork_url,
        "tags": sorted(obs.tags),
    }
    if obs.raw.get("source_type") in ("local", "upload"):
        payload["source_type"] = obs.raw["source_type"]
    if obs.explicit is not None:
        payload["explicit"] = obs.explicit
    if obs.content_rating is not None:
        payload["content_rating"] = obs.content_rating
    if obs.audio_traits:
        payload["audio_traits"] = list(obs.audio_traits)
    return payload


def _track_id(obs: Obs, *, salt: int = 0) -> str:
    raw = (
        f"{obs.provider}:{obs.catalog_id}"
        if salt == 0
        else f"{obs.provider}:{obs.catalog_id}#{salt}"
    )
    digest = hashlib.sha256(raw.encode()).hexdigest()[:20]
    return f"trk_{digest}"


def _review_id(obs: Obs, reason: str, target_provider: str) -> str:
    raw = f"{obs.provider}:{obs.catalog_id}:{reason}:{target_provider}"
    return "rev_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def _playlist_digest(playlist: RemotePlaylist) -> str:
    raw = f"{playlist.provider}:{playlist.provider_playlist_id}"
    return "pl_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def _existing_ids(
    members: list[RemotePlaylist],
    existing: dict[tuple[str, str], str],
) -> list[str]:
    found: list[str] = []
    for playlist in members:
        canonical_id = existing.get((playlist.provider, playlist.provider_playlist_id))
        if canonical_id and canonical_id not in found:
            found.append(canonical_id)
    return found


def _playlist_id_for(conn: sqlite3.Connection, playlist: RemotePlaylist) -> str | None:
    row = conn.execute(
        """
        SELECT playlist_id FROM playlist_provider_map
        WHERE provider = ? AND provider_playlist_id = ?
        """,
        (playlist.provider, playlist.provider_playlist_id),
    ).fetchone()
    if row is None:
        return None
    return str(row["playlist_id"])


def _snapshot_canonical_ids(conn: sqlite3.Connection, provider: str, scope: str) -> set[str]:
    from music_brain.sync.snapshots import resolve_snapshot_ids

    row = conn.execute(
        """
        SELECT snapshot_json FROM sync_snapshots
        WHERE provider = ? AND scope = ?
        """,
        (provider, scope),
    ).fetchone()
    if row is None:
        return set()
    try:
        payload = json.loads(row["snapshot_json"])
    except json.JSONDecodeError:
        return set()
    if not isinstance(payload, list):
        return set()
    return {cid for cid in resolve_snapshot_ids(conn, provider, payload) if cid}


def _like_row(
    track: RemoteTrack, index: dict[tuple[str, str], str], purchases=None
) -> dict[str, Any]:
    return {
        "catalog_id": track.catalog_id,
        "library_item_id": track.library_item_id,
        "canonical_id": index.get((track.provider, track.catalog_id)),
        **spotify_like_evidence(track, "likes"),
        **(
            {"resolved_purchase": purchases[track.catalog_id]}
            if purchases and track.provider == "apple" and track.catalog_id in purchases else {}
        ),
        **(
            {"like_receipt_unverified": True}
            if track.raw_metadata.get("removal_unverified")
            else {}
        ),
        "artist": track.artist,
        "title": track.title,
    }


def _chunks[T](items: list[T], size: int) -> list[list[T]]:
    return [items[index : index + size] for index in range(0, len(items), size)]
