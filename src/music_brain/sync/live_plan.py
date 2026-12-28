"""Index catalog observations."""

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from itertools import batched

from music_brain.db import utcnow
from music_brain.ingest.artwork import sanitize_artwork_url
from music_brain.ingest.models import RemoteTrack, valid_library_song_id
from music_brain.ingest.playback import playback_fields
from music_brain.ingest.sanitize import scrub
from music_brain.ingest.snapshots import (
    latest_spotify_save,
)
from music_brain.ingest.spotify import opaque_saved_track
from music_brain.like_claims import (
    ambiguous_library_catalogs,
)
from music_brain.matching.exclusions import linked_identities, load_exclusions, pair_excluded
from music_brain.matching.matcher import (
    CopyObservations,
    Obs,
    _alias_evidence,
    _match,
    _merge_rating,
    _observation,
    _private_source,
    _public_track,
    _retain_recording_evidence,
    _stored_slots,
    _track_id,
    apple_upload_conflicts,
    title_features,
)
from music_brain.matching.normalize import (
    library_title_key,
    normalize_isrc,
)
from music_brain.matching.recording_groups import (
    group_track_ids,
    reconcile_provider_fallbacks,
)
from music_brain.matching.uploads import (
    APPLE_CLOUD_UPLOAD_OWNER,
    STANDALONE_YTM_INVENTORY,
    disputed_private_videos,
    remember_private_videos,
    strict_upload_pairs,
)
from music_brain.sync.catalog_disappearance import (
    _trusted_id,
)
from music_brain.sync.snapshots import (
    _like_payload,
    load_json,
)
from music_brain.sync.ytm_like_evidence import _document
from music_brain.sync.ytm_unlikes import _ordinary as _ordinary_like_copy
from music_brain.sync.ytm_video_likes import (
    held_ugc_like_ids,
    unverified_video_receipts,
)
from music_brain.sync.ytm_video_swap import (
    blocked_ytm_swap_catalogs,
)

type CatalogKey = tuple[str, str]
_SPARSE_MATCH_LIMIT = 64


def _membership_projection(track) -> bool:
    """A swapped handle kept on its previous video. Not a read of that recording."""
    raw = getattr(track, "raw_metadata", None)
    return isinstance(raw, dict) and bool(raw.get("ytm_swap_projected"))


def _catalog_evidence(track):
    """Stored metadata stands when the only fresh row is a membership projection."""
    if track is None or _membership_projection(track):
        return None
    return track


def _unavailable_like_ids(fresh) -> dict[str, set[str]]:
    """Keep negative playback facts from Likes rows excluded from matching."""
    unavailable = defaultdict(set)
    for provider, id_field in (("spotify", "id"), ("ytm", "videoId")):
        rows = fresh.get(provider, {}).get("likes")
        disputed = getattr(rows, "ytm_rating_targets", ())
        for track in rows or ():
            if (
                not isinstance(track, RemoteTrack) or track.provider != provider
                or track.raw_metadata.get("is_playable") is not False
                or track.raw_metadata.get(id_field, track.catalog_id) != track.catalog_id
                or not _trusted_id(provider, track.catalog_id)
                or playback_fields(track.raw_metadata).get("is_playable") is not False
            ):
                continue
            # A rating button may refer to a different video. Only the
            # displayed copy has a playback observation.
            if (provider == "ytm" and track.catalog_id in disputed) or opaque_saved_track(track):
                unavailable[provider].add(track.catalog_id)
    return unavailable


def _saved_blank_spotify_owners(conn, candidates: dict[str, str]) -> set[str]:
    """Isolated primaries with the same dated save in both complete snapshots."""
    from music_brain.routine.adoption import blank_spotify_membership

    blank = blank_spotify_membership(conn)
    eligible = {
        catalog: cid for catalog, cid in candidates.items()
        if blank.get(catalog) == cid and not conn.execute(
            """SELECT 1 FROM track_provider_aliases WHERE canonical_id=:cid
               UNION ALL SELECT 1 FROM routine_observed_work WHERE canonical_id=:cid""",
            {"cid": cid},
        ).fetchone()
    }
    if not eligible:
        return set()
    saves = []
    for scope in ("likes", "live:likes"):
        rows = _like_payload(conn, "spotify", scope, require_complete=True)
        saves.append({
            (row["catalog_id"], stamp)
            for row in rows or ()
            if isinstance(row.get("catalog_id"), str) and row["catalog_id"] in eligible
            and (stamp := latest_spotify_save(row.get("added_at")))
        })
    return {eligible[catalog] for catalog, _ in saves[0] & saves[1]}


def _ensure_routine_change_log(conn) -> bool:
    """Only disposable routine clones carry publication provenance across reads."""
    if not conn.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE name='routine_manual_baseline' AND type='table'"
    ).fetchone():
        return False
    conn.execute("""
        CREATE TABLE IF NOT EXISTS main.routine_recording_changes (
            canonical_id TEXT PRIMARY KEY, id INTEGER, catalog_id TEXT, match_confidence REAL,
            prior_raw TEXT, prior_at TEXT, veto_at TEXT
        )
    """)
    return True


def _record_routine_changes(conn, ordinary, *, vetoes=(), veto_at=None) -> None:
    if not (ordinary or vetoes) or not _ensure_routine_change_log(conn):
        return
    # Ordinary recording or lookup work on either pass takes precedence.
    # A row without a veto_at reserves the owner for normal publication.
    if ordinary:
        conn.executemany(
            "INSERT OR REPLACE INTO routine_recording_changes(canonical_id) VALUES(?)",
            [(cid,) for cid in ordinary],
        )
    if vetoes:
        conn.execute(
            """INSERT OR IGNORE INTO routine_recording_changes
               SELECT canonical_id, id, catalog_id, match_confidence, raw_json, updated_at, ?
               FROM track_provider_map WHERE provider='spotify'
                 AND canonical_id IN (SELECT value FROM json_each(?))""",
            (veto_at, json.dumps(sorted(vetoes))),
        )


def _remember_unavailable_likes(
    conn, unavailable: dict[str, set[str]], *, added: set[str] | None = None,
    held_owners=frozenset(),
) -> None:
    """Veto a known public copy without changing labels, handles or membership."""
    if not unavailable and not added:
        return
    now = utcnow()
    changes = defaultdict(list)
    spotify = {}
    for provider, catalogs in unavailable.items():
        for binding, stored, cid, catalog, handle in conn.execute(
            """SELECT b.id,b.raw_json,b.canonical_id,b.catalog_id,b.library_item_id
               FROM track_provider_bindings b
               JOIN tracks t USING(canonical_id)
               WHERE b.provider=? AND b.catalog_id IN (SELECT value FROM json_each(?))
               AND b.status='active' AND coalesce(t.source_type,'catalog')='catalog'
               AND t.local_file_path IS NULL""",
            (provider, json.dumps(sorted(catalogs))),
        ):
            raw = _document(stored) if stored is not None else {}
            if not isinstance(raw, dict) or _private_source(raw) or raw.get("is_playable") is False:
                continue
            table = "track_provider_aliases" if binding < 0 else "track_provider_map"
            changes[table].append((now, abs(binding)))
            if (
                added is not None and provider == "spotify" and binding > 0 and handle is None
                and cid not in held_owners
                and _ordinary_like_copy(raw, provider, cid, catalog, None)
                and _ordinary_like_copy(raw.get("raw_metadata", {}), provider, cid, catalog, None)
            ):
                spotify[catalog] = cid
    vetoes = _saved_blank_spotify_owners(conn, spotify) if spotify else set()
    if added is not None:
        _record_routine_changes(conn, added, vetoes=vetoes, veto_at=now)
        added.update(vetoes)
    for table, updates in changes.items():
        conn.executemany(
            f"""UPDATE {table} SET updated_at=?,
                raw_json=json_set(coalesce(raw_json,'{{}}'),'$.is_playable',json('false'))
                WHERE id=?""",
            updates,
        )


def held_apple_upload_scopes(conn, apple, *, conflicts: set[str] | None = None) -> set[str]:
    """Accumulate vetoes across raw reads before filtering loses the library handle."""
    if conflicts is None:
        conflicts = set()
    conflicts.update(apple_upload_conflicts(
        conn, (t for rows in apple.values() for t in rows or ()),
        identities=(
            pair for rows in apple.values() for pair in getattr(rows, "library_identities", ())
        ),
    ))
    if not conflicts:
        return set()
    # Dropping only a single row could authorize an unlike or playlist removal.
    return {
        name for name, rows in apple.items()
        if any(isinstance(t, RemoteTrack) and t.catalog_id in conflicts for t in rows or ())
    }


def apple_conflict_owners(conn, conflicts) -> set[str]:
    """A disputed primary or alias also vetoes use as a recording fallback."""
    if not conflicts:
        return set()
    return {cid for cid, in conn.execute(
        """SELECT canonical_id FROM track_provider_bindings
           WHERE provider='apple' AND status='active'
             AND catalog_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(conflicts)),),
    )}


def index_fresh_tracks(
    conn,
    fresh,
    *,
    added: set[str] | None = None,
    routine: bool = False,
    unavailable_likes: dict[str, set[str]] | None = None,
    held_apple_scopes: set[str] | None = None,
    held_apple_owners=frozenset(),
    held_video_likes: frozenset[str] | None = None,
    preserved_video_likes: dict[str, str] | None = None,
):
    """Match new IDs, reporting new mappings and changed recording evidence in added.

    Membership projections are dropped here, before keys, lookup, or recording
    changes. A real read of the same id wins in either scope order. Known ids
    still resolve from storage when a projection is the only row.
    """
    if held_apple_scopes is None:
        conflicts = set()
        held_apple_scopes = held_apple_upload_scopes(
            conn, fresh.get("apple", {}), conflicts=conflicts,
        )
        held_apple_owners = apple_conflict_owners(conn, conflicts)
    held_owners = frozenset(held_apple_owners)
    tracks = {}
    copies = CopyObservations()
    apple_membership = {}
    saw_projection = False
    lm = fresh.get("ytm", {}).get("likes")
    if held_video_likes is None:
        held_video_likes = held_ugc_like_ids(conn, lm)
    if preserved_video_likes is None:
        preserved_video_likes = unverified_video_receipts(conn, lm)
    disputed_videos = disputed_private_videos(conn) if "ytm" in fresh else set()
    if unavailable_likes is None:
        unavailable_likes = _unavailable_like_ids(fresh)

    def remember_unavailable():
        _remember_unavailable_likes(
            conn, unavailable_likes, added=added if routine else None,
            held_owners=held_owners,
        )

    for provider, scopes in fresh.items():
        for name, rows in scopes.items():
            if provider == "apple" and name in held_apple_scopes:
                continue
            # A complete playlist cannot reintroduce an ID withheld by this LM read.
            evidence = lm if routine and provider == "ytm" else rows
            disputed = getattr(evidence, "ytm_rating_targets", ())
            for track in rows or ():
                if (provider, name) == ("ytm", "likes") and track.catalog_id in held_video_likes:
                    continue
                if (
                    track.catalog_id in disputed or _membership_projection(track)
                    or ((provider, name) == ("ytm", "likes")
                        and track.catalog_id in preserved_video_likes)
                    or (provider == "ytm" and track.catalog_id in disputed_videos)
                    or (provider == "spotify" and opaque_saved_track(track))
                ):
                    # A disputed rating, blank save or projected replacement
                    # cannot supply recording evidence, including for aliases.
                    saw_projection = True
                    continue
                if not track.catalog_id.strip() or track.raw_metadata.get("source_type") == "local":
                    continue
                if (
                    routine and provider == "apple" and name in ("likes", "apple_library")
                    and track.library_item_id and not track.raw_metadata.get("retained_coverage")
                ):
                    apple_membership[track.catalog_id, track.library_item_id] = track
                key = provider, track.catalog_id
                previous = tracks.get(key)
                if previous and track.raw_metadata.get("retained_coverage"):
                    # A saved playlist fallback cannot replace a genuine read
                    # of the same Apple song, including its current library ID.
                    continue
                if previous and previous.raw_metadata.get("retained_coverage"):
                    previous = None
                if previous:
                    # A playlist response can omit evidence already seen in Likes.
                    missing = {
                        name: getattr(previous, name)
                        for name in ("explicit", "content_rating", "isrc")
                        if getattr(track, name) is None and getattr(previous, name) is not None
                    }
                    if not track.audio_traits and previous.audio_traits:
                        missing["audio_traits"] = previous.audio_traits
                    facts = copies.merge(previous, previous.raw_metadata, track)
                    if _is_upload_track(previous) and not _is_upload_track(track):
                        facts["source_type"] = "upload"
                    if facts:
                        missing["raw_metadata"] = {**track.raw_metadata, **facts}
                    if missing:
                        track = track.model_copy(update=missing)
                tracks[key] = track
    if not tracks:
        remember_unavailable()
        if not saw_projection:
            return {}
    # Reservations still own their IDs, including pending review candidates.
    # A known-only refresh does not need a matching index.
    owners = {}
    check_release = defaultdict(list)
    alias_slots = set()
    for provider, catalog_id, cid, alias in conn.execute("""
        SELECT provider, catalog_id, canonical_id, id < 0 FROM track_provider_bindings
        WHERE catalog_id IS NOT NULL AND trim(catalog_id) != ''
    """):
        key = provider, catalog_id
        if key in owners:
            raise RecoveryRequired(
                "Catalog IDs have conflicting owners. Review the audit before sync."
            )
        owners[key] = cid
        if alias:
            alias_slots.add((provider, cid))
        if key in tracks:
            track = tracks[key]
            if alias:
                tracks[key] = copies.binding_evidence(track)
            elif (
                not opaque_saved_track(track)
                and copies.can_check_release(provider, catalog_id, track.raw_metadata)
            ):
                check_release[provider].append(catalog_id)
    # Ownership includes every reservation. Read release documents only for
    # physical catalog observations, in one indexed batch per service.
    release_updates = {}
    for provider, catalogs in check_release.items():
        for catalog_id, raw, artist, title, album, clock, code in conn.execute(
            """SELECT m.catalog_id, m.raw_json, t.display_artist, t.display_title,
                      t.display_album, t.duration_ms, t.isrc FROM json_each(?) observed
               CROSS JOIN track_provider_map m ON m.provider=? AND m.catalog_id=observed.value
               CROSS JOIN tracks t ON t.canonical_id=m.canonical_id
               WHERE m.status='active'""",
            (json.dumps(catalogs), provider),
        ):
            key = provider, catalog_id
            tracks[key], details = copies.check_primary(
                tracks[key], load_json(raw) if raw is not None else {},
                anchor=dict(artist=artist, title=title, album=album, duration_ms=clock, isrc=code),
                compare_copies=(provider, owners[key]) in alias_slots,
            )
            if details:
                release_updates[key] = details
    if not tracks:
        # Projected-only: stored owners stay available. An id with no row is
        # not a new recording, and the missing row is not a deletion.
        return owners
    unknown = tracks.keys() - owners.keys()
    # A setVideoId that changed video must not bind that video to another copy.
    # Drop it before catalog indexing so a later owner lookup cannot
    # touch a key this pass deliberately left unowned.
    blocked_videos = blocked_ytm_swap_catalogs(conn, fresh)
    unknown -= {("ytm", catalog) for catalog in blocked_videos}
    catalog_unknown = {key for key in unknown if not _is_upload_track(tracks[key])}
    upload_unknown = unknown - catalog_unknown
    owners.update(_index_catalog_tracks(
        conn, tracks, owners, catalog_unknown, added=added, release_updates=release_updates,
        held_owners=held_owners,
        guarded_likes=(
            frozenset(t.catalog_id for t in lm) - held_video_likes
            if routine and has_ytm_likes_read(lm)
            else frozenset()
        ),
    ))
    if upload_unknown:
        owners.update(_persist_fresh_uploads(conn, tracks, upload_unknown))
    if added is not None:
        added.update(owners[key] for key in unknown if owners[key] not in held_owners)
    # Apply this last so a positive read in another scope cannot erase a
    # simultaneous veto. It also protects later plans that use cached reads.
    remember_unavailable()
    remember_private_videos(conn, {
        catalog for (p, catalog), t in tracks.items() if p == "ytm" and _is_upload_track(t)
    })
    if held_apple_owners:
        # An existing public peer can still sync independently. A projection
        # onto a disputed owner is neither a binding nor a membership receipt.
        for key in catalog_unknown:
            if owners[key] in held_apple_owners:
                del owners[key]
    ambiguous = ambiguous_library_catalogs(
        {"catalog_id": t.catalog_id, "library_item_id": t.library_item_id}
        for t in fresh.get("apple", {}).get("apple_library") or ()
    )
    # An excluded playlist can disappear from the final read. Only a
    # genuine Favorite or Library observation can refresh an existing
    # binding for the routine, regardless of which playlist was read last.
    if routine:
        ambiguous.update(ambiguous_library_catalogs(
            {"catalog_id": catalog, "library_item_id": handle}
            for catalog, handle in apple_membership
        ))
    apple_handles = [
        (t.library_item_id, t.catalog_id, t.library_item_id)
        for t in (apple_membership if routine else tracks).values()
        if t.provider == "apple" and t.library_item_id and t.catalog_id not in ambiguous
        and not t.raw_metadata.get("retained_coverage")
    ]
    if apple_handles:
        conn.executemany(
            "UPDATE track_provider_map AS t SET library_item_id=? WHERE provider='apple' "
            "AND status='active' AND catalog_id=? AND library_item_id IS NOT ? "
            f"AND NOT {APPLE_CLOUD_UPLOAD_OWNER}",
            apple_handles,
        )
    return owners


def _is_upload_track(track: RemoteTrack) -> bool:
    return track.raw_metadata.get("source_type") == "upload"


def _updated_rating(track: RemoteTrack, stored: str | None) -> str | None:
    """Return changed public evidence, leaving an unchanged payload byte-for-byte intact."""
    payload = load_json(stored)
    raw = payload if isinstance(payload, dict) else {}
    merged = _merge_rating(raw, track)
    if raw == merged and raw.get("explicit") is merged.get("explicit"):
        return None
    # Keep origin, audio traits and other public metadata. Never copy the
    # provider response or its raw_metadata into the map.
    if "artwork_url" in merged:
        merged["artwork_url"] = sanitize_artwork_url(merged["artwork_url"])
    return json.dumps(scrub(merged, []), sort_keys=True)


def _recording_changes(
    conn: sqlite3.Connection, tracks: dict[CatalogKey, RemoteTrack], release_updates: dict
):
    """Only materialize payloads for new evidence. A refresh can contain thousands of IDs."""

    def candidates():
        for key, candidate in tracks.items():
            track = _catalog_evidence(candidate)
            if track is None or opaque_saved_track(track):
                continue
            if track.raw_metadata.get("source_type") in {"local", "upload"}:
                continue
            if track.raw_metadata.get("retained_coverage"):
                continue
            facts = playback_fields(track.raw_metadata)
            if (
                track.explicit is None and not track.content_rating and not track.isrc
                and not facts and key not in release_updates
            ):
                continue
            traits = None
            if track.provider == "apple" and facts and track.audio_traits:
                traits = json.dumps(track.audio_traits, separators=(",", ":"))
            markets = None
            if track.provider == "spotify" and "available_markets" in facts:
                markets = json.dumps(facts["available_markets"], separators=(",", ":"))
            yield (
                *key, track.explicit, track.content_rating, track.isrc,
                facts.get("media"), facts.get("is_playable"), traits,
                bool(facts.get("copy_conflict")) or key in release_updates, markets,
            )

    # Stay under the 999-variable limit on older SQLite builds.
    for batch in batched(candidates(), 99):
        marks = ",".join(["(?,?,?,?,?,?,?,?,?,?)"] * len(batch))
        yield from conn.execute(
            f"""
            WITH fresh(provider,catalog_id,explicit,rating,isrc,media,playable,
                       traits,refresh_copy,markets)
              AS (VALUES {marks})
            SELECT m.id, m.provider, m.catalog_id, m.canonical_id, m.raw_json, t.isrc
            FROM fresh f CROSS JOIN track_provider_map m USING (provider, catalog_id)
            CROSS JOIN tracks t ON t.canonical_id=m.canonical_id
            WHERE m.status='active' AND COALESCE(t.source_type,'catalog')='catalog'
              AND ((f.isrc IS NOT NULL AND COALESCE(t.isrc,'')='')
                OR CASE WHEN json_valid(m.raw_json) THEN
                    (f.explicit IS NOT NULL AND json_type(m.raw_json,'$.explicit')
                        IS NOT CASE f.explicit WHEN 1 THEN 'true' ELSE 'false' END)
                    OR (f.rating IS NOT NULL
                        AND json_extract(m.raw_json,'$.content_rating') IS NOT f.rating)
                    OR (f.markets IS NOT NULL
                        AND json_extract(m.raw_json,'$.available_markets') IS NOT f.markets)
                    OR f.refresh_copy=1 OR json_extract(m.raw_json,'$.copy_conflict')=1
                    -- Avoid rewriting every legacy singleton merely to confirm
                    -- it is audio. Always consider a veto, changed fact or choice.
                    OR (((f.media IS NOT NULL AND json_extract(m.raw_json,'$.media') IS NOT f.media)
                      OR (f.traits IS NOT NULL
                          AND json_extract(m.raw_json,'$.audio_traits') IS NOT f.traits)
                      OR (f.playable IS NOT NULL AND json_type(m.raw_json,'$.is_playable')
                          IS NOT CASE f.playable WHEN 1 THEN 'true' ELSE 'false' END))
                        AND (f.media IN ('video','unknown') OR f.playable=0
                          OR json_type(m.raw_json,'$.media') IS NOT NULL
                          OR json_type(m.raw_json,'$.is_playable') IS NOT NULL
                          OR EXISTS (SELECT 1 FROM track_provider_aliases a
                                     WHERE a.canonical_id=m.canonical_id
                                       AND a.provider=m.provider)))
                ELSE 1 END)
              AND NOT {APPLE_CLOUD_UPLOAD_OWNER}
            """,
            [value for item in batch for value in item],
        )


def _refresh_recordings(
    conn: sqlite3.Connection, tracks: dict[CatalogKey, RemoteTrack], added: set[str] | None,
    guarded_likes: frozenset[str] = frozenset(),
    release_updates: dict[CatalogKey, dict] | None = None,
) -> None:
    """Merge evidence only for the active catalog IDs actually read this cycle."""
    codes: dict[str, set[str]] = defaultdict(set)
    changes = []
    now = utcnow()
    release_updates = release_updates or {}
    for row in _recording_changes(conn, tracks, release_updates):
        track = tracks[row["provider"], row["catalog_id"]]
        details = release_updates.get((row["provider"], row["catalog_id"]))
        cid = row["canonical_id"]
        if (
            track.provider == "ytm" and track.catalog_id in guarded_likes
            and row["raw_json"] is not None
        ):
            # Discovery precedes the removal proof. It can fill a missing
            # label, but cannot erase conflicting or malformed saved evidence.
            saved = load_json(row["raw_json"])
            if not isinstance(saved, dict):
                continue
            proposed = _merge_rating(saved, track)
            if any(
                saved.get(k) is not None and (
                    type(saved[k]) is not type(proposed.get(k)) or saved[k] != proposed[k]
                )
                for k in ("explicit", "content_rating", "contentRating")
            ):
                # A disputed label cannot heal or enrich the saved recording.
                # Still withhold an unavailable or non-audio ID on other scopes.
                veto = {}
                if proposed.get("media") in ("video", "unknown"):
                    veto["media"] = proposed["media"]
                if proposed.get("is_playable") is False:
                    veto["is_playable"] = False
                if proposed.get("copy_conflict") is True:
                    veto["copy_conflict"] = True
                if not veto:
                    continue
                details = None
                track = track.model_copy(update={
                    "explicit": None, "content_rating": None, "isrc": None, "raw_metadata": veto,
                })
        if not row["isrc"] and (code := normalize_isrc(track.isrc)):
            codes[cid].add(code)
        merged = _updated_rating(track, row["raw_json"])
        if details:
            document = load_json(merged or row["raw_json"]) or {}
            merged = json.dumps(scrub({**document, **details}, []), sort_keys=True)
        if merged:
            changes.append((merged, now, row["id"]))
            if added is not None:
                added.add(cid)
    if changes:
        conn.executemany(
            "UPDATE track_provider_map SET raw_json=?, updated_at=? WHERE id=? AND status='active'",
            changes,
        )
    if not codes:
        return
    # Two fresh providers or a previously stored recording may disagree.
    # Never choose the first one encountered, or borrow a provisional ISRC.
    for cid, raw in conn.execute(
        """
        SELECT m.canonical_id, m.raw_json FROM json_each(:ids) ids
        CROSS JOIN track_provider_map m ON m.canonical_id=ids.value
        WHERE m.status='active' AND m.catalog_id IS NOT NULL
        UNION ALL
        SELECT a.canonical_id, a.raw_json FROM json_each(:ids) ids
        CROSS JOIN track_provider_aliases a ON a.canonical_id=ids.value
        """,
        {"ids": json.dumps(list(codes))},
    ):
        payload = load_json(raw)
        if isinstance(payload, dict) and (code := normalize_isrc(payload.get("isrc"))):
            codes[cid].add(code)
    for cid, known in codes.items():
        if len(known) == 1:
            conn.execute(
                "UPDATE tracks SET isrc=?, updated_at=? "
                "WHERE canonical_id=? AND COALESCE(isrc,'')=''",
                (next(iter(known)), now, cid),
            )
            if added is not None:
                added.add(cid)


def _key_rows(conn: sqlite3.Connection, tracks: dict[CatalogKey, RemoteTrack]):
    """Only project the matching keys. Fetch complete metadata for hits later."""
    for row in conn.execute(f"""
        SELECT m.canonical_id, m.provider, m.catalog_id, t.isrc,
               t.display_artist, t.display_title, t.display_album,
               CASE WHEN json_valid(m.raw_json) THEN json_extract(
                   m.raw_json, '$.artist', '$.title', '$.album', '$.isrc'
               ) END AS metadata
        FROM track_provider_map m JOIN tracks t USING (canonical_id)
        WHERE m.status='active' AND m.catalog_id IS NOT NULL AND trim(m.catalog_id)!=''
          AND COALESCE(t.source_type, 'catalog')='catalog'
          AND NOT {APPLE_CLOUD_UPLOAD_OWNER}
        ORDER BY m.id
    """):
        cid, provider, catalog, isrc, artist, title, album, raw = row
        track = _catalog_evidence(tracks.get((provider, catalog)))
        # A blank unplayable save has no title or ISRC of its own. Matching
        # still has to see the stored recording. A row that is blank on both
        # sides contributes no new text.
        if track is not None and not _is_upload_track(track) and not opaque_saved_track(track):
            yield cid, track.artist, track.title, track.album, track.isrc, None
        else:
            yield cid, artist, title, album, isrc, raw


@dataclass(frozen=True, slots=True)
class _KeyIndex:
    by_key: dict[str, list[str]]
    by_group: dict[str, list[str]]
    session_artists: frozenset[str]


def _text_value(value, fallback):
    return value if isinstance(value, str) and value else fallback


def _recording_text(artist, title, album, fallback):
    # An empty credit on a numbered Apple library title is meaningful. Using
    # the Spotify representative's album here would hide the filename link.
    if (
        isinstance(title, str)
        and isinstance(artist, str)
        and album == ""
        and library_title_key(artist, title, album)
    ):
        return artist, title, album
    return (
        _text_value(artist, fallback[0]),
        _text_value(title, fallback[1]),
        _text_value(album, fallback[2]),
    )


@lru_cache(maxsize=128)
def _index_keys(rows: tuple[tuple, ...]) -> _KeyIndex:
    """Use the actual key values to invalidate a block, even for edits within a transaction."""
    by_key: dict[str, list[str]] = defaultdict(list)
    by_group: dict[str, list[str]] = defaultdict(list)
    session_artists: set[str] = set()
    for cid, artist, title, album, isrc, metadata in rows:
        if metadata:
            raw = load_json(metadata)
            artist, title, album = _recording_text(raw[0], raw[1], raw[2], (artist, title, album))
            isrc = _text_value(raw[3], isrc)
        features = title_features(artist, title, album)
        if features.standard_repertoire and features.credits.listed:
            session_artists.update(features.credits.listed[0])
        keys = features.lookup_keys
        if name := library_title_key(artist, title, album):
            keys = keys | {name}
        if code := normalize_isrc(isrc):
            keys = keys | {"isrc:" + code}
        by_group[cid].extend(keys)
        for key in keys:
            by_key[key].append(cid)
    return _KeyIndex(dict(by_key), dict(by_group), frozenset(session_artists))


def _candidate_groups(
    conn: sqlite3.Connection,
    tracks: dict[CatalogKey, RemoteTrack],
    incoming: list[Obs],
) -> tuple[set[str], frozenset[str]]:
    """Find the entire component reachable by any title key, ISRC or group member.

    Every uniqueness and hidden-sibling check uses these keys, except the
    cross-title session-artist guard collected separately. Re-read the key
    projection on every call so clones, edits and rollbacks cannot reuse stale
    evidence. Blocks let a small change reuse the other catalog indexes.
    """
    indexes = [_index_keys(rows) for rows in batched(_key_rows(conn, tracks), 256)]
    pending = {key for obs in incoming for key in obs.lookup_keys}
    pending.update(
        key for obs in incoming if (key := library_title_key(obs.artist, obs.title, obs.album))
    )
    pending.update("isrc:" + obs.isrc for obs in incoming if obs.isrc)
    visited: set[str] = set()
    selected: set[str] = set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        for index in indexes:
            for cid in index.by_key.get(key, ()):
                if cid not in selected:
                    selected.add(cid)
                    for block in indexes:
                        pending.update(block.by_group.get(cid, ()))
    return selected, frozenset().union(*(index.session_artists for index in indexes))


def _stored_observation(row: sqlite3.Row, fresh: RemoteTrack | None) -> Obs:
    payload = load_json(row["raw_json"])
    raw = payload if isinstance(payload, dict) else {}
    fresh = _catalog_evidence(fresh)
    if fresh is not None and not _is_upload_track(fresh) and not opaque_saved_track(fresh):
        obs = _observation(fresh)
    else:
        traits = raw.get("audio_traits")
        artist, title, album = _recording_text(
            raw.get("artist"),
            raw.get("title"),
            raw.get("album"),
            (row["display_artist"], row["display_title"], row["display_album"]),
        )
        obs = _observation(
            RemoteTrack(
                provider=row["provider"],
                catalog_id=row["catalog_id"],
                isrc=_text_value(raw.get("isrc"), row["isrc"]),
                artist=artist,
                title=title,
                album=album,
                duration_ms=raw.get("duration_ms") or row["duration_ms"],
                artwork_url=_text_value(raw.get("artwork_url"), None),
                audio_traits=(
                    [v for v in traits if isinstance(v, str)] if isinstance(traits, list) else []
                ),
            )
        )
        # Canonical evidence can still locate this group, but it cannot
        # reserve an ISRC on behalf of a provider that never supplied one.
        obs.inherited_isrc = bool(obs.isrc and not raw.get("isrc"))
        if fresh is not None and _is_upload_track(fresh):
            obs.raw = {**obs.raw, "source_type": "upload"}
    _retain_recording_evidence(obs, raw)
    return obs


def _index_catalog_tracks(
    conn: sqlite3.Connection,
    tracks: dict[CatalogKey, RemoteTrack],
    owners: dict[CatalogKey, str],
    unknown: set[CatalogKey],
    *,
    added: set[str] | None = None,
    held_owners: frozenset[str] = frozenset(),
    guarded_likes: frozenset[str] = frozenset(),
    release_updates: dict[CatalogKey, dict] | None = None,
) -> dict[CatalogKey, str]:
    """Resolve a catalog delta."""
    aliases = _alias_evidence(
        conn, tracks, added=added, matching=bool(unknown)
    )
    if not unknown:
        _refresh_recordings(conn, tracks, added, guarded_likes, release_updates)
        return {}
    slots = _stored_slots(conn)
    # Adoption supplies only active owners. Reject any stale projection that
    # would let a provisional ID seed a new canonical or corroborate a match.
    if any(
        (provider, catalog) in unknown
        for bindings in slots.values()
        for provider, catalog in bindings.items()
    ):
        raise RecoveryRequired("A reserved recording cannot be reassigned automatically.")
    incoming = [_observation(tracks[key]) for key in sorted(unknown)]
    for obs in incoming:
        if obs.raw.get("retained_coverage"):
            obs.library_item_id = None
    where, params = "", ()
    session_artists = frozenset()
    # A broad refresh is cheaper as one full pass. Both paths only trust active
    # catalog mappings and use the complete stored slot and exclusion tables.
    if len(unknown) <= _SPARSE_MATCH_LIMIT and len(unknown) < len(owners):
        selected, session_artists = _candidate_groups(conn, tracks, incoming)
        where = "AND m.canonical_id IN (SELECT value FROM json_each(?))"
        params = (json.dumps(sorted(selected)),)
    observations = []
    anchors = {}
    for row in conn.execute(
        f"""
        SELECT m.provider, m.catalog_id, m.canonical_id, m.raw_json,
               t.isrc, t.display_artist, t.display_title, t.display_album, t.duration_ms
        FROM track_provider_map m JOIN tracks t USING (canonical_id)
        WHERE m.status='active' AND m.catalog_id IS NOT NULL AND trim(m.catalog_id)!=''
          AND COALESCE(t.source_type, 'catalog')='catalog'
          AND NOT {APPLE_CLOUD_UPLOAD_OWNER} {where}
        ORDER BY m.id
        """,
        params,
    ):
        key = row["provider"], row["catalog_id"]
        anchors[key] = row["canonical_id"]
        observations.append(_stored_observation(row, tracks.get(key)))
    exclusions = load_exclusions(conn)
    groups, reviews = _match(
        observations + incoming,
        anchors,
        exclusions,
        slots,
        conn=conn,
        linked_keys=linked_identities(conn) if exclusions else None,
        session_artists=session_artists,
        alias_evidence=aliases,
    )
    assigned = {}
    for group in groups:
        for provider, obs in group.members.items():
            if obs.key not in unknown:
                continue
            assigned[obs.key] = group.canonical_id
            # Only project the disputed owner so the membership veto also
            # catches this peer. Never publish, refresh or enqueue a binding.
            if group.canonical_id not in held_owners:
                _insert_catalog_track(conn, group.canonical_id, obs, group.tiers[provider])
    _refresh_recordings(conn, tracks, added, guarded_likes, release_updates)
    for review in reviews:
        if review["canonical_id"] in held_owners:
            continue
        conn.execute(
            """
            INSERT INTO review_queue(review_id,source_provider,target_provider,canonical_id,
                source_track_json,candidates_json,reason) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(review_id) DO NOTHING
            """,
            (
                review["review_id"],
                review["source_provider"],
                review["target_provider"],
                review["canonical_id"],
                json.dumps(review["source_track"]),
                json.dumps(review["candidates"]),
                review["reason"],
            ),
        )
    return assigned


def _insert_catalog_track(conn: sqlite3.Connection, cid: str, obs: Obs, tier: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO tracks(canonical_id,isrc,norm_artist,norm_title,
            norm_album,display_artist,display_title,display_album,duration_ms,artwork_url)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        (
            cid,
            obs.isrc,
            obs.norm_artist,
            obs.norm_title,
            obs.norm_album,
            obs.artist,
            obs.title,
            obs.album,
            obs.duration_ms,
            obs.artwork_url,
        ),
    )
    inserted = conn.execute(
        """
        INSERT INTO track_provider_map(
            canonical_id, provider, catalog_id, library_item_id, match_tier,
            match_confidence, raw_json
        ) VALUES(?,?,?,?,?,?,?) ON CONFLICT(canonical_id,provider) DO UPDATE SET
            catalog_id=excluded.catalog_id,
            library_item_id=COALESCE(excluded.library_item_id,track_provider_map.library_item_id),
            match_tier=excluded.match_tier, match_confidence=excluded.match_confidence,
            status='active', raw_json=excluded.raw_json, updated_at=excluded.updated_at
        WHERE track_provider_map.status='unavailable' AND track_provider_map.catalog_id IS NULL
          AND track_provider_map.match_tier!='manual'
        """,
        (
            cid,
            obs.provider,
            obs.catalog_id,
            obs.library_item_id,
            tier,
            {"isrc": 1.0, "strict_meta": 0.9}.get(tier),
            json.dumps(_public_track(obs, cid), sort_keys=True),
        ),
    )
    if not inserted.rowcount:
        raise RecoveryRequired("A reserved recording cannot be reassigned automatically.")
    reconcile_provider_fallbacks(conn, cid, obs.provider, utcnow())


def _persist_fresh_uploads(conn, tracks, keys) -> dict[tuple[str, str], str]:
    """Store personal uploads locally. Pair Apple and YouTube only when the match is unique."""
    slots = _stored_slots(conn)
    selected = {key: tracks[key] for key in keys}
    apple = []
    ytm = []
    for key, track in selected.items():
        record = {
            "key": key,
            "existing_cid": None,
            "id": track.catalog_id,
            "artist": track.artist,
            "title": track.title,
            "album": track.album,
            "duration_ms": track.duration_ms,
        }
        if track.provider == "apple" and valid_library_song_id(track.catalog_id):
            apple.append(record)
        elif track.provider == "ytm":
            ytm.append(record)
    # Also include existing unpaired upload tracks so sequential discovery across
    # two reads pairs into the surviving upload track instead of creating duplicates.
    existing_rows = conn.execute(
        f"""
        SELECT t.canonical_id, m.provider, m.catalog_id,
               t.display_artist, t.display_title, t.display_album, t.duration_ms
        FROM tracks t
        JOIN track_provider_map m ON m.canonical_id = t.canonical_id
        WHERE t.source_type = 'upload'
          AND NOT {STANDALONE_YTM_INVENTORY}
          AND m.provider IN ('apple', 'ytm')
          AND m.status = 'active'
          AND m.catalog_id IS NOT NULL
          AND trim(m.catalog_id) != ''
        """
    ).fetchall()
    for row in existing_rows:
        cid = row["canonical_id"]
        provider = row["provider"]
        other_provider = "ytm" if provider == "apple" else "apple"
        if other_provider in slots[cid]:
            continue
        record = {
            "key": (provider, row["catalog_id"]),
            "existing_cid": cid,
            "id": row["catalog_id"],
            "artist": row["display_artist"] or "",
            "title": row["display_title"] or "",
            "album": row["display_album"] or "",
            "duration_ms": row["duration_ms"],
        }
        if provider == "apple" and valid_library_song_id(row["catalog_id"]):
            apple.append(record)
        elif provider == "ytm":
            ytm.append(record)
    partner = {}
    existing_target: dict[tuple[str, str], str] = {}
    exclusions = load_exclusions(conn)

    def _excluded_against_existing(existing_cid: str, new_key: tuple[str, str]) -> bool:
        group_ids = group_track_ids(conn, existing_cid)
        identities = {
            (prov, cat)
            for prov, cat in conn.execute(
                """
                SELECT provider, catalog_id FROM track_provider_bindings
                WHERE canonical_id IN (SELECT value FROM json_each(?))
                  AND status='active' AND catalog_id IS NOT NULL AND trim(catalog_id) != ''
                """,
                (json.dumps(sorted(group_ids)),),
            )
        }
        return any(pair_excluded(exclusions, *ident, *new_key) for ident in identities)

    for song, video in strict_upload_pairs(apple, ytm):
        if pair_excluded(exclusions, *song["key"], *video["key"]):
            continue
        if song["existing_cid"] and video["existing_cid"]:
            continue
        if song["existing_cid"] and video["key"] in selected:
            if _excluded_against_existing(song["existing_cid"], video["key"]):
                continue
            existing_target[video["key"]] = song["existing_cid"]
        elif video["existing_cid"] and song["key"] in selected:
            if _excluded_against_existing(video["existing_cid"], song["key"]):
                continue
            existing_target[song["key"]] = video["existing_cid"]
        elif song["key"] in selected and video["key"] in selected:
            partner[song["key"]] = video["key"]
            partner[video["key"]] = song["key"]
    owners: dict[tuple[str, str], str] = {}
    now = utcnow()
    for key in sorted(selected):
        if key in owners:
            continue
        track = selected[key]
        if key in existing_target:
            cid = existing_target[key]
            owners[key] = cid
            _insert_upload_track(conn, cid, track, "strict_meta")
            slots.setdefault(cid, {})[track.provider] = track.catalog_id
            reconcile_provider_fallbacks(conn, cid, track.provider, now)
            continue
        other_key = partner.get(key)
        other = selected.get(other_key) if other_key else None
        if other is not None and track.provider == "ytm" and other.provider == "apple":
            continue
        cid = _allocate_fresh_id(track, slots)
        tier = "strict_meta" if other is not None else "unmatched"
        owners[key] = cid
        _insert_upload_track(conn, cid, track, tier)
        slots.setdefault(cid, {})[track.provider] = track.catalog_id
        if other is not None and other_key not in owners:
            owners[other_key] = cid
            _insert_upload_track(conn, cid, other, "strict_meta")
            slots.setdefault(cid, {})[other.provider] = other.catalog_id
    return owners


def _allocate_fresh_id(track: RemoteTrack, slots) -> str:
    obs = _observation(track)
    salt = 0
    cid = _track_id(obs)
    while cid in slots:
        salt += 1
        cid = _track_id(obs, salt=salt)
    return cid


def _insert_upload_track(conn, canonical_id: str, track: RemoteTrack, tier: str) -> None:
    obs = _observation(track)
    conn.execute(
        """
        INSERT OR IGNORE INTO tracks(
            canonical_id, isrc, norm_artist, norm_title, norm_album,
            display_artist, display_title, display_album, duration_ms, artwork_url, source_type
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'upload')
        """,
        (
            canonical_id,
            obs.isrc,
            obs.norm_artist,
            obs.norm_title,
            obs.norm_album,
            obs.artist,
            obs.title,
            obs.album,
            obs.duration_ms,
            obs.artwork_url,
        ),
    )
    confidence = 0.9 if tier == "strict_meta" else None
    conn.execute(
        """
        INSERT INTO track_provider_map(
            canonical_id, provider, catalog_id, library_item_id, match_tier,
            match_confidence, status
        ) VALUES (?, ?, ?, ?, ?, ?, 'active')
        ON CONFLICT(canonical_id, provider) DO UPDATE SET
            catalog_id=excluded.catalog_id,
            library_item_id=COALESCE(excluded.library_item_id, track_provider_map.library_item_id),
            match_tier=excluded.match_tier,
            match_confidence=excluded.match_confidence,
            status='active'
        WHERE track_provider_map.status='unavailable' AND track_provider_map.catalog_id IS NULL
          AND track_provider_map.match_tier!='manual'
        """,
        (
            canonical_id,
            track.provider,
            track.catalog_id,
            track.library_item_id,
            tier,
            confidence,
        ),
    )


class RecoveryRequired(Exception):
    """A previous request may have succeeded without a local receipt."""


def has_ytm_likes_read(tracks):
    """A physical LM response still needs its proof if the read was masked later."""
    return (
        getattr(tracks, "ytm_read", None) is not None or hasattr(tracks, "ytm_rating_targets")
        or any(
            "ytm_like_verified" in t.raw_metadata or "ytm_like_disputed" in t.raw_metadata
            or "ytm_like_occurrence" in t.raw_metadata
            or {"videoId", "setVideoId", "videoType"} <= t.raw_metadata.keys()
            for t in tracks or () if isinstance(t, RemoteTrack)
        )
    )
