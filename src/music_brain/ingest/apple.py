"""Local Apple Music snapshot decoding and purchase identity checks."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from music_brain.auth.guard import CredentialsChanged, run_if_current
from music_brain.config import get_settings
from music_brain.db import Database, mark_snapshot_incomplete
from music_brain.ingest.album_context import album_fields, apple_album_fields
from music_brain.ingest.artwork import apple_artwork_url, valid_apple_id
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProgressCb,
    ProviderAuthExpired,
    ProviderIngestionError,
    ProviderRequestError,
    chunks,
)
from music_brain.ingest.models import (
    ApplePlaylistEvidence,
    ProviderDump,
    RemoteTrack,
    apple_audio_traits,
    apple_content_rating,
    valid_library_song_id,
)
from music_brain.ingest.playback import apple_playback, complete_audio_observation
from music_brain.ingest.snapshots import (
    pending_like_handles,
    resolve_snapshot_bindings,
)
from music_brain.matching.normalize import (
    extract_version_tags,
    normalize_isrc,
    normalize_text,
    versions_compatible,
)
from music_brain.secrets_store import SecretsStore

_EQUIVALENT_BATCH = 300
_DURATION_GUARD_MS = 3000
_UPLOAD_DURATION_MS = 500
_CLOUD_STATUS_TITLES = frozenset(
    {"apple music", "error", "matched", "no longer available", "purchased", "removed", "uploaded"}
)


@dataclass
class _CloudStatusRehearsal:
    clone: Database
    primary: Database | None
    generation: str | None
    excluded: set[str] = field(default_factory=set)


_cloud_status_target: ContextVar[_CloudStatusRehearsal | None] = ContextVar(
    "apple_cloud_status_target", default=None
)


def cloud_status_titles(data_dir: Path) -> frozenset[str]:
    if (data_dir / "metadata" / "apple-cloud-status-readonly").is_file():
        return _CLOUD_STATUS_TITLES
    return frozenset()


def cloud_status_exclusions(rows: list, data_dir: Path) -> frozenset[str]:
    """A local title veto only. A name proves neither identity nor song status.

    Veto the whole ID if the same inventory also lists it under a different name.
    """
    titles = cloud_status_titles(data_dir)
    if not titles:
        return frozenset()
    excluded = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("attributes"), dict):
            continue
        remote = row.get("id")
        if isinstance(remote, str) and remote:
            if _text(row["attributes"].get("name")).casefold() in titles:
                excluded.add(remote)
    return frozenset(excluded)


@contextmanager
def guard_cloud_status_rehearsal(
    clone: Database, db: Database | None, generation: str | None
) -> Iterator[set[str]]:
    """Carry every title veto through confirmation. Only apply has a primary DB."""
    target = _CloudStatusRehearsal(clone, db, generation)
    token = _cloud_status_target.set(target)
    try:
        yield target.excluded
    finally:
        _cloud_status_target.reset(token)


async def hold_cloud_status_playlists(
    db: Database,
    store: SecretsStore,
    generation: str | None,
    excluded: frozenset[str],
    *,
    inventory_only: bool = False,
) -> None:
    """A listed reserved ID vetoes cached writes even if later requests fail."""
    target = _cloud_status_target.get()
    if target and db in (target.clone, target.primary):
        if generation != target.generation:
            raise CredentialsChanged()
        db = target.primary or db
    else:
        target = None
        if inventory_only:
            return

    def commit(_current):
        if target:
            target.excluded.update(excluded)
        with db.transaction(immediate=True) as conn:
            for (pid,) in conn.execute(
                "SELECT playlist_id FROM playlist_provider_map WHERE provider='apple' "
                "AND provider_playlist_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(excluded)),),
            ):
                mark_snapshot_incomplete(conn, "apple", f"playlist:{pid}")
                mark_snapshot_incomplete(conn, "apple", f"live:playlist:{pid}")

    await run_if_current(
        provider="apple", store=store, expected_generation=generation, commit=commit
    )


def load_apple_upload_ids(data_dir: Path | None = None) -> frozenset[str]:
    """Read one private, exact handle list per observation. Only absence opts out."""
    path = (data_dir or get_settings().data_dir) / "apple-upload-ids.json"
    try:
        ids = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError, RecursionError):
        raise ProviderIngestionError("Cannot read apple-upload-ids.json.") from None
    if not isinstance(ids, list) or not all(valid_library_song_id(item) for item in ids):
        raise ProviderIngestionError("apple-upload-ids.json must list Apple library song IDs.")
    return frozenset(ids)


def invalidate_cached_scope(db: Database, scope: str, *, remote_playlist: bool = False) -> None:
    """Keep an incomplete observation even if a subsequent read or the job fails."""
    with db.transaction() as conn:
        if remote_playlist:
            row = conn.execute(
                "SELECT playlist_id FROM playlist_provider_map "
                "WHERE provider='apple' AND provider_playlist_id=?",
                (scope,),
            ).fetchone()
            if row is None:
                return
            scope = f"playlist:{row[0]}"
        mark_snapshot_incomplete(conn, "apple", scope)


class LikeIdentityClaims:
    """Only evidence against releasing an interrupted request, never membership."""

    def __init__(
        self,
        db: Database,
        *,
        persist: Callable[[set[tuple[str, str]]], Awaitable[None]] | None = None,
    ):
        self.handles = pending_like_handles(db, "apple")
        self.pairs: set[tuple[str, str]] = set()
        self._persist = persist
        self._saved: set[tuple[str, str]] = set()
        self._purchases: dict[str, list] = defaultdict(list)
        self._known: dict[str, EquivalentSong] = {}

    def observe(self, rows: list) -> None:
        if not self.handles:
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes")
            play = attrs.get("playParams") if isinstance(attrs, dict) else None
            play_id = play.get("id") if isinstance(play, dict) else None
            if any(isinstance(h, str) and h in self.handles for h in (row.get("id"), play_id)):
                # A conflicting claim survives even when the decoded song
                # correctly withholds its handle from append and deletion logic.
                # Pins affect membership only. Keep raw conflicts for pending writes.
                song = _playlist_song(row, self._known)
                self.pairs.update(
                    (catalog, h) for h in song.handles & self.handles for catalog in song.catalogs
                )
                if song.skipped_reason == "unresolved_purchases" and isinstance(play, dict):
                    purchased = _purchased_id(play)
                    if purchased and purchased not in self._known:
                        self._purchases[purchased].append(row)

    async def verified(self, songs: dict[str, EquivalentSong]) -> None:
        # A validated batch and a disputed Likes row can arrive in either order.
        # Replay only the matching rows through the normal recording checks.
        self._known.update(songs)
        for purchased in self._purchases.keys() & songs.keys():
            self.observe(self._purchases.pop(purchased))
        await self.save()

    async def save(self) -> None:
        # Live reads publish through the guarded planner. An audit might never
        # return a dump, so persist new conflicts before its next request.
        if self._persist and (new := self.pairs - self._saved):
            await self._persist(new)
            self._saved.update(new)


async def fetch_apple_dump(
    store: SecretsStore,
    db: Database,
    progress_cb: ProgressCb = None,
) -> ProviderDump:
    raise ConnectorNotIncluded()


def favorite_purchase_tracks(db, rows, coverage, resolver, upload_ids):
    """Retry a mapped system playlist for Favorites only. Never change playlist evidence."""
    from music_brain.sync.apple_uploads import purchase_favorites, upload_owners

    if not coverage or coverage.unreadable or not coverage.known_uploads:
        return None
    reserved = coverage.known_uploads.intersection(
        row["id"] for row in rows if isinstance(row, dict) and valid_library_song_id(row.get("id"))
    )
    if not reserved or reserved & (coverage.ambiguous_handles | coverage.retained_uploads.keys()):
        return None
    preview = replace(coverage, known_uploads=coverage.known_uploads - reserved)
    resolved = resolver.known(playlist_purchase_ids(rows, upload_ids=upload_ids))
    observed, evidence = decode_playlist(
        rows, Counter(), equivalents=resolved, coverage=preview, upload_ids=upload_ids,
    )
    if not evidence.membership_complete:
        return None
    with db.connect() as conn:
        proven = purchase_favorites(conn, {"likes": observed}, upload_owners(conn))
    verified = {t.library_item_id for t in proven.values() if t is not None}
    return observed if reserved <= verified else None


def _purchase_rating_matches(attrs):
    return (
        all(attrs.get(key, False) is False for key in ("explicit", "isExplicit", "is_explicit"))
        and all(
            key not in attrs or apple_content_rating({"contentRating": attrs[key]})[1] == "clean"
            for key in ("contentRating", "content_rating")
        )
    )


def _exact_purchase_labels(attrs, track):
    from music_brain.matching.ytm_upload_inventory import _literal

    return (
        type(attrs.get("durationInMillis")) is int
        and attrs["durationInMillis"] == track.duration_ms
        and _literal(attrs.get("artistName")) == _literal(track.artist)
        and _literal(attrs.get("name")) == _literal(track.title)
        and _literal(attrs.get("albumName")) == _literal(track.album)
        and ("isrc" not in attrs or normalize_isrc(attrs["isrc"]) == normalize_isrc(track.isrc))
        and _purchase_rating_matches(attrs)
    )


def _purchase_claim(value):
    """Normalize potential conflicts only. Positive proof still needs the exact typed IDs."""
    if isinstance(value, str):
        return value.strip()
    if type(value) is int or (type(value) is float and value.is_integer()):
        return str(int(value))
    return None


def verified_favorite_purchases(db, library, system_rows, system_tracks, resolver):
    """Require one intact physical purchase in each raw source, before Favorite deduplication."""
    from music_brain.sync.apple_uploads import purchase_favorites, upload_owners

    library.verified_purchases.clear()
    direct = {}
    with db.connect() as conn:
        proof = purchase_favorites(
            conn, {"likes": system_tracks}, upload_owners(conn), direct=direct
        )
    if not proof and not direct:
        return True
    if None in proof.values():
        return False
    all_tracks = proof | direct
    handles = {t.library_item_id: t for t in all_tracks.values()}
    purchases = {t.raw_metadata["resolved_purchase"]: t for t in proof.values()}
    resolved = resolver.known(list(purchases)) if purchases else {}
    for purchased, track in purchases.items():
        song = resolved.get(purchased)
        if (
            not song or song.ref_id != track.catalog_id
            or not _purchase_rating_matches(song.resource)
            or not _exact_purchase_labels(song.resource["attributes"], track)
        ):
            return False
    purchases.update({t._apple_purchase_id: t for t in direct.values()})
    if len(handles) != len(all_tracks) or len(purchases) != len(all_tracks):
        return False
    # An ID in the wrong role still disputes the purchase, even if that
    # claim would disappear when the other row is decoded.
    reserved = all_tracks.keys() | handles.keys() | purchases.keys()
    for rows in (library.raw_rows, system_rows):
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes")
            play = attrs.get("playParams") if isinstance(attrs, dict) else None
            play = play if isinstance(play, dict) else {}
            handle = row.get("id")
            _, catalogs = _catalog_claims(row, play)
            claims = (handle, play.get("id"), play.get("purchasedId"), *catalogs)
            if not any(_purchase_claim(value) in reserved for value in claims):
                continue
            purchased = _purchased_id(play)
            track = purchases.get(purchased)
            if (
                not track or track.library_item_id != handle or handle in seen
                or play.get("id") != handle or str(play.get("purchasedId")) != purchased
                or (track.catalog_id in direct and (
                    play.get("catalogId") != track.catalog_id
                    or play.get("purchasedId") != purchased
                ))
                or not _exact_purchase_labels(attrs, track)
                or _playlist_song(row, resolved, upload_ids=library.upload_ids).track != track
            ):
                return False
            seen.add(handle)
        if seen != handles.keys():
            return False
    library.verified_purchases.update(proof)
    # Keep the two-source check local to this read. A decoded playlist row
    # alone cannot lift the direct purchase veto in a plan or audit.
    for track in direct.values():
        track._verified_apple_purchase = (
            track.catalog_id, track.library_item_id, track._apple_purchase_id
        )
    return True


@dataclass
class SongCollection:
    tracks: list[RemoteTrack] = field(default_factory=list)
    unresolved_purchases: set[str] = field(default_factory=set)
    unavailable: bool = False
    unresolved_favorite: bool = False
    # Rating identities only. They do not establish current library membership.
    favorite_handles: dict[str, str] = field(default_factory=dict)
    upload_ids: frozenset[str] = frozenset()
    raw_rows: list = field(default_factory=list, repr=False)
    # Rebuilt for each system playlist check. Only used to compare Favorites.
    verified_purchases: dict[str, RemoteTrack] = field(default_factory=dict, init=False, repr=False)

    @property
    def complete(self) -> bool:
        return not self.unavailable and not self.unresolved_purchases

    @property
    def library_ids(self) -> list[str]:
        current = [t.library_item_id for t in self.tracks if t.library_item_id]
        extra = self.unresolved_purchases | self.favorite_handles.keys()
        return current + sorted(extra.difference(current))


def decode_songs(
    rows: list, skipped: Counter[str], *, upload_ids: frozenset[str] | None = None,
    db: Database | None = None,
) -> SongCollection:
    if upload_ids is None:
        upload_ids = load_apple_upload_ids()
    collection = SongCollection(upload_ids=upload_ids, raw_rows=rows)
    counts = Counter()
    ignored = set()
    for row in rows:
        before = counts["local_uploads"]
        track = _library_track(row, counts, collection.unresolved_purchases, upload_ids=upload_ids)
        if track is not None:
            collection.tracks.append(track)
        elif counts["local_uploads"] > before:
            ignored.add(row["id"])
    collection.unavailable = bool(counts["unavailable"])
    if db and ignored:
        # A previously purchased file can lose purchasedId and look just like
        # an ignored upload. The same handle still vetoes an empty library.
        from music_brain.sync.apple_uploads import claimed_purchases

        with db.connect() as conn:
            collection.unavailable |= any(
                handle in ignored for _, handle in claimed_purchases(conn, include_public=True)
            )
    skipped.update(counts)
    return collection


@dataclass
class Ratings:
    loved: set[str] = field(default_factory=set)
    unknown: set[str] = field(default_factory=set)
    rows: list = field(default_factory=list)
    # A partial page can disprove an unlike but never complete a ratings batch.
    partial_rows: list = field(default_factory=list)
    partial_loved: set[str] = field(default_factory=set)
    checked: set[str] = field(default_factory=set)

    def observe_partial(self, batch: list[str], rows: list) -> None:
        values = defaultdict(set)
        for row in rows:
            attributes = row.get("attributes") if isinstance(row, dict) else None
            value = attributes.get("value") if isinstance(attributes, dict) else None
            if isinstance(row, dict) and row.get("id") in batch:
                values[row["id"]].add(value if type(value) is int else None)
        self.partial_loved.update(key for key, seen in values.items() if seen == {1})


def favorite_candidates(db: Database, library: SongCollection) -> list[RemoteTrack]:
    # Previously observed favorites can still be catalog-rated outside the library.
    # A timed-out PUT may be missing from both snapshots. Check the requested
    # rating and the current Apple binding of any song awaiting agreement.
    with db.connect() as conn:
        # A Favorite outside today's library may have only its old library handle.
        # Check the same recording the planner will use as the removal baseline.
        # A peer write can fail after both snapshots have advanced. Keep the
        # exact source of that loss in the ratings read until the retry settles.
        saved = conn.execute("""
            SELECT DISTINCT json_extract(e.value,'$.catalog_id'),
                            json_extract(e.value,'$.library_item_id')
            FROM sync_snapshots s, json_each(s.snapshot_json) e
            WHERE s.provider='apple' AND s.scope IN ('likes','live:likes') AND e.type='object'
            UNION ALL
            SELECT DISTINCT m.catalog_id, p.prior_json->>'$[0].library_item_id'
            FROM pending_removal_evidence p
            JOIN track_provider_bindings m ON m.provider='apple' AND m.status='active'
                AND m.catalog_id=p.prior_json->>'$[0].catalog_id'
                AND m.canonical_id=COALESCE(p.prior_json->>'$[0].binding_canonical_id',
                                            p.canonical_id)
            JOIN tracks t ON t.canonical_id=m.canonical_id
            WHERE p.source='apple' AND p.source_scope='likes' AND p.source_remote IS NULL
                AND json_valid(p.prior_json) AND json_array_length(p.prior_json)=1
                AND p.prior_json->>'$[0].canonical_id'=p.canonical_id
                AND json_type(p.prior_json,'$[0].catalog_id')='text'
                AND m.catalog_id NOT GLOB '*[^0-9]*' AND length(m.catalog_id) BETWEEN 4 AND 16
                AND COALESCE(t.source_type,'') NOT IN ('upload','local')
            UNION ALL
            SELECT physical_catalog_id, NULL FROM shared_like_resolutions
            WHERE provider='apple' AND scope='likes'
            UNION ALL
            SELECT physical_catalog_id, library_item_id FROM pending_like_sources
            WHERE provider='apple' AND scope='likes'
            UNION ALL
            SELECT catalog_id, NULL FROM pending_like_writes
            WHERE provider='apple' AND scope='likes'
            UNION ALL
            SELECT c.physical_catalog_id, NULL FROM pending_like_writes w
            JOIN like_fallback_claims c ON c.logical_canonical_id=w.canonical_id
            WHERE c.provider='apple'
            UNION ALL
            SELECT m.catalog_id, NULL FROM (
                SELECT canonical_id FROM pending_like_writes
                UNION SELECT alias_id FROM pending_like_aliases
            ) w
            JOIN track_provider_bindings m USING(canonical_id)
            WHERE m.provider='apple' AND m.status='active' AND m.catalog_id NOT LIKE 'i.%'
        """)
        library.favorite_handles.clear()
        library.unresolved_favorite = False
        catalogs, handles = [], []

        for catalog, handle in saved:
            if valid_library_song_id(catalog) or (not catalog and handle):
                handles.append({"catalog_id": catalog, "library_item_id": handle})
            elif isinstance(catalog, str) and catalog:
                catalogs.append(catalog)
                if valid_library_song_id(handle) and valid_apple_id(catalog):
                    if (
                        handle in library.upload_ids
                        or library.favorite_handles.setdefault(handle, catalog) != catalog
                    ):
                        library.unresolved_favorite = True
        # A legacy handle alone can resolve an exact catalog rating, but was
        # never observed together with that recording as a library rating ID.
        resolved = resolve_snapshot_bindings(conn, "apple", handles, require_recording=True)
        library.unresolved_favorite |= any(not catalog for _, catalog in resolved)
        catalogs.extend(catalog for _, catalog in resolved if catalog)
        prior = conn.execute("""
            SELECT p.value, m.raw_json, m.id < 0, t.display_artist, t.display_title,
                   t.display_album, t.duration_ms
            FROM json_each(?) p LEFT JOIN track_provider_bindings m
                ON m.provider='apple' AND m.catalog_id=p.value
            LEFT JOIN tracks t USING(canonical_id)
        """, (json.dumps(catalogs),)).fetchall()
    # Keep an out-of-library rating address on the candidate so a positive
    # can also revoke the retry if the following catalog page fails. Never
    # choose between two old handles for the same catalog recording.
    prior_handles = {}
    for handle, catalog in library.favorite_handles.items():
        if prior_handles.setdefault(catalog, handle) != handle:
            library.unresolved_favorite = True
    candidates = library.tracks.copy()
    existing = {t.catalog_id for t in candidates}
    for catalog_id, raw, alias, artist, title, album, duration in prior:
        if catalog_id in existing:
            continue
        existing.add(catalog_id)
        # A catalog rating contains no track metadata. Keep previously observed
        # metadata for that exact recording.
        try:
            data = json.loads(raw) if raw else {}
            if alias and isinstance(data, dict):
                # Old recording payloads may hold only a subset of public fields.
                data.setdefault("provider", "apple")
                data.setdefault("catalog_id", catalog_id)
            stored = RemoteTrack.model_validate(data)
        except (ValidationError, json.JSONDecodeError):
            stored = None
        if not stored or stored.provider != "apple" or stored.catalog_id != catalog_id:
            stored = None
        if alias:
            # A rating confirms membership only. Canonical metadata describes
            # the primary and cannot attest to an alternate edition's identity.
            stored = stored or RemoteTrack(provider="apple", catalog_id=catalog_id)
            stored.raw_metadata = {"rating_only": True}
        if stored:
            stored.library_item_id = prior_handles.get(catalog_id)
            candidates.append(stored)
        else:
            candidates.append(
                RemoteTrack(
                    provider="apple",
                    catalog_id=catalog_id,
                    library_item_id=prior_handles.get(catalog_id),
                    artist=artist or "",
                    title=title or "",
                    album=album or "",
                    duration_ms=duration,
                )
            )
    return candidates


def _favorite_copy(existing: RemoteTrack, incoming: RemoteTrack, *, playlist: bool, copies):
    """Keep the rating address and one intact observation of the same catalog song."""
    def projected(track):
        return track.raw_metadata.get("rating_only") or track.raw_metadata.get("retained_coverage")

    def fields(track):
        return set(album_fields(track.raw_metadata)) | {
            name for name in ("artist", "title", "album", "duration_ms", "isrc", "explicit")
            if getattr(track, name) not in (None, "")
        }

    preferred, other = incoming, existing
    if playlist and existing.library_item_id:
        preferred, other = existing, incoming
    if any(t.raw_metadata.get("source_type") in ("upload", "local") for t in (preferred, other)):
        return preferred.model_copy(update={
            "raw_metadata": {**preferred.raw_metadata, "copy_conflict": True},
        })
    if projected(other):
        return preferred
    if projected(preferred):
        # A historical rating address contributes no current catalog claims.
        chosen, facts = other, {}
    else:
        facts = copies.merge(existing, existing.raw_metadata, incoming)
        chosen = preferred
        first, second = fields(preferred), fields(other)
        if first < second or (
            first == second and complete_audio_observation(other, other.raw_metadata)
            and not complete_audio_observation(preferred, preferred.raw_metadata)
        ):
            chosen = other
        # Neither fragment can safely stand in for the other. Never fill in
        # missing labels from another row to make a new automatic match.
        if first - second and second - first:
            facts["copy_conflict"] = True
    raw = dict(chosen.raw_metadata)
    if "_copy_duration_bounds" in facts:
        raw["_copy_duration_bounds"] = facts["_copy_duration_bounds"]
    if facts.get("copy_conflict"):
        raw["copy_conflict"] = True
    if facts.get("media") in ("unknown", "video"):
        raw["media"] = facts["media"]
    if facts.get("is_playable") is False:
        raw["is_playable"] = False
    if "library_id" in raw:
        raw["library_id"] = preferred.library_item_id
    return chosen.model_copy(update={
        "library_item_id": preferred.library_item_id, "raw_metadata": raw,
    })


def resolve_favorites(
    library: SongCollection,
    candidates: list[RemoteTrack],
    library_ratings: Ratings,
    catalog_ratings: Ratings,
    system: list[RemoteTrack],
) -> list[RemoteTrack] | None:
    if library.unavailable or library.unresolved_favorite:
        return None
    # A library rating identifies a library item, not a catalog edition. If
    # today's two sources disagree about its identity, membership is ambiguous.
    catalog_by_library = library.favorite_handles.copy()
    for track in (*library.tracks, *system):
        library_id = track.library_item_id
        if not library_id:
            continue
        if catalog_by_library.setdefault(library_id, track.catalog_id) != track.catalog_id:
            return None
    # Ratings and the system playlist are independent positive sources.
    # Require positive corroboration for candidates in any unreadable batch.
    from music_brain.matching.matcher import CopyObservations

    copies = CopyObservations()
    liked_by_catalog = {}

    def add(track, *, playlist=False):
        existing = liked_by_catalog.get(track.catalog_id)
        if existing is not None:
            track = _favorite_copy(existing, track, playlist=playlist, copies=copies)
        liked_by_catalog[track.catalog_id] = track

    current_handles = {t.library_item_id for t in library.tracks}
    for track in candidates:
        if (
            track.library_item_id in library_ratings.loved
            and track.library_item_id not in library.unresolved_purchases
        ):
            add(track)
        elif track.catalog_id in catalog_ratings.loved:
            # A catalog rating alone cannot resurrect a stale library handle.
            if track.library_item_id and track.library_item_id not in current_handles:
                update = {"library_item_id": None}
                purchase = library.verified_purchases.get(track.catalog_id)
                if (
                    purchase is not None and purchase.library_item_id == track.library_item_id
                    and purchase.explicit is None and track.explicit is False
                    and track.content_rating is None and not track.raw_metadata
                ):
                    # This rating only confirms membership. The saved file's
                    # False is not a current observation of the equivalent.
                    update["explicit"] = None
                track = track.model_copy(update=update)
            add(track)
    for track in system:
        add(track, playlist=True)
        if verified := getattr(track, "_verified_apple_purchase", None):
            liked_by_catalog[track.catalog_id]._verified_apple_purchase = verified
    verified_catalog = liked_by_catalog.keys()
    verified_library = {t.library_item_id for t in system} | {
        t.library_item_id for t in library.tracks if t.catalog_id in verified_catalog
    }
    verified_library.update(
        handle for handle, catalog in library.favorite_handles.items()
        if catalog in verified_catalog and handle not in library.unresolved_purchases
    )
    # A successful sparse response checks every requested ID, including an
    # unrated one. A missing query, failed page or disputed rating cannot.
    if {t.catalog_id for t in candidates} - catalog_ratings.checked - verified_catalog:
        return None
    if set(library.library_ids) - library_ratings.checked - verified_library:
        return None
    if library_ratings.loved - verified_library:
        return None
    return list(liked_by_catalog.values())


@dataclass(frozen=True)
class EquivalentSong:
    """One current catalog song joined from ``meta.filters.equivalents`` by id."""

    catalog_id: str
    ref_id: str  # Preserve the untrimmed reference for private purchase proof.
    isrc: str
    artist: str
    title: str
    album: str
    duration_ms: int
    disc: int | None
    track: int | None
    resource: dict[str, Any]


class _EquivalentSongs(dict):
    """Keep an explicit empty result distinct from a rejected catalog reference."""

    def __init__(self, songs, empty):
        super().__init__(songs)
        self.empty = frozenset(empty)


class PurchaseEquivalents:
    """Request-scoped cache for Apple's purchased-id equivalent catalog songs.

    A failed or malformed response is not cached as an empty catalog. Callers
    hold the playlist instead of treating the purchase as absent.
    """

    def __init__(
        self,
        fetch: Callable[[list[str]], Awaitable[dict[str, Any]]],
        *,
        like_claims: LikeIdentityClaims | None = None,
    ) -> None:
        self._fetch = fetch
        self._like_claims = like_claims
        self._known: dict[str, EquivalentSong | None] = {}
        self._empty: set[str] = set()
        self._failed: set[str] = set()

    async def lookup(self, purchased_ids: list[str]) -> dict[str, EquivalentSong] | None:
        wanted = list(dict.fromkeys(purchased_ids))
        if not wanted:
            return {}
        if any(identifier in self._failed for identifier in wanted):
            return None
        missing = [identifier for identifier in wanted if identifier not in self._known]
        for batch in chunks(missing, _EQUIVALENT_BATCH):
            try:
                body = await self._fetch(batch)
            except ProviderAuthExpired:
                raise
            except ProviderRequestError as exc:
                if exc.status == 429:
                    raise
                self._failed.update(batch)
                return None
            parsed = parse_equivalent_songs(body, batch)
            if parsed is None:
                self._failed.update(batch)
                return None
            self._known.update(parsed)
            self._empty.update(parsed.empty)
            if self._like_claims and self._like_claims.handles:
                await self._like_claims.verified(self.known(batch))
        return self.known(wanted)

    def known(self, wanted: list[str]) -> dict[str, EquivalentSong]:
        """Only identities from successfully validated equivalent batches."""
        songs = {
            identifier: song
            for identifier in wanted
            if (song := self._known.get(identifier)) is not None
        }
        return _EquivalentSongs(songs, self._empty.intersection(wanted))


def parse_equivalent_songs(
    body: object, purchased_ids: list[str]
) -> _EquivalentSongs | None:
    """Join each purchased id to its data resource by id.

    Array position is not an identity. A purchased id is never itself the
    current catalog id unless the equivalent ref says so. ``None`` for an id
    means the successful response did not uniquely identify one song. A
    ``None`` return means the body cannot be trusted at all.
    """
    if not isinstance(body, dict) or body.get("errors"):
        return None
    data = body.get("data")
    meta = body.get("meta")
    filters = meta.get("filters") if isinstance(meta, dict) else None
    equivalents = filters.get("equivalents") if isinstance(filters, dict) else None
    if not isinstance(data, list) or not isinstance(equivalents, dict):
        return None
    by_id: dict[str, dict[str, Any]] = {}
    for row in data:
        if not isinstance(row, dict):
            return None
        identifier = row.get("id")
        if not isinstance(identifier, str) or not identifier.strip() or identifier in by_id:
            return None
        by_id[identifier] = row
    songs = {
        purchased_id: _one_equivalent(equivalents.get(purchased_id), by_id)
        for purchased_id in purchased_ids
    }
    return _EquivalentSongs(songs, (k for k in purchased_ids if equivalents.get(k) == []))


def playlist_purchase_ids(rows: list, *, upload_ids: frozenset[str] | None = None) -> list[str]:
    """Purchased ids the playlist decoder cannot already identify."""
    if upload_ids is None:
        upload_ids = load_apple_upload_ids()
    found: list[str] = []
    for row in rows:
        song = _playlist_song(row, upload_ids=upload_ids)
        if song.track is not None or song.skipped_reason != "unresolved_purchases":
            continue
        attrs = row.get("attributes") if isinstance(row, dict) else None
        play = attrs.get("playParams") if isinstance(attrs, dict) else None
        purchased = _purchased_id(play) if isinstance(play, dict) else None
        if purchased:
            found.append(purchased)
    return list(dict.fromkeys(found))


def select_favorite_playlists(
    rows: list, *, excluded: frozenset[str] = frozenset()
) -> list[dict[str, Any]] | None:
    """System Favorite Songs playlists. ``None`` when more than one carries the tag."""
    tagged: list[str] = []
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        identifier = row.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in excluded:
            continue
        if _is_tagged_favorite(row):
            tagged.append(identifier)
        if identifier not in seen and _is_favorite_playlist(row):
            seen.add(identifier)
            chosen.append(row)
    if len(set(tagged)) > 1:
        return None
    return chosen


def saved_storefront(db: Database) -> str | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT storefront FROM provider_accounts WHERE provider='apple'"
        ).fetchone()
    if row is None or not isinstance(row[0], str):
        return None
    return _storefront_id(row[0])


def _storefront_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) == 2 and text.isalpha():
        return text
    return None


def _one_equivalent(refs: object, by_id: Mapping[str, dict[str, Any]]) -> EquivalentSong | None:
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict):
        return None
    ref = refs[0]
    if ref.get("type") != "songs":
        return None
    identifier = ref.get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        return None
    resource = by_id.get(identifier.strip())
    if not isinstance(resource, dict) or resource.get("type") != "songs":
        return None
    if resource.get("id") != identifier.strip():
        return None
    attributes = resource.get("attributes") if isinstance(resource.get("attributes"), dict) else {}
    isrc = normalize_isrc(_text(attributes.get("isrc")) or None)
    artist = _text(attributes.get("artistName"))
    title = _text(attributes.get("name"))
    album = _text(attributes.get("albumName"))
    duration = attributes.get("durationInMillis")
    if (
        not isrc
        or not artist
        or not title
        or not album
        or type(duration) is not int
        or duration <= 0
    ):
        return None
    return EquivalentSong(
        catalog_id=identifier.strip(),
        ref_id=identifier,
        isrc=isrc,
        artist=artist,
        title=title,
        album=album,
        duration_ms=duration,
        disc=_positive_int(attributes.get("discNumber")),
        track=_positive_int(attributes.get("trackNumber")),
        resource=resource,
    )


def _equivalent_matches_library(attributes: dict, song: EquivalentSong) -> bool:
    """Variant guard between the immutable library row and the equivalent resource."""
    artist = _text(attributes.get("artistName"))
    title = _text(attributes.get("name"))
    album = _text(attributes.get("albumName"))
    duration = attributes.get("durationInMillis")
    if (
        not artist
        or not title
        or not album
        or type(duration) is not int
        or abs(duration - song.duration_ms) > _DURATION_GUARD_MS
    ):
        return False
    if normalize_text(artist) != normalize_text(song.artist):
        return False
    if normalize_text(album) != normalize_text(song.album):
        return False
    base, tags = extract_version_tags(title, album)
    other_base, other_tags = extract_version_tags(song.title, song.album)
    if normalize_text(base) != normalize_text(other_base) or not versions_compatible(
        tags, other_tags
    ):
        return False
    row_isrc = normalize_isrc(_text(attributes.get("isrc")) or None)
    if row_isrc and row_isrc != song.isrc:
        return False
    for key, official in (("discNumber", song.disc), ("trackNumber", song.track)):
        observed = _positive_int(attributes.get(key))
        if observed is not None and official is not None and observed != official:
            return False
    return True


def _purchased_id(play: Mapping[str, Any]) -> str | None:
    value = play.get("purchasedId")
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(character in text for character in ",&#?"):
        return None
    return text


def _positive_int(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


class _HoldCoverage:
    """A playlist read must stop before it changes saved ownership."""


_HOLD = _HoldCoverage()


@dataclass(frozen=True, slots=True)
class PurchaseOccurrence:
    """An in-memory witness for a single already mapped Apple purchase."""

    playlist_id: str
    remote_id: str
    item_id: str
    canonical_id: str
    handle: str
    # A still-ambiguous append can corroborate presence only at its saved slot.
    position: int | None = None


@dataclass(frozen=True)
class PriorOwner:
    """One saved playlist occurrence and the recording it already names."""

    item_id: int
    catalog_id: str
    isrc: str
    artist: str
    title: str
    album: str
    duration_ms: int | None
    shared: bool
    display_artist: str
    display_title: str
    display_album: str
    display_duration_ms: int | None
    library_item_id: str | None = None
    purchase: PurchaseOccurrence | None = None


@dataclass(frozen=True, slots=True)
class _CatalogAppend:
    """A retained numeric append. Neither receipt supplies a current handle."""

    playlist_id: str
    remote_id: str
    canonical_id: str
    position: int
    owner: PriorOwner
    binding_id: int
    mapped: str
    purchased: bool
    live: str = field(repr=False)
    audit: str = field(repr=False)


def retained_purchase_row(track: RemoteTrack) -> dict | None:
    """Preserve the bare receipt of a revalidated, catalog-bound purchase."""
    proof = getattr(track, "_apple_catalog_append", None)
    if isinstance(proof, _CatalogAppend) and proof.purchased:
        return json.loads(proof.live)
    return None


@dataclass
class PlaylistCoverage:
    """Prior owners that a paired playlist read may reuse, and nothing broader."""

    owners: list[PriorOwner] = field(default_factory=list)
    strong_handles: dict[str, PriorOwner] = field(default_factory=dict)
    ambiguous_handles: set[str] = field(default_factory=set)
    omitted_catalogs: dict[str, set[str]] = field(default_factory=dict)
    unreadable: bool = False
    # A saved upload occurrence cannot corroborate a purchase or a catalog claim.
    retained_uploads: dict[str, PriorOwner] = field(default_factory=dict)
    known_uploads: frozenset[str] = frozenset()
    file_purchases: frozenset[str] = frozenset()
    expected_purchases: set[str] = field(default_factory=set)
    # A historical handle can veto a different equivalent. It never identifies
    # an owner, a private file or a removable occurrence.
    append_catalogs: dict[str, _CatalogAppend] = field(default_factory=dict)
    library_aliases: set[str] = field(default_factory=set)

    def retains_catalog(self, track: RemoteTrack, *, position: int | None = None) -> bool:
        """Recheck a previously decoded catalog fallback against its current owner."""
        handle, raw = track.library_item_id, track.raw_metadata
        if (
            self.unreadable or not valid_library_song_id(handle)
            or handle in self.known_uploads
        ):
            return False
        proof = getattr(track, "_apple_catalog_append", None)
        if proof is not None or raw.get("retained_append"):
            return (
                isinstance(proof, _CatalogAppend) and self.append_catalogs.get(handle) == proof
                and type(position) is int and proof.position == position
                and proof.owner.catalog_id == track.catalog_id
                and track.model_dump_json() == getattr(track, "_apple_append_observation", None)
                and _recording_matches(proof.owner, track)
            )
        if handle in self.ambiguous_handles:
            return False
        owner = self.strong_handles.get(handle)
        if not (
            owner is not None and owner.catalog_id == track.catalog_id
            and valid_apple_id(track.catalog_id)
            and raw.get("catalog_id") == track.catalog_id and raw.get("library_id") == handle
            and raw.get("retained_coverage") is True and raw.get("removal_unverified") is True
            and raw.get("source_type") not in ("upload", "local")
            and not raw.get("apple_library_only") and not raw.get("pinned_upload")
        ):
            return False
        if "resolved_purchase" in raw:
            return (
                isinstance(raw["resolved_purchase"], str) and bool(raw["resolved_purchase"])
                and _recording_matches(owner, track)
            )
        # The emitted catalog clock can differ from the actual upload clock.
        # Recheck both the upload's original labels and the saved recording.
        emitted = (track.artist, track.title, track.album, track.duration_ms)
        return (
            owner.shared and _upload_matches(owner, getattr(track, "_apple_upload_match", {}))
            and _emitted_coverage(owner) == emitted and (owner.isrc or None) == track.isrc
        )

    def purchase_catalog(self, handle: str, song: EquivalentSong) -> str | _HoldCoverage | None:
        """Prior catalog to report, ``None`` to keep the official equivalent, or hold."""
        if self.unreadable:
            return _HOLD
        if handle in self.ambiguous_handles:
            proof = self.append_catalogs.get(handle)
            if (
                proof is None or proof.owner.catalog_id != song.catalog_id
                or song.ref_id != song.catalog_id or handle in self.strong_handles
                or not _recording_matches(proof.owner, song)
            ):
                return _HOLD
        bound = self.strong_handles.get(handle)
        if bound is not None:
            if bound.catalog_id == song.catalog_id or _recording_matches(bound, song):
                return bound.catalog_id
            return _HOLD
        if self.omitted_catalogs.get(song.isrc, set()) - {song.catalog_id}:
            return _HOLD
        if any(
            owner.catalog_id != song.catalog_id and _recording_matches(owner, song)
            for owner in self.owners
        ):
            return _HOLD
        return None

    def upload_owner(self, handle: str, attributes: dict) -> PriorOwner | _HoldCoverage | None:
        """Saved owner for this upload handle, or hold when a catalog match is only partial.

        A library-song binding (``i.xxxx`` stored as the catalog id) matches its
        handle directly. Minor metadata drift must not turn that into an unverified hold.
        Catalog-bound owners still require ``_upload_matches``.
        """
        if self.unreadable or handle in self.ambiguous_handles:
            return _HOLD
        bound = self.strong_handles.get(handle)
        if bound is not None:
            if _bound_library_song(bound, handle):
                return bound
            if bound.shared and _upload_matches(bound, attributes):
                return bound
            return _HOLD
        library_owners = [owner for owner in self.owners if _bound_library_song(owner, handle)]
        # Two playlist rows of one bound library song are still that song.
        unique_catalogs = {owner.catalog_id for owner in library_owners}
        if len(unique_catalogs) == 1:
            return library_owners[0]
        if len(unique_catalogs) > 1:
            return _HOLD
        if any(owner.shared and _upload_matches(owner, attributes) for owner in self.owners):
            return _HOLD
        return None


def library_song_occurrence(
    conn, playlist_id: str, remote_id: str, catalog: str, canonical: object
) -> int | None:
    """The playlist row a compound handle names when a snapshot has no item id.

    Audit snapshots can store ``catalog_id`` ``i.*`` with a blank library handle.
    The occurrence is ``{playlist}:{position}:{catalog}`` or ``{playlist}:{library}``.
    """
    if (
        not remote_id
        or not valid_library_song_id(catalog)
        or not isinstance(canonical, str)
        or not canonical
    ):
        return None
    rows = conn.execute(
        """
        SELECT i.id, m.provider_item_id
        FROM playlist_items i
        JOIN playlist_item_provider_map m
          ON m.playlist_item_id = i.id AND m.provider = 'apple'
        WHERE i.playlist_id = ? AND i.canonical_id = ? AND i.deleted_at IS NULL
        """,
        (playlist_id, canonical),
    ).fetchall()
    matched = [
        int(row["id"])
        for row in rows
        if apple_occurrence_target(row["provider_item_id"], remote_id) == catalog
    ]
    if len(set(matched)) != 1:
        return None
    return matched[0]


def apple_occurrence_target(provider_item_id: object, remote_id: str) -> str | None:
    """Read the scoped map's claim. A positional target is never a current handle."""
    if (
        not remote_id or not isinstance(provider_item_id, str)
        or not provider_item_id.startswith(f"{remote_id}:")
    ):
        return None
    raw = provider_item_id[len(remote_id) + 1 :]
    body, separator, ordinal = raw.rpartition("#")
    if separator and ordinal.isdecimal():
        raw = body
    position, separator, named = raw.partition(":")
    if separator and position.isdecimal():
        return named
    return raw if valid_library_song_id(raw) else None


def apple_handle_claims(conn, remote_id: str) -> dict[str, set[int]]:
    """Index vetoes by the scope encoded in the key, even on a misfiled item."""
    claims: dict[str, set[int]] = defaultdict(set)
    if not remote_id:
        return claims
    # ':' and its immediate successor bound the exact prefix in the map index.
    for row in conn.execute(
        """
        SELECT i.id, m.provider_item_id
        FROM playlist_item_provider_map m JOIN playlist_items i ON i.id=m.playlist_item_id
        WHERE m.provider='apple' AND m.provider_item_id>=? AND m.provider_item_id<?
          AND i.deleted_at IS NULL
        """,
        (f"{remote_id}:", f"{remote_id};"),
    ):
        target = apple_occurrence_target(row["provider_item_id"], remote_id)
        if valid_library_song_id(target):
            claims[target].add(row["id"])
    return claims


def _agreed_library_checkpoint(slot: dict, mapped: object, meta, owners: list) -> bool:
    """A bare live copy and one confirmed handle still name the same library song.

    Both ids agree only when the sole catalog id is that library song and every
    stored handle is the same id. A different or extra library handle does not.
    """
    catalogs = slot["catalogs"]
    handles = slot["handles"]
    if meta is None or len(owners) != 1 or len(catalogs) != 1 or len(handles) != 1:
        return False
    catalog = next(iter(catalogs))
    if not valid_library_song_id(catalog) or handles != {catalog}:
        return False
    return not valid_library_song_id(mapped) or mapped == catalog


def _apple_catalog_claimants(conn, catalog, handle):
    """Probe each index separately and count a primary that names both IDs once."""
    return conn.execute(
        """WITH owners AS (
             SELECT * FROM track_provider_bindings WHERE provider='apple' AND catalog_id IN (?,?)
             UNION
             SELECT * FROM track_provider_bindings WHERE provider='apple' AND library_item_id=?
           )
           SELECT b.*, t.source_type, t.local_file_path, t.isrc AS track_isrc
           FROM owners b JOIN tracks t USING(canonical_id)""",
        (catalog, handle, handle),
    ).fetchall()


def _mapped_library_alias(conn, mapped, slot, meta, aliases):
    """An audit can replace the numeric spelling with the same saved library song."""
    handle = aliases.get(mapped)
    if not (
        valid_apple_id(mapped) and valid_library_song_id(handle)
        and slot["catalogs"] == slot["handles"] == {handle}
        and slot.get("owners") == {meta["canonical_id"]}
    ):
        return False
    owners = _apple_catalog_claimants(conn, mapped, handle)
    return len(owners) == 2 and all(
        row["canonical_id"] == meta["canonical_id"] and row["status"] == "active"
        and row["library_item_id"] in (None, handle)
        and row["source_type"] in (None, "catalog") and row["local_file_path"] is None
        for row in owners
    )


_FALLBACK_KEYS = {
    "binding_canonical_id", "logical_canonical_id", "representation", "group_id", "group_revision",
}


def _public_binding(raw, owner, handle, *, purchased=False):
    """Reject a conflicting private marker even inside Apple metadata."""
    from music_brain.matching.ytm_upload_inventory import _parts

    catalog = owner["catalog_id"]
    statuses = (None, "Purchased") if purchased else (None, "Apple Music")
    return all(
        isinstance(part, dict) and not part.keys() & _FALLBACK_KEYS
        and part.get("provider", "apple") == "apple"
        and part.get("canonical_id", owner["canonical_id"]) == owner["canonical_id"]
        and part.get("catalog_id") in (None, catalog) and part.get("catalogId") in (None, catalog)
        and part.get("library_id") in (None, handle)
        and part.get("library_item_id") in (None, handle)
        and part.get("source_type") in (None, "catalog")
        and part.get("source_kind") in (None, "catalog")
        and part.get("apple_cloud_status") in statuses
        and part.get("cloudStatus") in statuses
        and not any(part.get(key) for key in (
            "pinned_upload", "apple_library_only", "isUploaded", "isPrivate", "is_local",
            "local_file_path", "apple_private", "copy_conflict", "rating_conflict",
        ))
        for part in _parts(raw)
    )


def _catalog_append(
    conn, playlist_id, remote, catalog, handle, receipts, present, mapped_handles, by_item,
):
    """Acknowledge only a fresh equivalent of this same numeric playlist append."""
    from music_brain.sync.apple_uploads import _private_document

    if len(receipts) != 2 or receipts[0][0] == receipts[1][0]:
        return None
    (_, index, audit), (_, position, live) = sorted(receipts, key=lambda pair: pair[0])
    item_id = _item_id(live.get("item_id"))
    meta = present.get(item_id)
    if not meta or str(live.get("item_id")) != str(item_id):
        return None
    slot = by_item[item_id]
    payload = meta["provider_item_meta_json"]
    flags = _private_document(payload) if payload is not None else {}
    if (
        not isinstance(flags, dict) or "apple_private" in flags or index != position
        or catalog.startswith("0")
        or slot["catalogs"] != {catalog} or slot["claims"] != {handle}
        or slot["receipt_count"] != (2 if "item_id" in audit else 1)
        or live.get("append_acknowledged") is not True
        or live.get("library_item_id") is not None
        or live.get("historical_library_item_id") != handle
        or mapped_handles.get(handle, set()) - {item_id}
        or meta["provider_item_id"] not in (f"{remote}:{handle}", f"{remote}:{position}:{catalog}")
        or any(
            row.get("canonical_id") != meta["canonical_id"]
            or row.get("catalog_id") != catalog
            or type(row.get("position")) is not int or row["position"] != position
            or row.keys() & _FALLBACK_KEYS
            for row in (audit, live)
        )
    ):
        return None
    # A new audit names the physical song without a local occurrence ID.
    if "item_id" not in audit:
        if audit.get("library_item_id") != handle or "historical_library_item_id" in audit:
            return None
    elif (
        str(audit["item_id"]) != str(item_id) or audit.get("append_acknowledged") is not True
        or audit.get("library_item_id") is not None
        or audit.get("historical_library_item_id") not in (None, handle)
    ):
        return None
    rows = _apple_catalog_claimants(conn, catalog, handle)
    if len(rows) != 1:
        return None
    owner = rows[0]
    raw = _private_document(owner["raw_json"]) if owner["raw_json"] is not None else {}
    if not (
        owner["id"] > 0 and owner["canonical_id"] == meta["canonical_id"]
        and owner["catalog_id"] == catalog and owner["library_item_id"] in (None, handle)
        and owner["status"] == "active" and owner["local_file_path"] is None
        and isinstance(raw, dict)
    ):
        return None
    prior = _prior_owner(meta, catalog, owner["raw_json"], owner["library_item_id"])
    purchased = owner["source_type"] == "upload"
    if purchased:
        if not (
            owner["library_item_id"] == handle and meta["provider_item_id"] == f"{remote}:{handle}"
            and live == audit and live.keys() == {
                "append_acknowledged", "item_id", "canonical_id", "catalog_id",
                "position", "library_item_id", "historical_library_item_id",
            }
            and raw.keys() - {"audio_traits"} == {
                "artist", "title", "album", "duration_ms", "artwork_url", "catalog_id",
                "canonical_id", "provider", "isrc", "origin", "source_type", "apple_cloud_status",
            }
            and raw["canonical_id"] == meta["canonical_id"] and raw["provider"] == "apple"
            and raw["catalog_id"] == catalog and raw["origin"] == "catalog_lookup"
            and raw["source_type"] == "upload" and raw["apple_cloud_status"] == "Purchased"
            and prior.isrc and prior.isrc == normalize_isrc(owner["track_isrc"])
            and isinstance(raw["artwork_url"], str | None)
            and isinstance(raw.get("audio_traits", []), list)
            and all(isinstance(value, str) for value in raw.get("audio_traits", []))
            and not conn.execute(
                "SELECT 1 FROM track_provider_aliases WHERE provider='apple' AND canonical_id=?",
                (meta["canonical_id"],),
            ).fetchone()
        ):
            return None
    elif owner["source_type"] not in (None, "catalog") or not _public_binding(raw, owner, handle):
        return None
    return _CatalogAppend(
        playlist_id, remote, meta["canonical_id"], position, prior, owner["id"],
        meta["provider_item_id"], purchased, json.dumps(live, sort_keys=True),
        json.dumps(audit, sort_keys=True),
    )


def playlist_coverage(db: Database | sqlite3.Connection, playlist_id: str) -> PlaylistCoverage:
    """Owners already stored for this playlist. A handle counts only when every copy agrees."""
    from music_brain.sync.apple_uploads import known_upload_ids, reserved_purchase_ids

    # Replays must see the planner's uncommitted occurrence and binding changes.
    with nullcontext(db) if isinstance(db, sqlite3.Connection) else db.connect() as conn:
        # A stale, missing or disputed receipt cannot free up a personal handle
        # for the purchase resolver or the catalog matcher, even on another list.
        purchases = reserved_purchase_ids(conn)
        coverage = PlaylistCoverage(
            known_uploads=known_upload_ids(conn) | purchases, file_purchases=purchases,
        )
        remote = conn.execute(
            "SELECT provider_playlist_id FROM playlist_provider_map "
            "WHERE provider='apple' AND playlist_id=?",
            (playlist_id,),
        ).fetchone()
        remote_id = remote["provider_playlist_id"] if remote is not None else ""
        # A surviving map can veto a loss even when both receipts were shortened.
        # It cannot prove that the purchase still occupies this playlist.
        mapped_handles = apple_handle_claims(conn, remote_id)
        coverage.expected_purchases.update(mapped_handles.keys() & purchases)
        snapshots = conn.execute(
            "SELECT scope, snapshot_json, snapshot_hash, latest_read_complete FROM sync_snapshots "
            "WHERE provider='apple' AND scope IN (?, ?)",
            (f"playlist:{playlist_id}", f"live:playlist:{playlist_id}"),
        ).fetchall()
        # The same occurrence can have an old i.* live receipt and a newer
        # numeric audit receipt. Only collapse this exact, co-owned spelling.
        library_aliases = dict(conn.execute("""
            SELECT m.catalog_id, a.catalog_id FROM track_provider_map m
            JOIN track_provider_aliases a USING(canonical_id,provider)
            WHERE m.provider='apple' AND m.status='active'
              AND a.catalog_id=m.library_item_id AND a.catalog_id GLOB 'i.*'
        """))
        aliases = coverage.library_aliases = set(library_aliases.values())
        by_item: dict[int, dict[str, Any]] = {}
        claimed_catalog: dict[str, str] = {}
        unplaced: dict[str, set[str]] = defaultdict(set)
        unplaced_owners: dict[str, set[str]] = defaultdict(set)
        unplaced_primaries: set[tuple[str, str, str]] = set()
        append_history: set[str] = set()
        receipts: dict[str, list[tuple[bool, int, dict]]] = defaultdict(list)
        invalid_unplaced: set[str] = set()
        placed: dict[str, set[str]] = defaultdict(set)
        for row in snapshots:
            items = _snapshot_items(row["snapshot_json"])
            if items is None:
                coverage.unreadable = True
                return coverage
            for position, item in enumerate(items):
                catalog = item.get("catalog_id")
                handle = item.get("library_item_id")
                history = item.get("historical_library_item_id")
                claims = {v for v in (catalog, handle, history) if valid_library_song_id(v)}
                coverage.expected_purchases.update(claims & purchases)
                invalid = any(
                    v is not None and not valid_library_song_id(v) for v in (handle, history)
                )
                # Even a receipt without a resolvable item id can contradict a
                # library song. History must never populate the current handles.
                if invalid or len(claims) > 1:
                    coverage.ambiguous_handles.update(claims)
                elif history is not None and handle is None and history != catalog:
                    if (
                        isinstance(catalog, str) and valid_apple_id(catalog)
                        and item.get("append_acknowledged") is True
                    ):
                        append_history.add(history)
                    else:
                        coverage.ambiguous_handles.update(claims)
                # An unplaced primary can dispute its co-owned library alias
                # even when this receipt dropped or replaced the handle.
                if isinstance(catalog, str):
                    alias = library_aliases.get(catalog, catalog if catalog in aliases else None)
                    if alias and (
                        handle not in (None, alias) or history not in (None, alias)
                        or item.keys() & _FALLBACK_KEYS
                        or (catalog != alias and handle is None)
                    ):
                        coverage.ambiguous_handles.add(alias)
                if valid_library_song_id(handle) and handle in aliases and (
                    not catalog
                    or (isinstance(catalog, str) and library_aliases.get(catalog) == handle)
                ):
                    catalog = handle
                catalog = catalog.strip() if isinstance(catalog, str) else ""
                if valid_apple_id(catalog):
                    receipts[catalog].append((row["scope"].startswith("live:"), position, item))
                item_id = _item_id(item.get("item_id"))
                canonical = item.get("canonical_id")
                if canonical is not None and (not isinstance(canonical, str) or not canonical):
                    coverage.ambiguous_handles.update(claims)
                    canonical = None
                if not catalog and (item_id is None or not (claims or invalid)):
                    coverage.ambiguous_handles.update(claims)
                    continue
                # Compare normalized receipts before resolving the occurrence.
                # An unplaced claim can veto a handle but cannot prove one.
                for claim in claims:
                    if catalog and claimed_catalog.setdefault(claim, catalog) != catalog:
                        coverage.ambiguous_handles.add(claim)
                original = item.get("catalog_id")
                primary = (
                    original if isinstance(original, str) and original.isdecimal()
                    and library_aliases.get(original) == catalog else None
                )
                if item_id is None and valid_library_song_id(catalog):
                    item_id = library_song_occurrence(
                        conn, playlist_id, remote_id, catalog, item.get("canonical_id")
                    )
                if item_id is None:
                    unplaced[catalog].update(claims)
                    if canonical:
                        # A bare numeric catalog can contradict its saved owner
                        # even when the audit omitted both occurrence and handle.
                        for claim in claims | {catalog}:
                            unplaced_owners[claim].add(canonical)
                    if primary and isinstance(canonical, str) and canonical:
                        unplaced_primaries.add((canonical, catalog, primary))
                    if invalid:
                        invalid_unplaced.add(catalog)
                    continue
                slot = by_item.setdefault(
                    item_id, {"catalogs": set(), "handles": set(), "claims": set(), "bare": False}
                )
                slot["receipt_count"] = slot.get("receipt_count", 0) + 1
                slot["claims"].update(claims)
                if canonical:
                    slot.setdefault("owners", set()).add(canonical)
                if invalid:
                    slot["invalid"] = True
                # A handle without a catalog can contradict the other receipt
                # on this item but never supply current membership.
                if not catalog:
                    continue
                slot.setdefault("supported", set()).update(claims)
                placed[catalog].update(claims)
                slot["catalogs"].add(catalog)
                # Keep the exact primary spelling for positional maps only.
                if primary:
                    slot["primary"] = primary
                if valid_library_song_id(handle):
                    slot["handles"].add(handle)
                else:
                    slot["bare"] = True
        for catalog, claims in unplaced.items():
            if placed.get(catalog) and (catalog in invalid_unplaced or claims - placed[catalog]):
                coverage.ambiguous_handles.update(claims | placed[catalog])
        # A shortened checkpoint may omit a shared item altogether. Its occupied
        # Apple slot can signal a conflicting edition, but cannot prove that
        # the observed library handle belongs to that occurrence.
        for row in conn.execute(
            """
            SELECT i.id, m.catalog_id, tr.isrc,
                   CASE WHEN json_valid(m.raw_json)
                        THEN json_extract(m.raw_json, '$.isrc') END AS catalog_isrc
            FROM playlist_items i JOIN tracks tr USING(canonical_id)
            JOIN track_provider_map m USING(canonical_id)
            WHERE i.playlist_id=? AND i.deleted_at IS NULL AND m.provider='apple'
              AND m.status='active' AND m.catalog_id IS NOT NULL
            """,
            (playlist_id,),
        ):
            slot = by_item.get(row["id"])
            catalog = row["catalog_id"]
            if slot is not None and slot["handles"] and (
                catalog in slot["catalogs"] or library_aliases.get(catalog) in slot["catalogs"]
            ):
                continue
            for value in (row["isrc"], row["catalog_isrc"]):
                if isrc := normalize_isrc(_text(value) or None):
                    coverage.omitted_catalogs.setdefault(isrc, set()).add(catalog)
        if not by_item:
            coverage.ambiguous_handles.update(append_history)
            return coverage
        marks = ",".join("?" for _ in by_item)
        meta_rows = conn.execute(
            f"""
            SELECT i.id AS item_id, i.canonical_id, i.deleted_at, i.provider_item_meta_json,
                   tr.display_artist, tr.display_title, tr.display_album, tr.duration_ms,
                   m.provider_item_id,
                   EXISTS(
                     SELECT 1 FROM track_provider_map o
                     WHERE o.canonical_id=i.canonical_id AND o.provider!='apple'
                       AND o.status='active' AND o.catalog_id IS NOT NULL
                   ) AS shared
            FROM playlist_items i
            JOIN tracks tr ON tr.canonical_id=i.canonical_id
            LEFT JOIN playlist_item_provider_map m
              ON m.playlist_item_id=i.id AND m.provider='apple'
            WHERE i.playlist_id=? AND i.id IN ({marks})
            """,
            (playlist_id, *by_item),
        ).fetchall()
        present = {row["item_id"]: row for row in meta_rows if row["deleted_at"] is None}
        # The public audit can lack item IDs. Its explicit logical owners must
        # still agree with a placed copy of this handle. A row missing its
        # catalog may veto another claim but cannot corroborate itself.
        placed_owners = defaultdict(set)
        for item_id, slot in by_item.items():
            supported = slot.get("supported", set())
            coverage.ambiguous_handles.update(slot["claims"] - supported)
            if item_id in present:
                for claim in supported | slot["catalogs"]:
                    placed_owners[claim].add(present[item_id]["canonical_id"])
        for claim, owners in unplaced_owners.items():
            if placed_owners[claim] and owners - placed_owners[claim]:
                if valid_library_song_id(claim):
                    coverage.ambiguous_handles.add(claim)
                else:
                    coverage.ambiguous_handles.update(placed[claim])
        # Each scoped map must point back to a receipt that independently
        # names its handle. Repeated copies of one library song may agree.
        for handle, ids in mapped_handles.items():
            if handle in claimed_catalog and any(
                item_id not in present or handle not in by_item[item_id].get("supported", ())
                for item_id in ids
            ):
                coverage.ambiguous_handles.add(handle)
        catalogs = {catalog for slot in by_item.values() for catalog in slot["catalogs"]}
        raw_by_catalog = {}
        if catalogs:
            catalog_marks = ",".join("?" for _ in catalogs)
            for row in conn.execute(
                f"""
                SELECT catalog_id, canonical_id, library_item_id, raw_json
                FROM track_provider_bindings
                WHERE provider='apple' AND status='active' AND catalog_id IN ({catalog_marks})
                """,
                tuple(catalogs),
            ):
                raw_by_catalog[row["catalog_id"]] = row
        candidates = catalogs & coverage.known_uploads
        if candidates:
            coverage.retained_uploads = _playlist_upload_owners(conn, playlist_id, candidates)
        for item_id, slot in by_item.items():
            meta = present.get(item_id)
            mapped = None
            claims = slot["claims"]
            if meta is not None and any(
                owner != meta["canonical_id"] for owner in slot.get("owners", ())
            ):
                slot["invalid"] = True
            if meta is not None and meta["provider_item_id"] is not None:
                mapped = apple_occurrence_target(meta["provider_item_id"], remote_id)
                if valid_library_song_id(mapped):
                    claims.add(mapped)
                elif mapped is None or (
                    mapped not in slot["catalogs"] and mapped != slot.get("primary")
                    and not _mapped_library_alias(conn, mapped, slot, meta, library_aliases)
                    # A normalized audit without an item id can corroborate
                    # the spelling of a placed copy, never supply that copy.
                    and not any(
                        (meta["canonical_id"], catalog, mapped) in unplaced_primaries
                        for catalog in slot["catalogs"]
                    )
                ):
                    slot["invalid"] = True
            # Veto both sides before the bare library-song fallback can reuse
            # either owner. A positional map can contradict, never supply, proof.
            if slot.get("invalid") or len(claims) > 1:
                coverage.ambiguous_handles.update(claims)
                for claim in claims:
                    coverage.strong_handles.pop(claim, None)
            if len(slot["catalogs"]) == 1 and slot["catalogs"] & coverage.retained_uploads.keys():
                continue
            item_owners = []
            if meta is not None:
                for catalog in slot["catalogs"]:
                    raw_row = raw_by_catalog.get(catalog)
                    if raw_row is None or raw_row["canonical_id"] != meta["canonical_id"]:
                        continue
                    item_owners.append(
                        _prior_owner(meta, catalog, raw_row["raw_json"], raw_row["library_item_id"])
                    )
            coverage.owners.extend(item_owners)
            unanimous = (
                meta is not None
                and not slot["bare"]
                and len(slot["handles"]) == 1
                and len(slot["catalogs"]) == 1
                and len(item_owners) == 1
            )
            if not unanimous:
                # The public audit can record the handle the live checkpoint left
                # blank. That pair still agrees when both ids are this library song.
                if not _agreed_library_checkpoint(slot, mapped, meta, item_owners):
                    for handle in slot["handles"]:
                        coverage.ambiguous_handles.add(handle)
                        coverage.strong_handles.pop(handle, None)
                continue
            handle = next(iter(slot["handles"]))
            existing = coverage.strong_handles.get(handle)
            # Repeated copies of one bound ``i.xxxx`` agree. A second catalog id,
            # or any non-library owner, is still a conflict.
            if (
                existing is not None
                and handle not in coverage.ambiguous_handles
                and existing.catalog_id == item_owners[0].catalog_id
                and valid_library_song_id(item_owners[0].catalog_id)
            ):
                continue
            if existing is not None or handle in coverage.ambiguous_handles:
                coverage.ambiguous_handles.add(handle)
                coverage.strong_handles.pop(handle, None)
            else:
                coverage.strong_handles[handle] = item_owners[0]
        # Keep history out of all positive handle checks. Only a matching
        # official equivalent may use its own ID when no other veto applies.
        # A partial audit marks the old payload incomplete. It may corroborate
        # a new equivalent only when byte-identical to the intact live receipt.
        complete = all(row["latest_read_complete"] for row in snapshots)
        if append_history and not complete and len(snapshots) == 2:
            complete = (
                any(r["scope"].startswith("live:") and r["latest_read_complete"] for r in snapshots)
                and snapshots[0]["snapshot_json"] == snapshots[1]["snapshot_json"]
                and all(
                    isinstance(r["snapshot_json"], str)
                    and hashlib.sha256(r["snapshot_json"].encode()).hexdigest()
                    == r["snapshot_hash"]
                    for r in snapshots
                )
            )
        for handle in append_history - coverage.ambiguous_handles - coverage.known_uploads:
            catalog = claimed_catalog.get(handle)
            if not catalog or handle in coverage.strong_handles or not complete:
                continue
            proof = _catalog_append(
                conn, playlist_id, remote_id, catalog, handle, receipts[catalog],
                present, mapped_handles, by_item,
            )
            if proof:
                coverage.append_catalogs[handle] = proof
        coverage.ambiguous_handles.update(append_history)
        for handle in append_history:
            coverage.strong_handles.pop(handle, None)
        # Older library-only songs predate the upload label. A pin can
        # confirm an independently proven exact occurrence, never create one.
        # Keep ordinary unpinned library and purchase coverage unchanged.
        legacy = {c for c in catalogs - coverage.known_uploads if valid_library_song_id(c)}
        if legacy:
            coverage.retained_uploads.update(
                _playlist_upload_owners(conn, playlist_id, legacy, legacy=True)
            )
    return coverage


def _playlist_upload_owners(conn, playlist_id, candidates, *, legacy=False):
    """Use the physical recording only after proving every logical occurrence."""
    from music_brain.sync.apple_uploads import saved_uploads, upload_disputes, upload_owners

    uploads = upload_owners(conn, candidates, legacy=legacy)
    saved = saved_uploads(conn, "playlist:" + playlist_id, uploads, upload_disputes(conn, uploads))
    owners = {}
    for catalog, receipts in (saved or {}).items():
        if legacy and (len(receipts) != 1 or receipts[0].group):
            continue
        row = uploads[catalog]
        if saved_library_coverage(
            row["raw_json"],
            row["display_artist"],
            row["display_title"],
            row["display_album"],
            row["duration_ms"],
            catalog,
        ) is None:
            continue
        meta = dict(row, item_id=int(receipts[0].item_id), shared=False)
        owner = _prior_owner(meta, catalog, row["raw_json"], row["library_item_id"])
        owners[catalog] = replace(owner, purchase=receipts[0].purchase)
    return owners


def _snapshot_items(payload: object) -> list[dict] | None:
    from music_brain.sync.apple_uploads import _private_document

    parsed = _private_document(payload) if isinstance(payload, str) else payload
    items = parsed.get("items") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    return items


def _item_id(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _bound_library_song(bound: PriorOwner, handle: str) -> bool:
    """True when this saved owner is already the library song for ``handle``."""
    if not valid_library_song_id(bound.catalog_id):
        return False
    return bound.library_item_id == handle or bound.catalog_id == handle


def bound_library_owner(coverage: PlaylistCoverage | None, handle: str) -> PriorOwner | None:
    """The one saved ``i.xxxx`` owner for this library handle, if it is unambiguous."""
    if coverage is None or coverage.unreadable or not isinstance(handle, str):
        return None
    if handle in coverage.ambiguous_handles:
        return None
    bound = coverage.strong_handles.get(handle)
    if bound is not None and _bound_library_song(bound, handle):
        return bound
    matches = [owner for owner in coverage.owners if _bound_library_song(owner, handle)]
    if len({owner.catalog_id for owner in matches}) == 1:
        return matches[0]
    return None


def _prior_owner(
    meta, catalog: str, raw_json: object, library_item_id: object = None
) -> PriorOwner:
    try:
        raw = json.loads(raw_json) if isinstance(raw_json, str) else {}
    except json.JSONDecodeError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    duration = raw.get("duration_ms")
    display_duration = meta["duration_ms"]
    return PriorOwner(
        item_id=meta["item_id"],
        catalog_id=catalog,
        isrc=normalize_isrc(_text(raw.get("isrc")) or None) or "",
        artist=_text(raw.get("artist")),
        title=_text(raw.get("title") or raw.get("name")),
        album=_text(raw.get("album")),
        duration_ms=duration if type(duration) is int and duration > 0 else None,
        shared=bool(meta["shared"]),
        display_artist=_text(meta["display_artist"]),
        display_title=_text(meta["display_title"]),
        display_album=_text(meta["display_album"]),
        display_duration_ms=display_duration
        if type(display_duration) is int and display_duration > 0
        else None,
        library_item_id=library_item_id
        if isinstance(library_item_id, str) and library_item_id
        else None,
    )


def _recording_matches(owner: PriorOwner, song: EquivalentSong | RemoteTrack) -> bool:
    """The saved Apple catalog recording, not the canonical's display album."""
    if (
        not owner.isrc or owner.isrc != normalize_isrc(song.isrc) or owner.duration_ms is None
        or type(song.duration_ms) is not int or song.duration_ms <= 0
    ):
        return False
    if abs(owner.duration_ms - song.duration_ms) > _DURATION_GUARD_MS:
        return False
    if not owner.artist or not owner.title or not owner.album:
        return False
    if normalize_text(owner.artist) != normalize_text(song.artist):
        return False
    if normalize_text(owner.album) != normalize_text(song.album):
        return False
    base, tags = extract_version_tags(owner.title, owner.album)
    other_base, other_tags = extract_version_tags(song.title, song.album)
    return normalize_text(base) == normalize_text(other_base) and versions_compatible(
        tags, other_tags
    )


def _upload_matches(owner: PriorOwner, attributes: dict) -> bool:
    """Display title, artist, and album, with duration inside half a second."""
    title = _text(attributes.get("name"))
    artist = _text(attributes.get("artistName"))
    album = _text(attributes.get("albumName"))
    duration = attributes.get("durationInMillis")
    if (
        not title
        or not artist
        or not album
        or not owner.display_title
        or not owner.display_artist
        or not owner.display_album
        or type(duration) is not int
        or owner.display_duration_ms is None
        or abs(duration - owner.display_duration_ms) > _UPLOAD_DURATION_MS
    ):
        return False
    if normalize_text(artist) != normalize_text(owner.display_artist):
        return False
    if normalize_text(album) != normalize_text(owner.display_album):
        return False
    base, tags = extract_version_tags(title, album)
    other_base, other_tags = extract_version_tags(owner.display_title, owner.display_album)
    return normalize_text(base) == normalize_text(other_base) and versions_compatible(
        tags, other_tags
    )


def _emitted_coverage(owner: PriorOwner) -> tuple[str, str, str, int | None]:
    """Metadata a coverage row keeps. The live library text is not a new recording."""
    return (
        owner.artist or owner.display_artist,
        owner.title or owner.display_title,
        owner.album or owner.display_album,
        owner.duration_ms or owner.display_duration_ms,
    )


def saved_library_coverage(
    raw_json: object,
    display_artist: object,
    display_title: object,
    display_album: object,
    display_duration_ms: object,
    catalog_id: str,
) -> tuple[str, str, str, int] | None:
    """Stored identity ``_coverage_track`` would emit, when the display itself is usable.

    A library handle with no ISRC can stay present only as that saved recording.
    Empty display fields, a catalog ISRC, or a non-library id are not this case.
    """
    if not valid_library_song_id(catalog_id):
        return None
    owner = _prior_owner(
        {
            "item_id": 0,
            "display_artist": display_artist,
            "display_title": display_title,
            "display_album": display_album,
            "duration_ms": display_duration_ms,
            "shared": False,
        },
        catalog_id,
        raw_json,
    )
    if owner.isrc or not owner.display_artist or not owner.display_title or not owner.display_album:
        return None
    if owner.display_duration_ms is None:
        return None
    artist, title, album, duration = _emitted_coverage(owner)
    if not artist or not title or not album or type(duration) is not int or duration <= 0:
        return None
    return artist, title, album, duration


def coverage_library_entry(track: RemoteTrack) -> bool:
    """A coverage row for one library song. The flags alone are not ownership proof."""
    raw = track.raw_metadata or {}
    catalog = track.catalog_id
    return (
        track.provider == "apple"
        and valid_library_song_id(catalog)
        and track.library_item_id == catalog
        and not track.isrc
        and raw.get("source_type") == "upload"
        and raw.get("apple_library_only") is True
        and raw.get("retained_coverage") is True
        and raw.get("removal_unverified") is True
        and bool((track.artist or "").strip())
        and bool((track.title or "").strip())
        and bool((track.album or "").strip())
        and type(track.duration_ms) is int
        and track.duration_ms > 0
    )


def _coverage_track(library: str, owner: PriorOwner) -> RemoteTrack:
    """Keep the saved catalog song. The upload handle is not a new recording."""
    artist, title, album, duration = _emitted_coverage(owner)
    metadata = {
        "library_id": library,
        "catalog_id": owner.catalog_id,
        "name": title,
        "isrc": owner.isrc or None,
        "retained_coverage": True,
        "removal_unverified": True,
    }
    if valid_library_song_id(owner.catalog_id):
        metadata["source_type"] = "upload"
        metadata["apple_library_only"] = True
    return RemoteTrack(
        provider="apple",
        catalog_id=owner.catalog_id,
        library_item_id=library,
        isrc=owner.isrc or None,
        artist=artist,
        title=title,
        album=album,
        duration_ms=duration,
        raw_metadata=metadata,
    )


@dataclass
class _PlaylistSong:
    handles: set[str]
    catalogs: set[str]
    track: RemoteTrack | None = None
    skipped_reason: str = "unavailable"


def _catalog_claims(row, play):
    relationships = row.get("relationships", {})
    relation = (
        relationships.get("catalog", {"data": []}) if isinstance(relationships, dict) else None
    )
    data = relation.get("data") if isinstance(relation, dict) else None
    related = data if isinstance(data, list) else [data]
    claims = [item.get("id") for item in related if isinstance(item, dict)]
    if isinstance(play, dict) and "catalogId" in play:
        claims.append(play["catalogId"])
    return relation, claims


def _retained_purchase(row, attrs, play, owner, equivalents):
    """Only the original Apple purchase can corroborate this private occurrence."""
    purchased = play.get("purchasedId")
    href = row.get("href", "")
    if not (
        isinstance(purchased, str) and valid_apple_id(purchased) and not purchased.startswith("0")
        and (
            purchased in equivalents.empty and equivalents.get(purchased) is None
            if isinstance(equivalents, _EquivalentSongs) else purchased not in (equivalents or {})
        )
        and play.keys() <= {"id", "isLibrary", "kind", "purchasedId", "reporting"}
        and play.get("id") == owner.catalog_id and play.get("kind") == "song"
        and play.get("isLibrary") is True and type(play.get("reporting", True)) is bool
        and row.keys() <= {"id", "type", "href", "attributes", "relationships"}
        and isinstance(href, str)
        and ("/library/songs/" not in href or href.endswith("/library/songs/" + owner.catalog_id))
        and row.get("relationships", {}) in ({}, {"catalog": {"data": []}})
        and attrs.keys() <= {
            "name", "artistName", "albumName", "durationInMillis", "playParams",
            "artwork", "discNumber", "trackNumber", "genreNames", "releaseDate", "dateAdded",
            "contentRating", "hasLyrics", "isExplicit", "explicit",
        }
        and _exact_purchase_labels(attrs, owner)
    ):
        return None
    track = _coverage_track(owner.catalog_id, owner)
    # Keep evidence out of provider metadata, snapshots, and Favorite resolution.
    track._apple_retained_purchase = owner.purchase
    return track


def _playlist_song(
    row: object,
    equivalents: Mapping[str, EquivalentSong] | None = None,
    coverage: PlaylistCoverage | None = None,
    *,
    include_uploads: bool = False,
    upload_ids: frozenset[str] = frozenset(),
    position: int | None = None,
) -> _PlaylistSong:
    """Account for every identity claim, even when this row cannot identify a song."""
    if not isinstance(row, dict):
        return _PlaylistSong(set(), set())
    library = row.get("id")
    attrs = row.get("attributes", {})
    play = attrs.get("playParams", {}) if isinstance(attrs, dict) else None
    relation, claims = _catalog_claims(row, play)
    data = relation.get("data") if isinstance(relation, dict) else None
    play_id = play.get("id", library) if isinstance(play, dict) else None
    result = _PlaylistSong(
        {h for h in (library, play_id) if valid_library_song_id(h)},
        {c.strip() for c in claims if isinstance(c, str) and c.strip()},
    )
    next_page = relation.get("next") if isinstance(relation, dict) else None
    # A missing catalog relationship is an empty claim list. A non-list payload is not.
    if data is None and next_page is None:
        data = []
    if (
        row.get("type") != "library-songs"
        or not valid_library_song_id(library)
        or play_id != library
        or not isinstance(play, dict)
        or not isinstance(attrs, dict)
        or play.get("kind", "song") != "song"
        or play.get("isLibrary", True) is not True
        or not isinstance(data, list)
        or len(data) > 1
        or next_page
    ):
        return result
    pinned = _pinned_upload(row, attrs, play, upload_ids)
    owner = coverage.retained_uploads.get(library) if coverage else None
    if coverage and library in coverage.file_purchases:
        result.skipped_reason = "unverified_coverage"
        if (
            owner and owner.purchase and include_uploads and pinned is None
            and not coverage.unreadable
            and library not in coverage.ambiguous_handles and not claims
            and (owner.purchase.position is None or (
                owner.purchase.position == position and isinstance(equivalents, _EquivalentSongs)
            ))
        ):
            result.track = _retained_purchase(row, attrs, play, owner, equivalents)
            if result.track:
                result.catalogs = {library}
                result.skipped_reason = ""
        return result
    if pinned is not None:
        if not pinned:
            return result
        # A private handle supersedes even a previously observed streaming match.
        # Do not reuse its catalog owner or infer another one from metadata.
        result.catalogs = set()
        if not include_uploads:
            result.skipped_reason = "local_uploads"
        elif coverage and (coverage.unreadable or library in coverage.ambiguous_handles):
            result.skipped_reason = "unverified_coverage"
        else:
            result.track = _upload_track(library, attrs)
            result.track.raw_metadata["pinned_upload"] = True
            if owner and _emitted_coverage(owner) == (
                result.track.artist,
                result.track.title,
                result.track.album,
                result.track.duration_ms,
            ):
                # A pin overrides Apple's streaming match. Its library tags
                # must still agree with the independently saved recording.
                result.track.raw_metadata["retained_coverage"] = True
            result.catalogs = {library}
            result.skipped_reason = ""
        return result
    if coverage and library in coverage.known_uploads:
        if (
            not include_uploads
            or coverage.unreadable
            or library in coverage.ambiguous_handles
            or attrs.get("isrc")
            or not _recognizable_upload(row, attrs, play)
        ):
            result.skipped_reason = "unverified_coverage"
            return result
        owner = coverage.retained_uploads.get(library) or bound_library_owner(coverage, library)
        # The legacy decoder may still describe a bare library song. Do not
        # let metadata similarity or another binding turn it into a stream.
        if owner is not None and owner.catalog_id == library:
            result.track = _coverage_track(library, owner)
        else:
            result.track = _upload_track(library, attrs)
        result.catalogs = {library}
        result.skipped_reason = ""
        return result
    if not claims:
        # A library song already bound to this handle is the recording, even when
        # the row still carries a catalog-less purchasedId. Unbound purchases keep
        # the equivalent-resolution path below.
        bound = bound_library_owner(coverage, library)
        if bound is not None:
            result.track = _coverage_track(library, bound)
            if library in coverage.library_aliases:
                result.track._apple_library_alias = bound
            result.catalogs = {bound.catalog_id}
            result.skipped_reason = ""
            return result
        purchased = (
            _purchased_id(play) if isinstance(play, dict) and "purchasedId" in play else None
        )
        if isinstance(play, dict) and "purchasedId" in play:
            result.skipped_reason = "unresolved_purchases"
            song = equivalents.get(purchased) if equivalents and purchased else None
            if song is not None and _equivalent_matches_library(attrs, song):
                track = _track_metadata(attrs, library, song.catalog_id, song.resource)
                # Some purchase equivalents carry only a boolean. Preserve that
                # observation before comparing the rating and Favorite copies.
                equivalent = song.resource.get("attributes")
                if (
                    track.explicit is None and isinstance(equivalent, dict)
                    and any(key in equivalent for key in ("explicit", "isExplicit", "is_explicit"))
                    and _purchase_rating_matches(equivalent) and _purchase_rating_matches(attrs)
                ):
                    track.explicit = False
                track.raw_metadata = {**track.raw_metadata, "resolved_purchase": purchased}
                decision = (
                    coverage.purchase_catalog(library, song) if coverage is not None else None
                )
                if decision is _HOLD:
                    result.skipped_reason = "unverified_coverage"
                    return result
                if coverage and (proof := coverage.append_catalogs.get(library)):
                    identity = {"catalog_id": song.catalog_id, "canonical_id": proof.canonical_id}
                    if not (
                        include_uploads and position == proof.position
                        and isinstance(equivalents, _EquivalentSongs)
                        and _public_binding(row, identity, library, purchased=proof.purchased)
                        and _public_binding(song.resource, identity, library)
                        and play.get("purchasedId") == purchased and valid_apple_id(purchased)
                        and not purchased.startswith("0") and play.get("id") == library
                        and play.get("kind") == "song" and play.get("isLibrary") is True
                        and row.get("relationships", {}) in ({}, {"catalog": {"data": []}})
                    ):
                        result.skipped_reason = "unverified_coverage"
                        return result
                    track.raw_metadata.update(
                        retained_coverage=True, removal_unverified=True, retained_append=True,
                    )
                    track._apple_catalog_append = proof
                    track._apple_append_observation = track.model_dump_json()
                if isinstance(decision, str) and decision != song.catalog_id:
                    track.catalog_id = decision
                    track.raw_metadata = {
                        **track.raw_metadata,
                        "catalog_id": decision,
                        "retained_coverage": True,
                        "removal_unverified": True,
                    }
                result.track = track
                result.catalogs = {track.catalog_id}
                result.skipped_reason = ""
        elif coverage is not None:
            decision = coverage.upload_owner(library, attrs)
            if decision is _HOLD:
                result.skipped_reason = "unverified_coverage"
            elif isinstance(decision, PriorOwner):
                result.track = _coverage_track(library, decision)
                # Keep just the comparison fields on this read, outside
                # serialized metadata, catalog payloads and checkpoints.
                result.track._apple_upload_match = {
                    key: attrs.get(key)
                    for key in ("artistName", "name", "albumName", "durationInMillis")
                }
                result.catalogs = {decision.catalog_id}
                result.skipped_reason = ""
            elif _emit_upload(result, row, attrs, play, library, include_uploads):
                pass
            elif _recognizable_upload(row, attrs, play):
                result.skipped_reason = "local_uploads"
        elif _emit_upload(result, row, attrs, play, library, include_uploads):
            pass
        elif _recognizable_upload(row, attrs, play):
            result.skipped_reason = "local_uploads"
        return result
    if len(result.catalogs) != 1 or any(c != claims[0] for c in claims):
        return result
    catalog = next(iter(result.catalogs))
    if catalog != claims[0]:
        return result
    song = data[0] if data else {}
    if not isinstance(song, dict):
        return result
    untyped = bool(data) and song.get("type") != "songs"
    if untyped and ("type" in song or play.get("catalogId") != catalog):
        return result
    result.track = _track_metadata(attrs, library, catalog, song)
    if untyped:
        # Keep the claimed library_id as a veto against reusing a private handle.
        # An untyped expansion cannot identify an append or authorize a DELETE.
        result.track.library_item_id = None
    result.track.raw_metadata = {**apple_album_fields(row, attrs), **result.track.raw_metadata}
    return result


def _emit_upload(
    result: _PlaylistSong,
    row: dict,
    attrs: dict,
    play: dict,
    library: str,
    include_uploads: bool,
) -> bool:
    """Record a personal upload when this read asked for one and nothing else claimed it."""
    if not include_uploads or not _recognizable_upload(row, attrs, play):
        return False
    result.track = _upload_track(library, attrs)
    result.catalogs = {library}
    result.skipped_reason = ""
    return True


def _upload_track(library: str, attrs: dict) -> RemoteTrack:
    duration = attrs.get("durationInMillis")
    title = _text(attrs.get("name"))
    return RemoteTrack(
        provider="apple",
        catalog_id=library,
        library_item_id=library,
        artist=_text(attrs.get("artistName")),
        title=title,
        album=_text(attrs.get("albumName")),
        duration_ms=duration if type(duration) is int and duration > 0 else None,
        raw_metadata={
            "library_id": library,
            "catalog_id": library,
            "name": title,
            "source_type": "upload",
            "removal_unverified": True,
            "apple_library_only": True,
        },
    )


def decode_playlist(
    rows: list,
    skipped: Counter[str],
    equivalents: Mapping[str, EquivalentSong] | None = None,
    coverage: PlaylistCoverage | None = None,
    *,
    include_uploads: bool = False,
    upload_ids: frozenset[str] | None = None,
) -> tuple[list[RemoteTrack], ApplePlaylistEvidence]:
    """Interpret a complete raw enumeration once for audit, live refresh, and preflight.

    ``coverage`` reuses one saved owner for a verified purchase or a previously
    observed upload handle. It never invents an owner. Favorites and library songs
    keep ``include_uploads`` false. User playlists and removal preflight pass
    true so a recognizable upload stays in the membership without a catalog id.
    """
    if upload_ids is None:
        upload_ids = load_apple_upload_ids()
    evidence = ApplePlaylistEvidence()
    tracks = []
    claims_by_handle = defaultdict(list)
    for position, row in enumerate(rows):
        song = _playlist_song(
            row, equivalents, coverage, include_uploads=include_uploads, upload_ids=upload_ids,
            position=position,
        )
        for handle in song.handles:
            claims_by_handle[handle].append(song.catalogs)
        if song.track is not None:
            if song.track.library_item_id is None:
                evidence.ambiguous_catalogs.update(song.catalogs)
            tracks.append(song.track)
            evidence.occurrences.append((song.track.catalog_id, song.track.library_item_id))
        else:
            skipped[song.skipped_reason] += 1
            if song.skipped_reason != "local_uploads":
                evidence.reject(song.catalogs)
    evidence.check_handle_claims(claims_by_handle)
    if coverage:
        if missing := coverage.expected_purchases - claims_by_handle.keys():
            evidence.reject(missing)
        required = {h for h, proof in coverage.append_catalogs.items() if proof.purchased}
        present = {
            t.library_item_id for t in tracks
            if (proof := getattr(t, "_apple_catalog_append", None)) and proof.purchased
        }
        if missing := required - present:
            evidence.reject(missing)
        for handle in evidence.repeated_handles:
            if handle in coverage.append_catalogs:
                evidence.reject({handle})
            owner = coverage.retained_uploads.get(handle)
            if owner and owner.purchase:
                evidence.reject({handle})
    return tracks, evidence


def _library_track(
    row: Any,
    skipped: dict[str, int],
    unresolved_purchases: set[str] | None = None,
    *,
    upload_ids: frozenset[str] | None = None,
) -> RemoteTrack | None:
    if not isinstance(row, dict):
        skipped["unavailable"] += 1
        return None
    library_id = row.get("id")
    if not isinstance(library_id, str) or not library_id:
        skipped["unavailable"] += 1
        return None
    attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    play = attributes.get("playParams") if isinstance(attributes.get("playParams"), dict) else {}
    if upload_ids is None:
        upload_ids = load_apple_upload_ids()
    pinned = _pinned_upload(row, attributes, play, upload_ids)
    if pinned is not None:
        skipped["local_uploads" if pinned else "unavailable"] += 1
        return None
    song = _first_catalog_song(row)
    catalog = _text(song.get("id"))
    if not catalog:
        catalog_value = play.get("catalogId")
        if isinstance(catalog_value, str) and catalog_value.strip():
            catalog = catalog_value.strip()
        elif play.get("purchasedId"):
            # A purchase id and an old library binding can both refer to a
            # different catalog edition. Require a current catalog relationship.
            if unresolved_purchases is not None:
                unresolved_purchases.add(library_id)
            skipped["unresolved_purchases"] = skipped.get("unresolved_purchases", 0) + 1
            return None
        elif _recognizable_upload(row, attributes, play):
            skipped["local_uploads"] += 1
            return None
        else:
            # A resource identifier alone may refer to an ordinary catalog song.
            skipped["unavailable"] += 1
            return None
    track = _track_metadata(attributes, library_id, catalog, song)
    track.raw_metadata = {**apple_album_fields(row, attributes), **track.raw_metadata}
    return track


def _track_metadata(attributes, library_id, catalog, song) -> RemoteTrack:
    catalog_attributes = song.get("attributes") if isinstance(song.get("attributes"), dict) else {}
    isrc = _text(catalog_attributes.get("isrc")) or None
    source = catalog_attributes or attributes
    duration = source.get("durationInMillis")
    if not isinstance(duration, int) or isinstance(duration, bool):
        duration = attributes.get("durationInMillis")
    artwork = apple_artwork_url(catalog_attributes) or apple_artwork_url(attributes)
    explicit, content_rating = apple_content_rating(catalog_attributes)
    if content_rating is None:
        explicit, content_rating = apple_content_rating(attributes)
    audio_traits = apple_audio_traits(catalog_attributes) or apple_audio_traits(attributes)
    track = RemoteTrack(
        provider="apple",
        catalog_id=catalog,
        library_item_id=library_id,
        isrc=isrc,
        artist=_text(source.get("artistName")) or _text(attributes.get("artistName")),
        title=_text(source.get("name")) or _text(attributes.get("name")),
        album=_text(source.get("albumName")) or _text(attributes.get("albumName")),
        duration_ms=duration
        if isinstance(duration, int) and not isinstance(duration, bool)
        else None,
        artwork_url=artwork,
        explicit=explicit,
        content_rating=content_rating,
        audio_traits=audio_traits,
        raw_metadata={
            **apple_album_fields(song, {**attributes, **catalog_attributes}),
            **apple_playback(song, catalog),
            "library_id": library_id,
            "catalog_id": catalog,
            "name": _text(source.get("name")) or _text(attributes.get("name")),
            "isrc": isrc,
            "content_rating": content_rating,
            "audio_traits": audio_traits,
        },
    )
    # Keep the direct purchase address for this read only. It is neither
    # a resolved equivalent nor part of the catalog metadata or checkpoint.
    play = attributes.get("playParams")
    if (
        isinstance(play, dict) and play.get("id") == library_id
        and play.get("catalogId") == catalog and isinstance(play.get("purchasedId"), str)
    ):
        track._apple_purchase_id = play["purchasedId"]
    return track


def _pinned_upload(
    row: dict, attributes: dict, play: dict, upload_ids: frozenset[str]
) -> bool | None:
    """None for unrelated rows, False for an unsafe claim involving a pinned handle."""
    if not upload_ids:
        return None
    library = row.get("id")
    play_id = play.get("id", library)
    if not any(isinstance(h, str) and h in upload_ids for h in (library, play_id)):
        return None
    return (
        row.get("type") == "library-songs"
        and library == play_id
        and play.get("isLibrary", True) is True
        and _valid_upload_attributes(row, attributes, play)
    )


def _valid_upload_attributes(row: dict, attributes: dict, play: dict) -> bool:
    if not _text(attributes.get("name")) or not isinstance(attributes.get("playParams", {}), dict):
        return False
    if "playParams" not in attributes and not _text(attributes.get("artistName")):
        return False
    if play.get("id", row["id"]) != row["id"] or play.get("kind", "song") != "song":
        return False
    if any(type(play[key]) is not bool for key in ("isLibrary", "reporting") if key in play):
        return False
    return True


def _recognizable_upload(row: dict, attributes: dict, play: dict) -> bool:
    if not _valid_upload_attributes(row, attributes, play):
        return False
    if "catalogId" in play or "purchasedId" in play:
        return False
    relationships = row.get("relationships", {})
    if not isinstance(relationships, dict):
        return False
    catalog = relationships.get("catalog", {"data": []})
    return isinstance(catalog, dict) and catalog.get("data") == []


def _first_catalog_song(row: dict[str, Any]) -> dict:
    relationships = row.get("relationships")
    catalog = relationships.get("catalog") if isinstance(relationships, dict) else None
    data = catalog.get("data") if isinstance(catalog, dict) else None
    return data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}


def _is_favorite_playlist(row: dict[str, Any]) -> bool:
    """Apple's system Favorite Songs playlist, never a user playlist of that name.

    A user-created playlist stays editable (``canEdit`` is true) even when it is
    private and named "Favorite Songs". That playlist is not the system favorites
    source. The system playlist is not editable, is not public, and carries a
    system marker: ``isFavoriteSongsPlaylist``, a ``globalId`` /
    ``playParams.globalId`` that starts with ``p.``, or the immutable
    ``tags == ["favorited"]`` resource returned by ``extend=tags``. The name is
    never enough. ``playParams.kind == "playlist"`` counts only together with
    that non-editable system id.
    """
    attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    if attributes.get("canEdit") is not False or attributes.get("isPublic") is not False:
        return False
    if attributes.get("isFavoriteSongsPlaylist") is True:
        return True
    global_id = _system_global_id(attributes)
    if global_id.startswith("p."):
        play = (
            attributes.get("playParams") if isinstance(attributes.get("playParams"), dict) else {}
        )
        kind = play.get("kind")
        # A p. id is the system marker. When kind is present it must be a playlist.
        return kind in (None, "playlist")
    return _is_tagged_favorite(row)


def _is_tagged_favorite(row: dict[str, Any]) -> bool:
    """The immutable library playlist whose only extended tag is ``favorited``."""
    if row.get("type") != "library-playlists":
        return False
    attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    if (
        attributes.get("canEdit") is not False
        or attributes.get("canDelete") is not False
        or attributes.get("isPublic") is not False
        or attributes.get("hasCatalog") is not False
        or attributes.get("tags") != ["favorited"]
    ):
        return False
    play = attributes.get("playParams") if isinstance(attributes.get("playParams"), dict) else {}
    return (
        play.get("id") == row.get("id")
        and play.get("kind") == "playlist"
        and play.get("isLibrary") is True
    )


def _system_global_id(attributes: dict[str, Any]) -> str:
    play = attributes.get("playParams") if isinstance(attributes.get("playParams"), dict) else {}
    for value in (play.get("globalId"), attributes.get("globalId")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _description(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        standard = value.get("standard")
        if isinstance(standard, str):
            return standard.strip()
    return ""


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()
