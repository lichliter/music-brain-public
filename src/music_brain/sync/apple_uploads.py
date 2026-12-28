"""Read-only proof of Apple uploads that already occupy this owned playlist."""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from functools import cached_property
from itertools import chain, combinations

from music_brain.ingest.apple import PurchaseOccurrence, apple_handle_claims
from music_brain.ingest.artwork import valid_apple_id
from music_brain.ingest.models import ProviderDump, RemoteTrack, valid_library_song_id
from music_brain.ingest.snapshots import _json_items, apple_playlist_handle
from music_brain.matching.exclusions import canonical_pair, linked_identities, load_exclusions
from music_brain.matching.normalize import normalize_isrc
from music_brain.playlist_ownership import established_owner, owned_playlist_sql
from music_brain.sync import apple_positional_purchase
from music_brain.sync.snapshots import load_json, pending_review_blocks
from music_brain.sync.ytm_private import shared_private_restrictions

_CATALOG_CLAIMS = {"resolved_purchase", "purchasedId", "purchased_id", "catalogId"}

# _upsert_apple_library writes the library_id of an upload owner's purchase.
# This file claim outlives the track label and binding status. Older catalog
# purchases with only a catalog_id and no private origin remain independent.
_FILE_PURCHASE = """(b.id>0 AND EXISTS (
    SELECT count(*) FROM json_each(CASE WHEN json_valid(b.raw_json) THEN b.raw_json END) AS field
    HAVING max(field.key='source_kind' AND field.atom='purchase')
       AND max(field.key='library_id' OR
               (field.key='source_type' AND field.atom IN ('upload','local')))
))"""


def reserved_purchase_ids(conn) -> frozenset[str]:
    return frozenset(key for key, in conn.execute(
        f"""SELECT b.catalog_id FROM track_provider_bindings b
            WHERE b.provider='apple' AND b.catalog_id GLOB 'i.*' AND {_FILE_PURCHASE}"""
    ))


def known_upload_ids(conn) -> frozenset[str]:
    """Private handles are reserved even without a usable playlist receipt."""
    return frozenset(
        row[0] for row in conn.execute(
            """SELECT b.catalog_id FROM track_provider_bindings b JOIN tracks t USING(canonical_id)
               WHERE b.provider='apple' AND b.catalog_id GLOB 'i.*' AND t.source_type='upload'"""
        )
    )


def conflicts_with_upload(track: RemoteTrack, private) -> bool:
    """Even an abbreviated or unpaired observation cannot reuse a private handle."""
    raw = track.raw_metadata
    if track.catalog_id in private and (
        track.isrc or raw.get("isrc") or raw.keys() & _CATALOG_CLAIMS
        or raw.get("catalog_id", track.catalog_id) != track.catalog_id
    ):
        return True
    return any(
        isinstance(handle, str) and handle in private and handle != track.catalog_id
        for handle in (track.library_item_id, raw.get("library_id"), raw.get("library_item_id"))
    )


def _purchase_matches(track, primary, alias):
    """Compare all three descriptions without folding editions or tolerating clock drift."""
    from music_brain.matching.ytm_upload_inventory import _literal, _load

    try:
        saved, file = _load(primary["raw_json"]), _load(alias["raw_json"])
    except (ValueError, RecursionError):
        return False
    catalog, handle = track.catalog_id, track.library_item_id
    raw = track.raw_metadata
    labels = ("artist", "title", "album")
    code = normalize_isrc(track.isrc)
    return (
        isinstance(saved, dict) and isinstance(file, dict)
        and saved.keys() <= {
            *labels, "duration_ms", "isrc", "provider", "canonical_id", "catalog_id",
            "library_item_id", "origin", "artwork_url", "tags", "explicit",
            "source_type", "apple_cloud_status", "removal_unverified",
        }
        and saved.get("canonical_id") == alias["canonical_id"]
        and saved.get("provider") == "apple" and saved.get("catalog_id") == catalog
        and saved.get("library_item_id") in (None, handle)
        and saved.get("source_type") == "upload"
        and saved.get("apple_cloud_status") == "Purchased"
        and saved.get("removal_unverified") is True
        and saved.get("origin") in (None, "manual_review", "catalog_lookup")
        and saved.get("tags", []) == [] and saved.get("explicit", False) is False
        and file.keys() == {
            *labels, "duration_ms", "catalog_id", "library_id",
            "source_kind", "apple_library_only", "removal_unverified",
        }
        and file["catalog_id"] == file["library_id"] == handle
        and file["source_kind"] == "purchase" and file["apple_library_only"] is True
        and file["removal_unverified"] is True
        # Only a decoded purchase equivalent, never a rating projection or stream.
        and raw.keys() <= {
            "resolved_purchase", "library_id", "catalog_id", "name", "isrc", "content_rating",
            "audio_traits", "album_id", "disc_number", "track_number", "media", "is_playable",
        }
        and raw.get("catalog_id") == catalog and raw.get("library_id") == handle
        and isinstance(raw.get("resolved_purchase"), str)
        and valid_apple_id(raw["resolved_purchase"])
        and raw.get("media", "audio") == "audio" and raw.get("is_playable", True) is True
        and raw.get("name", track.title) == track.title
        and track.explicit is not True and track.content_rating in (None, "clean")
        and raw.get("content_rating", track.content_rating) == track.content_rating
        and code is not None
        and code == normalize_isrc(saved.get("isrc")) == normalize_isrc(alias["isrc"])
        == normalize_isrc(raw.get("isrc"))
        and type(track.duration_ms) is int and track.duration_ms > 0
        and type(saved.get("duration_ms")) is type(file["duration_ms"]) is int
        and track.duration_ms == saved["duration_ms"] == file["duration_ms"] == alias["duration_ms"]
        and all(
            _identifier(value := getattr(track, key))
            and _literal(value) == _literal(saved.get(key)) == _literal(file[key])
            == _literal(alias["display_" + key])
            for key in labels
        )
    )


def _purchase_document(raw):
    """Keep every duplicate value for vetoes. A repeated field cannot prove a receipt."""
    from music_brain.matching.ytm_upload_inventory import _invalid_number

    def preserve_duplicates(pairs):
        row = {}
        for key, value in pairs:
            if key in row:
                # JSON keys are strings. Keep overwritten values under a sentinel
                # that also prevents exact equality with a positive receipt.
                row.setdefault(None, []).append(row[key])
            row[key] = value
        return row

    if not isinstance(raw, str):
        raise ValueError("Expected JSON text")
    return json.loads(
        raw, object_pairs_hook=preserve_duplicates, parse_constant=_invalid_number,
        parse_float=Decimal,
    )


def _purchase_key(value):
    """Normalize competing identities only, without float rounding or integer expansion."""
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            return Decimal(value)
        return value
    if type(value) in (int, Decimal, float):
        return value
    return None


def _purchase_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield _purchase_key(key)
            yield from _purchase_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _purchase_keys(child)
    else:
        yield _purchase_key(value)


def _purchase_rows(rows):
    """Index each identity once per row, reserving ambiguous keys even for identical rows."""
    unique = {}
    for row in rows:
        keys = {
            key for name, value in row.items()
            if name not in ("artist", "title", "group_id", "group_revision", "representation")
            for key in _purchase_keys(value)
        }
        for key in keys:
            unique[key] = None if key in unique else row
    return unique


@dataclass
class _PurchaseHistory:
    """Share the two receipt indexes across direct and equivalent checks on one read."""

    conn: sqlite3.Connection
    direct: dict = field(default_factory=dict)

    @cached_property
    def rows(self):
        # The reader marks Likes incomplete while resolving purchases. Prior
        # rows corroborate identity only. Presence needs the new positive read.
        snapshots = [_purchase_document(raw) for raw, in self.conn.execute(
            """SELECT snapshot_json FROM sync_snapshots WHERE provider='apple'
               AND (scope='likes' OR (scope='live:likes' AND latest_read_complete=1))"""
        )]
        if any(not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
               for rows in snapshots):
            return []
        return snapshots

    @cached_property
    def snapshots(self):
        return [_purchase_rows(rows) for rows in self.rows]

    @cached_property
    def claims(self):
        return _purchase_rows(dict(row) for row in self.conn.execute(
            """SELECT logical_canonical_id AS canonical_id, binding_canonical_id,
                      physical_catalog_id AS catalog_id, library_item_id, representation,
                      group_id, group_revision
               FROM like_fallback_claims WHERE provider='apple' AND scope='likes'"""
        ))


def _purchase_receipt(history, catalog, handle, owner, artist, title, *, purchase=None, blocked=()):
    """A verified file may only confirm its existing single logical Favorite."""
    claim = history.claims.get(_purchase_key(catalog))
    if not claim:
        return False
    logical = claim["canonical_id"]
    if (
        logical == owner or logical in blocked or owner in blocked
        or claim["binding_canonical_id"] != owner or claim["catalog_id"] != catalog
        or claim["library_item_id"] != handle or claim["representation"] != "recording_fallback"
        or not history.conn.execute(
            """SELECT 1 FROM recording_groups g JOIN recording_group_members a USING(group_id)
               JOIN recording_group_members b USING(group_id)
               JOIN likes l ON l.canonical_id=a.canonical_id
               JOIN tracks t ON t.canonical_id=a.canonical_id
               WHERE t.source_type='catalog' AND t.local_file_path IS NULL
                 AND a.canonical_id=? AND b.canonical_id=? AND g.group_id=? AND g.revision=?
                 AND l.is_liked=1 AND l.deleted_at IS NULL""",
            (logical, owner, claim["group_id"], claim["group_revision"]),
        ).fetchone()
    ):
        return False
    keys = {_purchase_key(v) for v in (catalog, handle, logical, owner)}
    expected = claim
    if purchase is not None:
        keys.add(_purchase_key(purchase))
        expected = dict(claim, resolved_purchase=purchase)
    if any(history.claims.get(key, claim) is not claim for key in keys):
        return False
    for index in history.snapshots:
        row = index.get(_purchase_key(catalog))
        if (
            not row or type(row.get("group_revision")) is not int
            or row not in (expected, dict(expected, artist=artist, title=title))
            or any(index.get(key) is not row for key in keys)
        ):
            return False
    return len(history.snapshots) == 2


def _purchase_conflicts(conn, candidates, paired, uploads, identities, apple, direct):
    """Scan bindings and current observations once for all receipt-backed purchases."""
    by_key = {}
    disputed = set()
    for catalog, track in candidates.items():
        purchase = (track._apple_purchase_id if catalog in direct
                    else track.raw_metadata["resolved_purchase"])
        for value in (catalog, track.library_item_id, purchase):
            prior = by_key.setdefault(_purchase_key(value), catalog)
            if prior != catalog:
                disputed.update((prior, catalog))

    def matches(values):
        return {by_key[key] for key in _purchase_keys(values) if key in by_key}

    # Even inactive rows, aliases and nested claims reserve their IDs. SQLite
    # trim() misses Unicode whitespace and JSON extraction can lose duplicate keys.
    for rid, key, library, raw in conn.execute(
        """SELECT id,catalog_id,library_item_id,raw_json FROM track_provider_bindings
           WHERE provider='apple'"""
    ):
        for catalog in matches((key, library, _purchase_document(raw) if raw else None)):
            handle = candidates[catalog].library_item_id
            if catalog in direct:
                if rid != direct[catalog]["id"]:
                    disputed.add(catalog)
            elif rid not in (paired[catalog]["id"], uploads[handle]["id"]):
                disputed.add(catalog)
    for pair in identities:
        for catalog in matches(pair):
            if pair != (catalog, candidates[catalog].library_item_id):
                disputed.add(catalog)
    for scope, rows in apple.items():
        seen = set()
        for track in rows or ():
            if isinstance(track, RemoteTrack):
                purchase = getattr(track, "_apple_purchase_id", None)
                values = (track.catalog_id, track.library_item_id, track.raw_metadata, purchase)
                for catalog in matches(values):
                    candidate = candidates[catalog]
                    if catalog in direct:
                        # Audit can enrich a library copy with the saved ISRC
                        # even when neither raw source expanded the catalog.
                        if (
                            purchase != candidate._apple_purchase_id
                            or (scope == "apple_library" and catalog in seen)
                            or not _direct_description(direct[catalog], track)
                        ):
                            disputed.add(catalog)
                    elif track != candidate:
                        disputed.add(catalog)
                    seen.add(catalog)
    return disputed


def _direct_fallback(history, catalog, handle, owner, raw, rid, *, include_public):
    """Distinguish intact non-purchase files from purchases needing current verification."""
    try:
        saved = _purchase_document(raw)
        if not isinstance(saved, dict):
            return False
        if saved.get("apple_cloud_status") in ("Matched", "Uploaded"):
            # These have ordinary numeric receipts without a purchasedId.
            # Keep them out of the direct purchase index.
            return (
                None not in saved and not saved.keys() & _CATALOG_CLAIMS
                and saved.get("source_type", "upload") == "upload"
                and saved.get("canonical_id", owner) == owner
                and saved.get("provider", "apple") == "apple"
                and saved.get("catalog_id", catalog) == catalog
                and saved.get("library_item_id", handle) == handle
                and _purchase_receipt(
                    history, catalog, handle, owner, saved.get("artist"), saved.get("title")
                )
            )
        if (
            not include_public and saved.keys() <= {
                "canonical_id", "provider", "catalog_id", "library_item_id", "apple_cloud_status",
                "source_type", "artist", "title", "album", "duration_ms", "isrc", "artwork_url",
                "tags", "explicit", "content_rating", "audio_traits", "album_id", "disc_number",
                "track_number", "media", "is_playable",
            }
            and saved.get("canonical_id") == owner and saved.get("provider") == "apple"
            and saved.get("catalog_id") == catalog and saved.get("library_item_id") == handle
            and saved.get("source_type") == "upload"
            and saved.get("apple_cloud_status") == "Purchased"
            and normalize_isrc(saved.get("isrc"))
            and all(_identifier(saved.get(key)) for key in ("artist", "title", "album"))
            and type(saved.get("duration_ms")) is int and saved["duration_ms"] > 0
            and _purchase_receipt(history, catalog, handle, owner, saved["artist"], saved["title"])
        ):
            history.direct[catalog] = dict(saved, id=rid)
            return True
    except (ValueError, RecursionError, InvalidOperation):
        pass
    return False


def _direct_description(saved, track):
    """A primary-only purchase has no equivalent and may lack a catalog expansion."""
    from music_brain.matching.ytm_upload_inventory import _literal

    raw = track.raw_metadata
    handle = saved["library_item_id"]
    code = normalize_isrc(saved["isrc"])
    return (
        track.provider == "apple" and track.catalog_id == saved["catalog_id"]
        and track.library_item_id == handle and raw.get("library_id") == handle
        and raw.get("catalog_id") == track.catalog_id and raw.get("name") == track.title
        and raw.keys() <= {
            "library_id", "catalog_id", "name", "isrc", "content_rating", "audio_traits",
            "album_id", "disc_number", "track_number", "media", "is_playable",
        }
        and raw.get("media", "audio") == "audio" and raw.get("is_playable", True) is True
        and track.explicit is not True and track.content_rating in (None, "clean")
        and raw.get("content_rating") == track.content_rating
        and all(v is None or normalize_isrc(v) == code for v in (track.isrc, raw.get("isrc")))
        and type(track.duration_ms) is int and track.duration_ms == saved["duration_ms"]
        and all(_literal(getattr(track, k)) == _literal(saved[k])
                for k in ("artist", "title", "album"))
    )


def _current_direct_purchase(history, catalog, track, blocked):
    saved = history.direct[catalog]
    purchase = getattr(track, "_apple_purchase_id", None)
    return (
        _direct_description(saved, track)
        and isinstance(purchase, str) and valid_apple_id(purchase)
        and _purchase_key(purchase) not in history.claims
        and all(_purchase_key(purchase) not in index for index in history.snapshots)
        and saved["canonical_id"] not in blocked
        and history.claims[_purchase_key(catalog)]["canonical_id"] not in blocked
    )


def _fallback_purchase_vetoes(conn, include_public):
    """Either checkpoint can reserve a private fallback, even after claim loss.

    A Purchased status alone is normal for a public catalog owner. Check the
    physical binding independently of the recorded owner: a rebind or a stale
    source_type must not turn the old Favorite into a new Like or a deletion.
    """
    rows = conn.execute(
        """WITH fallback(catalog, handle, owner, resolved) AS (
               SELECT physical_catalog_id, library_item_id, binding_canonical_id, 0
               FROM like_fallback_claims
               WHERE provider='apple' AND scope='likes' AND representation='recording_fallback'
               UNION
               SELECT r.value->>'catalog_id', r.value->>'library_item_id',
                      r.value->>'binding_canonical_id', r.value->>'resolved_purchase' IS NOT NULL
               FROM sync_snapshots s, json_each(
                 CASE WHEN json_valid(s.snapshot_json) THEN s.snapshot_json END
               ) r
               WHERE s.provider='apple' AND s.scope IN ('likes','live:likes')
                 AND r.type='object' AND r.value->>'representation'='recording_fallback'
           )
           SELECT f.catalog, f.handle, m.library_item_id
           FROM fallback f
           LEFT JOIN tracks t ON t.canonical_id=f.owner
           LEFT JOIN track_provider_map m ON m.id IN (
               SELECT id FROM track_provider_map WHERE provider='apple' AND catalog_id=f.catalog
               UNION ALL
               SELECT id FROM track_provider_map WHERE provider='apple' AND library_item_id=f.handle
           )
           LEFT JOIN tracks b ON b.canonical_id=m.canonical_id
           LEFT JOIN track_provider_aliases a ON a.provider='apple' AND a.catalog_id=f.handle
           WHERE t.source_type IN ('upload','local') OR t.local_file_path IS NOT NULL
              OR b.source_type IN ('upload','local') OR b.local_file_path IS NOT NULL
              OR EXISTS (
                  SELECT 1 FROM json_each(CASE WHEN json_valid(m.raw_json) THEN m.raw_json END)
                  WHERE (key IN ('source_type','source_kind') AND atom IN ('upload','local'))
                     OR (key='apple_library_only' AND atom)
              )
              OR EXISTS (
                  SELECT 1 FROM json_each(CASE WHEN json_valid(a.raw_json) THEN a.raw_json END)
                  WHERE (key IN ('source_type','source_kind') AND atom IN ('upload','purchase'))
                     OR (key='apple_library_only' AND atom)
              )
              OR ((? OR (t.canonical_id IS NOT NULL AND t.source_type IS NULL)
                     OR a.id IS NOT NULL) AND (
                  f.resolved OR CASE WHEN json_valid(m.raw_json)
                                     THEN m.raw_json->>'apple_cloud_status'='Purchased' END
              ))""",
        (include_public,),
    )
    for catalog, handle, bound in rows:
        if isinstance(catalog, str) and valid_apple_id(catalog):
            # Even without a usable handle the catalog number vetoes a loss.
            yield catalog, handle if valid_library_song_id(handle) else bound


def claimed_purchases(conn, *, include_public=False, history=None):
    """Release a direct veto only for a current claim with two exact receipts."""
    claimed = set(_fallback_purchase_vetoes(conn, include_public))
    if not claimed:
        return claimed
    history = history or _PurchaseHistory(conn)
    for catalog, handle, owner, raw, rid in conn.execute(
        """SELECT c.physical_catalog_id, c.library_item_id, c.binding_canonical_id,
                  m.raw_json, m.id
           FROM like_fallback_claims c
           JOIN tracks t ON t.canonical_id=c.binding_canonical_id
           JOIN track_provider_map m ON m.canonical_id=c.binding_canonical_id
              AND m.provider='apple' AND m.catalog_id=c.physical_catalog_id
              AND m.library_item_id=c.library_item_id
           WHERE c.provider='apple' AND c.scope='likes' AND c.representation='recording_fallback'
             AND t.source_type='upload' AND t.local_file_path IS NULL
             AND m.status='active' AND (
               m.match_tier IN ('isrc','strict_meta') OR
               (m.match_tier='manual' AND CASE WHEN json_valid(m.raw_json)
                  THEN m.raw_json->>'apple_cloud_status' IN ('Matched','Uploaded') END)
             )
             AND NOT EXISTS (
               SELECT 1 FROM track_provider_aliases x
               WHERE x.provider='apple' AND x.canonical_id=c.binding_canonical_id
               UNION ALL
               SELECT 1 FROM track_provider_aliases x
               WHERE x.provider='apple' AND x.catalog_id=c.library_item_id
               UNION ALL
               SELECT 1 FROM track_provider_aliases x
               WHERE x.provider='apple' AND x.library_item_id=c.library_item_id
               UNION ALL
               SELECT 1 FROM track_provider_map x
               WHERE x.provider='apple' AND x.id!=m.id
                 AND x.catalog_id IN (c.physical_catalog_id,c.library_item_id)
               UNION ALL
               SELECT 1 FROM track_provider_map x
               WHERE x.provider='apple' AND x.id!=m.id
                 AND x.library_item_id=c.library_item_id
             )"""
    ):
        if (
            (catalog, handle) in claimed and valid_library_song_id(handle)
            and _direct_fallback(history, catalog, handle, owner, raw, rid,
                                 include_public=include_public)
        ):
            claimed.remove((catalog, handle))
    return claimed


def purchase_favorites(conn, apple, uploads, *, identities=(), direct=None):
    """Reserve paired numeric IDs, keeping proof only for the exact Favorite on this read.

    A None value also holds sparse repeats that no longer carry a private handle.
    The raw reader supplies a direct output map to check both sources. Downstream
    consumers require its completed verification on the current Favorite.
    The caller must never use this result for playlist or library membership.
    """
    favorites = apple.get("likes")
    if favorites is None:
        return {}
    history = _PurchaseHistory(conn)
    expected = {catalog for catalog, _ in claimed_purchases(conn, history=history)}
    if not uploads and not history.direct:
        return dict.fromkeys(expected)
    paired = {
        row["catalog_id"]: row for row in conn.execute(
            """SELECT * FROM track_provider_map WHERE provider='apple'
               AND library_item_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(uploads)),),
        )
        if row["catalog_id"] and valid_apple_id(row["catalog_id"])
        and uploads[row["library_item_id"]]["id"] < 0
    }
    if not paired and not history.direct:
        return dict.fromkeys(expected)
    protected = paired.keys() | history.direct.keys()
    seen = defaultdict(list)
    for t in favorites:
        if isinstance(t, RemoteTrack) and t.provider == "apple" and t.catalog_id in protected:
            seen[t.catalog_id].append(t)
    # A dropped handle (including a purchase now decoded as a local upload)
    # cannot authorize a loss of the linked public Like. Only reserve existing
    # physical Favorites, never every purchase in the library.
    identities = set(identities)
    for rows in apple.values():
        identities.update(getattr(rows, "library_identities", ()))
    result = dict.fromkeys(expected | seen.keys() | history.direct.keys())
    blocked = upload_disputes(conn, uploads | history.direct)
    try:
        for rows in history.rows:
            for row in rows:
                key = row.get("catalog_id")
                if isinstance(key, str) and key in paired and row.get("resolved_purchase"):
                    result[key] = None
        if len(history.rows) != 2 or not seen:
            return result
        candidates = {}
        for catalog, copies in seen.items():
            track = copies[0]
            if catalog in history.direct:
                if (
                    len(copies) == 1 and _current_direct_purchase(history, catalog, track, blocked)
                    and (direct is not None or getattr(track, "_verified_apple_purchase", None)
                         == (catalog, track.library_item_id, track._apple_purchase_id))
                ):
                    candidates[catalog] = track
                continue
            primary = paired[catalog]
            handle = primary["library_item_id"]
            alias = uploads[handle]
            owner = alias["canonical_id"]
            if (
                len(copies) != 1 or track.library_item_id != handle
                or not valid_library_song_id(handle)
                or primary["id"] <= 0 or primary["canonical_id"] != owner
                or primary["status"] != "active"
                or primary["match_tier"] not in ("manual", "isrc")
                or alias["library_item_id"] is not None
                or not _purchase_matches(track, primary, alias)
                or not _purchase_receipt(
                    history, catalog, handle, owner, track.artist, track.title,
                    purchase=track.raw_metadata["resolved_purchase"], blocked=blocked,
                )
            ):
                continue
            candidates[catalog] = track
        if candidates:
            disputed = _purchase_conflicts(
                conn, candidates, paired, uploads, identities, apple, history.direct
            )
            for catalog in candidates.keys() - disputed:
                if catalog in history.direct:
                    # Release only the loss veto. Never manufacture a purchase equivalent.
                    del result[catalog]
                    if direct is not None:
                        direct[catalog] = candidates[catalog]
                else:
                    result[catalog] = candidates[catalog].model_copy(deep=True)
    except (ValueError, RecursionError, InvalidOperation):
        return dict.fromkeys(result)
    return result


def reserved_upload(track: object, private, *, favorites=None) -> bool:
    """No library or Favorite observation can authorize reuse of a private playlist ID."""
    if not isinstance(track, RemoteTrack) or track.provider != "apple":
        return False
    if favorites and track.catalog_id in favorites:
        return favorites[track.catalog_id] != track
    return track.catalog_id in private or conflicts_with_upload(track, private)


def guard_apple_import(
    conn, dump: ProviderDump, *, receipts=None, purchases=None, frozen=None,
) -> ProviderDump:
    """Reject conflicting imports before deduplication loses the library handle.

    Favorites and unpaired playlists do not always have playlist coverage.
    Withhold only the affected observations and keep their last checkpoints.
    """
    from music_brain.routine.adoption import _retained_apple_catalog

    private = upload_owners(conn)
    favorites = purchase_favorites(
        conn, {"likes": dump.liked_tracks, "apple_library": dump.extra_library_tracks,
               **{i: p.tracks for i, p in enumerate(dump.playlists)}},
        private, identities=dump.like_identities,
    )
    if receipts is None:
        receipts = {}
    if purchases is not None:
        purchases.update({
            key: t.raw_metadata["resolved_purchase"]
            for key, t in favorites.items() if t is not None
        })
    updates = {"favorites_complete": False} if None in favorites.values() else {}
    for collection, complete in (
        ("liked_tracks", "favorites_complete"),
        ("extra_library_tracks", "library_complete"),
    ):
        rows = getattr(dump, collection)
        proof = favorites if collection == "liked_tracks" else None
        kept = [
            t for t in rows if not reserved_upload(t, private, favorites=proof)
            and getattr(t, "_apple_retained_purchase", None) is None
            and not _retained_apple_catalog(t)
        ]
        if len(kept) != len(rows):
            updates[collection] = kept
            updates[complete] = False
    playlists = []
    blocked = None
    purchases_only = {
        key for key, owner in private.items()
        if owner["id"] > 0 and isinstance(raw := load_json(owner["raw_json"]), dict)
        and raw.get("source_kind") == "purchase"
    }
    paired = dict(conn.execute(
        "SELECT provider_playlist_id, playlist_id FROM playlist_provider_map WHERE provider='apple'"
    ))
    fallbacks = set()
    for playlist in dump.playlists:
        conflict = any(conflicts_with_upload(t, private) for t in playlist.tracks)
        retained = {
            t.catalog_id for t in playlist.tracks if t.catalog_id in purchases_only
            or getattr(t, "_apple_retained_purchase", None) is not None
        }
        verified = False
        if not conflict and playlist.tracks_complete and any(
            t.catalog_id in private for t in playlist.tracks
        ):
            # Freeze proof before the matcher refreshes bindings and ownership.
            if blocked is None:
                blocked = upload_disputes(conn, private)
            verified = _audit_receipts(conn, playlist, private, blocked, receipts)
        pid = paired.get(playlist.provider_playlist_id)
        if not verified and (retained or (
            purchases_only and pid and _reserved_playlist(conn, "playlist:" + pid, purchases_only)
        )):
            conflict = True
        numeric = {i: t for i, t in enumerate(playlist.tracks) if _retained_apple_catalog(t)}
        aliases = [t for t in playlist.tracks if getattr(t, "_apple_library_alias", None)]
        if conflict or (
            (numeric or aliases)
            and not _audit_retained_catalogs(conn, playlist, pid, numeric, aliases)
        ):
            playlist = playlist.model_copy(
                update={"tracks": [], "tracks_complete": False, "apple_evidence": None}
            )
        elif frozen is not None:
            # This read supplied membership only. Reindexing the purchase as
            # an upload would erase its original library ID and recording clock.
            frozen.update({("apple", c): private[c]["canonical_id"] for c in retained})
            fallbacks.update(t.catalog_id for t in numeric.values())
        playlists.append(playlist)
    guarded = dump.model_copy(update={**updates, "playlists": playlists})
    if fallbacks:
        from music_brain.matching.matcher import CopyObservations

        # Only an independent catalog read can refresh the recording. The
        # fallback may emit a different clock than the saved upload matched.
        for track in chain(
            guarded.liked_tracks, guarded.extra_library_tracks, *(p.tracks for p in playlists)
        ):
            if track.provider != "apple" or track.catalog_id not in fallbacks:
                continue
            if CopyObservations.can_check_release("apple", track.catalog_id, track.raw_metadata):
                fallbacks.remove(track.catalog_id)
        for catalog, owner in conn.execute(
            """SELECT catalog_id, canonical_id FROM track_provider_bindings
               WHERE provider='apple' AND status='active'
               AND catalog_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(fallbacks)),),
        ):
            frozen["apple", catalog] = owner
    return guarded


def _audit_retained_catalogs(conn, playlist, pid, numeric, aliases):
    """Recheck a playlist-only catalog fallback in the audit transaction."""
    from music_brain.ingest.apple import bound_library_owner, playlist_coverage

    if not pid or not playlist.tracks_complete or not established_owner(
        "apple", playlist.is_owner, playlist.is_collaborative
    ):
        return False
    evidence = playlist.apple_evidence
    if evidence and (
        not evidence.membership_complete
        or evidence.occurrences != [(t.catalog_id, t.library_item_id) for t in playlist.tracks]
    ):
        return False
    coverage = playlist_coverage(conn, pid)
    return all(
        coverage.retains_catalog(track, position=i) for i, track in numeric.items()
    ) and all(
        t.catalog_id in coverage.library_aliases
        and bound_library_owner(coverage, t.catalog_id) == t._apple_library_alias
        for t in aliases
    )


def _audit_receipts(conn, playlist, owners, blocked, receipts):
    # Use the same fresh metadata, alias and multiplicity checks as live planning.
    from music_brain.routine.adoption import _apple_uploads_match

    if not established_owner("apple", playlist.is_owner, playlist.is_collaborative):
        return
    evidence = playlist.apple_evidence
    if evidence and (
        not evidence.membership_complete
        or evidence.occurrences != [(t.catalog_id, t.library_item_id) for t in playlist.tracks]
    ):
        return
    remote = playlist.provider_playlist_id
    pair = conn.execute(
        "SELECT playlist_id FROM playlist_provider_map "
        "WHERE provider='apple' AND provider_playlist_id=?", (remote,)
    ).fetchone()
    if not pair:
        return
    scope = "playlist:" + pair[0]
    saved = saved_uploads(conn, scope, owners, blocked, remotes={scope: remote})
    if not saved or not _apple_uploads_match(conn, playlist.tracks, saved, owners, manual=False):
        return
    # A repeated physical song has no per-copy handle. Reuse only the
    # already proven order, never infer new owners from an audit position.
    seen = Counter()
    prior = {}
    for pos, track in enumerate(playlist.tracks):
        catalog = track.catalog_id
        if catalog not in saved:
            continue
        receipt = saved[catalog][seen[catalog]]
        if pos != receipt.position and (
            len(saved[catalog]) > 1 or not conn.execute(
                "SELECT 1 FROM playlist_item_provider_map WHERE provider='apple' "
                "AND playlist_item_id=? AND provider_item_id=?",
                (receipt.item_id, f"{remote}:{catalog}"),
            ).fetchone()
        ):
            return
        seen[catalog] += 1
        prior[pos] = receipt.row
    receipts[pair[0], remote] = prior
    return True


def upload_owners(
    conn, catalogs: set[str] | None = None, *, legacy=False
) -> dict[str, sqlite3.Row]:
    """Include disputed owners so a missing upload label cannot bypass the hold."""
    if catalogs is not None and not catalogs:
        return {}
    source = (
        "COALESCE(t.source_type,'catalog')='catalog'" if legacy
        else f"(t.source_type='upload' OR {_FILE_PURCHASE})"
    )
    subset = "AND b.catalog_id IN (SELECT value FROM json_each(?))" if catalogs else ""
    # Probe the primary and alias indexes directly. Correlating the UNION
    # view below would scan every Apple binding once for each upload.
    return {
        row["catalog_id"]: row
        for row in conn.execute(
            f"""
            SELECT b.id, b.catalog_id, b.canonical_id, b.library_item_id, b.status, b.raw_json,
                   t.display_artist, t.display_title, t.display_album, t.duration_ms, t.isrc,
                   t.source_type, t.local_file_path,
                   EXISTS (
                     SELECT 1 FROM track_provider_aliases a
                     WHERE a.canonical_id=b.canonical_id AND a.provider='apple'
                   ) AS aliased,
                   EXISTS (
                     SELECT 1 FROM track_provider_map other
                     WHERE other.provider='apple' AND other.catalog_id=b.catalog_id
                       AND other.id!=b.id
                     UNION ALL
                     SELECT 1 FROM track_provider_map other
                     WHERE other.provider='apple' AND other.library_item_id=b.catalog_id
                       AND other.id!=b.id
                     UNION ALL
                     SELECT 1 FROM track_provider_aliases a
                     WHERE a.provider='apple' AND a.library_item_id=b.catalog_id
                   ) AS disputed
            FROM track_provider_bindings b JOIN tracks t USING (canonical_id)
            WHERE b.provider='apple' AND b.catalog_id GLOB 'i.*' AND {source} {subset}
        """,
            (json.dumps(sorted(catalogs)),) if catalogs else (),
        )
    }


def upload_metadata_matches(raw, owner, *, legacy=False):
    """Old bindings can omit the upload label. No explicit claim can contradict it."""
    catalog = owner["catalog_id"]
    return (
        isinstance(raw, dict)
        and raw.get("apple_library_only") is True
        and raw.get("removal_unverified", legacy) is True
        and raw.get("source_type", "upload") == "upload"
        and raw.get("source_kind", "upload") == "upload"
        and not raw.get("isrc")
        and not raw.keys() & _CATALOG_CLAIMS
        and raw.get("provider", "apple") == "apple"
        and raw.get("catalog_id", catalog) == catalog
        and raw.get("library_id", catalog) == catalog
        and raw.get("library_item_id") in (None, catalog)
        and raw.get("canonical_id", owner["canonical_id"]) == owner["canonical_id"]
    )


def _private_document(payload):
    """Never overwrite a conflicting duplicate key when proving a private occurrence."""
    from music_brain.matching.ytm_upload_inventory import _load

    try:
        return _load(payload)
    except (ValueError, RecursionError):
        return None


def _private_purchase(owner, catalog, raw):
    """A cross-bound upload may own an Apple purchase, never a new catalog slot."""
    from music_brain.matching.ytm_upload_inventory import _literal

    labels = ("artist", "title", "album")
    return (
        owner["source_type"] == "upload" and owner["local_file_path"] is None
        and not owner["aliased"] and owner["library_item_id"] == catalog
        and isinstance(raw, dict) and raw.keys() == {
            *labels, "duration_ms", "catalog_id", "library_id",
            "source_kind", "apple_library_only", "removal_unverified",
        }
        and raw["source_kind"] == "purchase" and raw["apple_library_only"] is True
        and raw["removal_unverified"] is True
        and raw["catalog_id"] == raw["library_id"] == catalog
        and all(_identifier(raw[key]) and _literal(raw[key]) == _literal(owner["display_" + key])
                for key in labels)
        and type(raw["duration_ms"]) is type(owner["duration_ms"]) is int
        and min(raw["duration_ms"], owner["duration_ms"]) > 0
        and abs(raw["duration_ms"] - owner["duration_ms"]) <= 3000
    )


def _eligible(owner, catalog, raw):
    return (
        valid_library_song_id(catalog)
        and not owner["disputed"]
        and owner["id"] > 0
        and owner["status"] == "active"
        and owner["library_item_id"] in (None, catalog)
        and not owner["isrc"]
        and (
            upload_metadata_matches(raw, owner, legacy=owner["source_type"] in (None, "catalog"))
            or _private_purchase(owner, catalog, raw)
        )
    )


@dataclass(frozen=True, slots=True)
class _Receipt:
    item_id: str
    logical: str
    # A newer audit can see an unrelated insertion before a stable handle.
    # Position-bearing maps must still match both positions in _mapped.
    position: int = field(compare=False)
    group: str | None
    revision: int | None
    # The audit can omit a handle the live checkpoint retained.
    has_handle: bool = field(compare=False)
    row: dict = field(compare=False, repr=False)
    purchase: PurchaseOccurrence | None = None


_FALLBACK = {"binding_canonical_id", "representation", "group_id", "group_revision"}
_FIELDS = _FALLBACK | {
    "item_id",
    "canonical_id",
    "catalog_id",
    "library_item_id",
    "historical_library_item_id",
    "position",
    "artist",
    "title",
    "added_at",
    "append_acknowledged",
    "removal_unverified",
}


def _identifier(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _receipts(items, owners, *, live=None):
    """One physical Apple song can occupy several independently owned playlist rows."""
    groups = defaultdict(list)
    # Count every competing claim with the same numeric identity as the
    # decoder, even if a non-private row spells an ID with leading zeros.
    # Only the canonical spelling below can establish positive proof.
    counts = Counter()
    for row in items:
        key = str(row.get("item_id"))
        if key.isdecimal():
            try:
                counts[str(int(key))] += 1
            except ValueError:
                return None
    other_owners = set()
    for pos, row in enumerate(items):
        catalog = row.get("catalog_id")
        logical = row.get("canonical_id")
        if not _identifier(catalog) or not _identifier(logical):
            return None
        for key in ("library_item_id", "historical_library_item_id"):
            handle = row.get(key)
            if handle is not None and (
                not isinstance(handle, str) or (handle in owners and handle != catalog)
            ):
                return None
        if catalog not in owners:
            other_owners.add(logical)
            other_owners.add(str(row.get("binding_canonical_id") or ""))
            continue
        physical = owners[catalog]["canonical_id"]
        rid = row.get("item_id")
        if live is not None and "item_id" not in row:
            # An audit reports physical membership without local item IDs.
            # Recover only a unique exact occurrence. _mapped independently
            # checks its live ID against the scoped Apple occurrence map.
            # No position, group link or handle can create a fallback receipt.
            prior = live.get(catalog, ())
            if (
                len(prior) != 1 or prior[0].logical != logical or logical != physical
                or row.get("library_item_id") != catalog
                or row.get("removal_unverified") is not True
            ):
                return None
            rid = prior[0].item_id
            counts[rid] += 1
        if (
            row.keys() - _FIELDS
            or not (type(rid) is int or isinstance(rid, str))
            or not str(rid).isascii()
            or not str(rid).isdecimal()
            or str(rid).startswith("0")
            or counts[str(rid)] != 1
            or row.get("library_item_id") not in (None, catalog)
            or row.get("historical_library_item_id") not in (None, catalog)
            or row.get("removal_unverified", True) is not True
            or row.get("append_acknowledged", True) is not True
            or type(row.get("position", pos)) is not int
            or row.get("position", pos) != pos
        ):
            return None
        group, revision = row.get("group_id"), row.get("group_revision")
        if logical == physical:
            if row.keys() & _FALLBACK:
                return None
        elif (
            row.get("representation") != "recording_fallback"
            or row.get("binding_canonical_id") != physical
            or not _identifier(group)
            or type(revision) is not int
            or not 0 < revision < 2**63
        ):
            return None
        identified = bool(row.get("library_item_id") or row.get("historical_library_item_id"))
        groups[catalog].append(_Receipt(str(rid), logical, pos, group, revision, identified, row))
    if any(
        owners[catalog]["canonical_id"] in other_owners or item.logical in other_owners
        for catalog, receipts in groups.items()
        for item in receipts
    ):
        return None
    return groups


def _legacy_restriction(remote, catalog, logical):
    # A verified positional map can acquire its actual handle on the next
    # checkpoint. Pin the scoped library song, never an inferred position.
    return {
        "catalog_id": catalog,
        "canonical_id": logical,
        "provider_item_id": f"{remote}:{catalog}",
    }


def _mapped(conn, pid, remote, groups, public, owners, blocked):
    """Check the actual occurrence map. A matching track elsewhere is insufficient."""
    from music_brain.matching.ytm_upload_inventory import _literal

    links = {}
    counts = Counter()
    claimed = {r.item_id: catalog for catalog, receipts in groups.items() for r in receipts}
    # A misfiled occurrence in another playlist can still carry this remote's
    # prefix. Check it on replay as well as when first decoding the playlist.
    for handle, item_ids in apple_handle_claims(conn, remote).items():
        if handle in owners and any(claimed.get(str(i)) != handle for i in item_ids):
            return False
    prefix = remote + ":"
    for row in conn.execute(
        """SELECT i.id, i.canonical_id, i.deleted_at, i.provider_item_meta_json,
                  m.provider_item_id, t.source_type
           FROM playlist_items i JOIN tracks t USING(canonical_id)
           LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='apple'
           WHERE i.playlist_id=?""",
        (pid,),
    ):
        key = row["provider_item_id"]
        if key and key.startswith(prefix):
            catalog = key[len(prefix) :].rsplit(":", 1)[-1].split("#", 1)[0]
            if catalog in owners and claimed.get(str(row["id"])) != catalog:
                return False
        if row["deleted_at"] is not None:
            continue
        links[str(row["id"])] = row
        counts[row["canonical_id"]] += 1
    # Two different, linked physical songs can each have their own receipt
    # for the same logical release. Count all proven occurrences together.
    expected = Counter(r.logical for receipts in groups.values() for r in receipts)
    physical_ids = {owners[key]["canonical_id"] for key in groups}
    if any(counts[cid] != expected[cid] for cid in {*expected, *physical_ids}):
        return False
    pending = set()
    ytm_pins = None
    for catalog, receipts in groups.items():
        owner = owners[catalog]
        physical = owner["canonical_id"]
        raw = _private_document(owner["raw_json"])
        if physical in blocked or not _eligible(owner, catalog, raw):
            return False
        purchase = raw.get("source_kind") == "purchase"
        multiple_owners = len({r.logical for r in receipts}) > 1
        for ordinal, item in enumerate(receipts):
            link = links.get(item.item_id)
            if (
                not link
                or link["canonical_id"] != item.logical
                or item.logical in blocked
                or link["source_type"] == "local"
            ):
                return False
            key = link["provider_item_id"]
            handles = {f"{remote}:{catalog}"}
            if item.position == public[catalog][ordinal].position:
                handles.add(f"{remote}:{item.position}:{catalog}")
                if ordinal:
                    handles.add(f"{remote}:{catalog}#{item.position}")
            if key not in handles:
                return False
            if not item.has_handle:
                # The planner can resolve a single outstanding position per
                # recording. Multiple candidates would create an ownership hold.
                if multiple_owners:
                    return False
                if not apple_playlist_handle(link, remote):
                    if item.logical in pending:
                        return False
                    pending.add(item.logical)
            payload = link["provider_item_meta_json"]
            meta = _private_document(payload) if payload is not None else {}
            ambiguous = False
            if purchase:
                # An acknowledged, still-held append must keep its original
                # position. A historical handle cannot identify that append.
                positional = key != f"{remote}:{catalog}"
                if (
                    len(receipts) != 1 or item.group or counts[physical] != 1
                    or not isinstance(meta, dict) or "apple_private" in meta
                    or (positional and not apple_positional_purchase.verified_append(
                        conn, key, remote, catalog, item, public[catalog][0], meta
                    ))
                    or item.row.get("append_acknowledged")
                    is not public[catalog][0].row.get("append_acknowledged")
                    or any(
                        "item_id" not in row
                        or any(_literal(row.get(k, raw[k])) != _literal(raw[k])
                               for k in ("artist", "title"))
                        for row in (item.row, public[catalog][0].row)
                    )
                ):
                    return False
                proof = PurchaseOccurrence(
                    pid, remote, item.item_id, physical, catalog,
                    position=item.position if positional else None,
                )
                receipts[0] = replace(item, purchase=proof)
                # Membership only. The planner preserves this hold and
                # keeps the item quiet across every provider.
                ambiguous = (
                    meta.get("live") is True and meta.get("apple_ownership_ambiguous") is True
                )
            if isinstance(meta, dict) and "apple_private" in meta:
                if (
                    meta.get("live") is not True or item.group or len(receipts) != 1
                    or meta.pop("apple_private") != _legacy_restriction(remote, catalog, physical)
                ):
                    return False
            if isinstance(meta, dict) and "ytm_private" in meta:
                # A shared item needs two independent receipts. The YouTube
                # restriction cannot substitute for any Apple identity check.
                if ytm_pins is None:
                    ytm_pins = shared_private_restrictions(conn, pid)
                pin = ytm_pins.get(item.item_id)
                expected_meta = {"live": True, "ytm_private": pin}
                if ambiguous:
                    expected_meta["apple_ownership_ambiguous"] = True
                if not pin or meta != expected_meta:
                    return False
            elif not (ambiguous and len(meta) == 2) and meta not in (
                {},
                {"live": True},
                {"live": True, "local_to": "apple"},
                {"provider": "apple", "catalog_id": key},
            ):
                return False
            # A pointer alone cannot supply a historical receipt. Require the
            # named physical and logical owners to still be linked as well.
            if (
                item.group
                and not conn.execute(
                    """SELECT 1 FROM recording_groups g
                   JOIN recording_group_members a USING(group_id)
                   JOIN recording_group_members b USING(group_id)
                   WHERE g.group_id=? AND g.revision>=?
                     AND a.canonical_id=? AND b.canonical_id=?""",
                    (item.group, item.revision, physical, item.logical),
                ).fetchone()
            ):
                return False
    return True


def _reserved(row, owners, *, manual):
    """An existing private handle or receipt is a veto even if it cannot prove membership."""
    if any(
        isinstance(value := row.get(key), str) and value in owners
        for key in ("library_item_id", "historical_library_item_id")
    ):
        return True
    catalog = row.get("catalog_id")
    if not isinstance(catalog, str) or catalog not in owners:
        return False
    # Manual initial pairing also handles older user mappings that have no
    # private Apple document, handle, protection flag or fallback receipt.
    return (
        not manual or owners[catalog]["raw_json"] is not None
        or bool(row.keys() & (_FALLBACK | {"removal_unverified"}))
    )


def _mapped_upload(conn, scope, catalogs):
    remote = conn.execute(
        "SELECT provider_playlist_id FROM playlist_provider_map "
        "WHERE playlist_id=? AND provider='apple'", (scope[9:],),
    ).fetchone()
    if remote and not apple_handle_claims(conn, remote[0]).keys().isdisjoint(catalogs):
        return True
    mapped = conn.execute(
        """SELECT m.provider_item_id FROM playlist_items i
           JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
           WHERE i.playlist_id=? AND i.deleted_at IS NULL AND m.provider='apple'
             AND m.provider_item_id GLOB '*:i.*'""",
        (scope[9:],),
    )
    return any(key.rsplit(":", 1)[-1].split("#", 1)[0] in catalogs for (key,) in mapped)


def _reserved_playlist(conn, scope, catalogs):
    """A surviving map or either prior receipt can veto an omission."""
    return _mapped_upload(conn, scope, catalogs) or any(
        _reserved(row, catalogs, manual=False)
        for (payload,) in conn.execute(
            """SELECT snapshot_json FROM sync_snapshots
               WHERE provider='apple' AND scope IN (?,?)""",
            (scope, "live:" + scope),
        )
        for row in _json_items(payload) or ()
    )


def saved_uploads(conn, scope, owners, blocked, *, remotes=None, manual=False):
    """Return per-song receipts, or None for incomplete or disputed upload history."""
    if not owners:
        return {}
    snapshots = {}
    seen = False
    for name, payload, complete in conn.execute(
        """SELECT scope, snapshot_json, latest_read_complete FROM sync_snapshots
           WHERE provider='apple' AND scope IN (?,?)""",
        (scope, "live:" + scope),
    ):
        document = _private_document(payload)
        items = _json_items(document) if isinstance(document, (dict, list)) else None
        seen |= any(_reserved(row, owners, manual=manual) for row in items or ())
        snapshots[name] = items if complete == 1 else None
    if not seen:
        # Both receipts can have been shortened by an older sync. A surviving
        # Apple mapping still reserves the item, even if it names a different
        # logical recording. It cannot establish membership on its own.
        if _mapped_upload(conn, scope, owners):
            return None
        return {}
    if len(snapshots) != 2 or not all(snapshots.values()):
        return None
    groups = _receipts(snapshots["live:" + scope], owners)
    if not groups:
        return None
    public = _receipts(snapshots[scope], owners, live=groups)
    if groups != public:
        return None
    remote = conn.execute(
        f"""SELECT p.provider_playlist_id
            FROM playlist_provider_map p JOIN playlists l USING(playlist_id)
            WHERE p.provider='apple' AND p.playlist_id=? AND l.deleted_at IS NULL
              AND l.sync_mode='two_way' AND {owned_playlist_sql("p.playlist_id")}
              AND NOT EXISTS (
                SELECT 1 FROM pending_playlist_writes w
                WHERE w.scope=? OR (w.provider='apple' AND w.remote_id=p.provider_playlist_id)
              )""",
        (scope[9:], scope),
    ).fetchone()
    if (
        not remote
        or not _identifier(remote[0])
        or (remotes is not None and remotes.get(scope) != remote[0])
    ):
        return None
    if not _mapped(conn, scope[9:], remote[0], groups, public, owners, blocked):
        return None
    if not apple_positional_purchase.consistent_slots(groups, snapshots.values()):
        return None
    return groups


def upload_disputes(conn, owners):
    if not owners:
        return set()
    blocked = set().union(*pending_review_blocks(conn).values())
    blocked.update(
        row[0]
        for row in conn.execute(
            """SELECT canonical_id FROM track_provider_map
               WHERE provider='apple' AND status='needs_review'"""
        )
    )
    if exclusions := load_exclusions(conn):
        identities = linked_identities(conn)
        ids = {row["canonical_id"] for row in owners.values()}
        for cid, provider, key in conn.execute(
            """SELECT canonical_id, provider, catalog_id FROM track_provider_bindings
               WHERE status='active' AND catalog_id!=''
                 AND canonical_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(ids)),),
        ):
            identities.setdefault(cid, set()).add((provider, key))
        for cid in ids:
            pairs = combinations(identities.get(cid, ()), 2)
            if any(canonical_pair(*a, *b) in exclusions for a, b in pairs):
                blocked.add(cid)
    return blocked
