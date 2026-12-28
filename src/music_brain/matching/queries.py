"""Read-only audit queries for the dashboard."""

import json
import sqlite3
from collections import Counter, defaultdict
from typing import Any

from music_brain.constants import PROVIDERS
from music_brain.db import Database
from music_brain.ingest.artwork import provider_url, sanitize_artwork_url
from music_brain.ingest.models import valid_library_song_id
from music_brain.matching.apple_cloud_labels import load_labels, primary_labels
from music_brain.matching.normalize import (
    distinct_albums,
    normalize_album,
    normalize_isrc,
    normalize_text,
)
from music_brain.matching.recording_groups import (
    YTM_UPLOAD_BINDING,
    active_fallback_canonical_ids,
    hydrate_recording_groups,
)
from music_brain.matching.release_history import merged_sources, surviving_merges
from music_brain.matching.uploads import APPLE_UPLOAD_STATUSES
from music_brain.matching.ytm_upload_inventory import _load as _load_unique_json
from music_brain.models import ReviewConfidence, ReviewDecision, ReviewScope, ReviewSort
from music_brain.playlist_ownership import established_owner, ytm_mirror_sql

_OVERLAP_FILTERS = {"all", "all_three", "two_services", "single_service"}
_MAX_LIMIT = 200
_MISSING_CAP = 100


def search_tracks(
    db: Database,
    *,
    q: str = "",
    provider: str | None = None,
    overlap: str = "all",
    release_state: str = "all",
    liked_only: bool = False,
    ytm_uploads_only: bool = False,
    songs: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """One page of releases, or of songs. A song has its linked releases with it."""
    if provider is not None and provider not in PROVIDERS:
        raise ValueError("Unknown provider.")
    if overlap not in _OVERLAP_FILTERS:
        raise ValueError("Unknown overlap filter.")
    if release_state not in {"all", "linked", "fallbacks", "split_candidates"}:
        raise ValueError("Unknown release filter.")
    safe_limit = min(max(int(limit), 1), _MAX_LIMIT)
    safe_offset = max(int(offset), 0)
    with db.connect() as conn:
        conn.execute("BEGIN")
        where, params = _track_filters(
            conn,
            q=q.strip(),
            provider=provider,
            overlap=overlap,
            release_state=release_state,
            liked_only=liked_only,
            ytm_uploads_only=ytm_uploads_only,
            songs=songs,
        )
        total = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT {_SONG if songs else 't.canonical_id'}) "
                f"FROM {_RELEASES} {where}",
                params,
            ).fetchone()[0]
        )
        page: list[list[str]] = []
        window = (safe_limit, safe_offset)
        if songs:
            page = _song_page(conn, where, params, *window)
            ids = [cid for releases in page for cid in releases]
            where, params = "WHERE t.canonical_id IN (SELECT value FROM json_each(?))", [
                json.dumps(ids)
            ]
            window = (len(ids), 0)
        rows = conn.execute(
            f"""
            SELECT t.canonical_id, t.display_artist AS artist, t.display_title AS title,
                   t.display_album AS album, t.isrc, t.duration_ms, t.artwork_url,
                   COALESCE(t.source_type,'catalog') AS source_type,
                   EXISTS (
                       SELECT 1 FROM likes l
                       WHERE l.canonical_id = t.canonical_id AND l.is_liked = 1
                           AND l.deleted_at IS NULL
                   ) AS liked
            FROM tracks AS t {where}
            ORDER BY t.display_artist, t.display_title, t.canonical_id
            LIMIT ? OFFSET ?
            """,
            (*params, *window),
        ).fetchall()
        storefront = _apple_storefront(conn)
        labels = load_labels(db.db_path) if rows else {}
        providers, upload_owners = _page_providers(conn, rows, storefront, labels)
        tracks = [_track_row(row, providers[row["canonical_id"]]) for row in rows]
        groups = hydrate_recording_groups(conn, [t["canonical_id"] for t in tracks])
        _mark_split_eligibility(conn, tracks)
        if release_state == "split_candidates":
            _attach_listening_comparisons(conn, tracks, storefront)
        for track in tracks:
            group = groups.get(track["canonical_id"])
            track.update(
                has_ytm_upload=track["canonical_id"] in upload_owners,
                recording_group=group, provider_fallbacks=group["fallbacks"] if group else {}
            )
        if songs:
            found = {track["canonical_id"]: track for track in tracks}
            tracks = [
                {**found[shown], "releases": [found[cid] for cid in others]}
                for shown, *others in page
            ]
    return {"total": total, "limit": safe_limit, "offset": safe_offset, "tracks": tracks}


_RELEASES = "tracks AS t LEFT JOIN recording_group_members AS g USING (canonical_id)"
_SONG = "COALESCE(g.group_id, t.canonical_id)"
# The owner knows a song by the labels of their own file, unless those are incomplete.
_BEST_RELEASE = """
    t.display_artist = '' OR t.display_album = '',
    IFNULL(t.source_type, 'catalog') = 'catalog',
    (SELECT -COUNT(*) FROM track_provider_map AS held
     WHERE held.canonical_id = t.canonical_id AND held.status = 'active'),
    g.fallback_rank, t.canonical_id
"""


def _song_page(
    conn: sqlite3.Connection, where: str, params: list[Any], limit: int, offset: int
) -> list[list[str]]:
    """The songs of one page. Each is the release to show, then the ones linked to it.

    A search or filter shows the release that it found.
    """
    shown = [
        tuple(row) for row in conn.execute(
            f"""
            SELECT canonical_id, song FROM (
                SELECT t.canonical_id, {_SONG} AS song, t.display_artist, t.display_title,
                       ROW_NUMBER() OVER (PARTITION BY {_SONG} ORDER BY {_BEST_RELEASE}) AS place
                FROM {_RELEASES} {where}
            ) WHERE place = 1
            ORDER BY display_artist, display_title, canonical_id LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        )
    ]
    linked = defaultdict(list)
    for song, cid in conn.execute(
        f"""
        SELECT g.group_id, t.canonical_id FROM {_RELEASES}
        WHERE g.group_id IN (SELECT value FROM json_each(?)) ORDER BY {_BEST_RELEASE}
        """,
        (json.dumps([song for _, song in shown]),),
    ):
        linked[song].append(cid)
    return [[cid, *(other for other in linked[song] if other != cid)] for cid, song in shown]


def _attach_listening_comparisons(conn, tracks, storefront):
    """Expose both sides of a pending review even if only one is on the split page."""
    from music_brain.matching.reviews import _candidates, _identity, _public_track
    from music_brain.matching.tracklist_similarity import private

    page = {t["canonical_id"]: t for t in tracks}
    if not page:
        return
    pairs = []
    keys = set()
    for row in conn.execute("""
        SELECT * FROM review_queue WHERE status='pending' AND reason!='binding_conflict'
        ORDER BY review_id
    """):
        source = _object(row["source_track_json"])
        if not isinstance(source, dict) or not (left := _identity(source, row["source_provider"])):
            continue
        research = _object(row["research_json"])
        info = research if isinstance(research, dict) else {}
        note = info.get("note")
        choices = _candidates(row["candidates_json"])
        if isinstance(info.get("candidate"), dict):
            choices.append(info["candidate"])
        for choice in choices:
            right = _identity(choice, row["target_provider"])
            if right and right != left:
                pairs.append((row["review_id"], row["canonical_id"], left, right,
                              note if isinstance(note, str) else ""))
                keys.update((left, right))
    if not pairs:
        return

    # Resolve physical IDs in one batch. Saved candidate ownership can go stale.
    owners = {}
    for p, key, cid, status in conn.execute("""
        WITH wanted(p,k) AS (SELECT value->>0, value->>1 FROM json_each(?))
        SELECT provider, catalog_id, canonical_id, status FROM track_provider_bindings
        JOIN wanted ON provider=p AND catalog_id=k
    """, (json.dumps(sorted(keys)),)):
        owners[p, key] = cid if status == "active" and (p, key) not in owners else None
    related = {}
    for rid, source, left, right, note in pairs:
        target = owners.get(right)
        if not source or owners.get(left) != source or not target or source == target:
            continue
        if source in page or target in page:
            related[rid, source, target] = note, left, right
    if not related:
        return

    ids = {cid for _, left, right in related for cid in (left, right)}
    public = defaultdict(list)
    for cid, provider, key, raw in conn.execute("""
        SELECT b.canonical_id, provider, catalog_id, raw_json FROM track_provider_bindings b
        JOIN tracks t USING (canonical_id)
        WHERE b.status='active' AND COALESCE(t.source_type,'catalog')='catalog'
          AND b.canonical_id IN (SELECT value FROM json_each(?))
        ORDER BY b.canonical_id, b.id < 0, b.provider, b.catalog_id
    """, (json.dumps(sorted(ids)),)):
        data = _object(raw)
        if not isinstance(data, dict) or private(data):
            continue
        item = _public_track(dict(data, provider=provider, catalog_id=key), provider, storefront)
        if item["provider_url"]:
            public[cid].append({k: item[k] for k in (
                "provider", "catalog_id", "album", "title", "duration_ms", "provider_url"
            )})
    for (rid, source, target), (note, left, right) in related.items():
        a, b = public[source], public[target]
        if not all(
            any((x["provider"], x["catalog_id"]) == key for x in side)
            for key, side in ((left, a), (right, b))
        ):
            continue
        common = {x["provider"] for x in a} & {x["provider"] for x in b}
        if not common:
            continue
        recordings = [x for x in a + b if x["provider"] in common]
        for cid in (source, target):
            if cid in page:
                page[cid].setdefault("listening_comparisons", []).append(
                    dict(review_id=rid, note=note, recordings=recordings)
                )


def _apple_binding_ids(choice: dict[str, Any]) -> set[str]:
    return {
        value
        for value in (choice.get("catalog_id"), choice.get("library_item_id"))
        if isinstance(value, str) and value
    }


def _duplicate_catalog_keys(
    conn: sqlite3.Connection, keys: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    if not keys:
        return set()
    rows = conn.execute(
        """
        WITH wanted(provider, catalog_id) AS (
            SELECT value->>0, value->>1 FROM json_each(?)
        )
        SELECT b.provider, b.catalog_id
        FROM (
            SELECT m.provider, m.catalog_id FROM track_provider_map m
            JOIN wanted w ON w.provider = m.provider AND w.catalog_id = m.catalog_id
            JOIN tracks t USING (canonical_id)
            UNION ALL
            SELECT a.provider, a.catalog_id FROM track_provider_aliases a
            JOIN wanted w ON w.provider = a.provider AND w.catalog_id = a.catalog_id
            JOIN tracks t USING (canonical_id)
        ) b
        GROUP BY b.provider, b.catalog_id
        HAVING COUNT(*) > 1
        """,
        (json.dumps(sorted(keys)),),
    )
    return {(str(row[0]), str(row[1])) for row in rows}


def _valid_split_subset(
    choices: list[dict[str, Any]],
    moved_keys: set[tuple[str, str]],
    duplicate_keys: set[tuple[str, str]],
) -> bool:
    if not moved_keys or moved_keys & duplicate_keys:
        return False
    moved = [c for c in choices if (c["provider"], c["catalog_id"]) in moved_keys]
    if not 1 <= len(moved) <= 3 or len({c["provider"] for c in moved}) != len(moved):
        return False
    remaining = [c for c in choices if (c["provider"], c["catalog_id"]) not in moved_keys]
    if not remaining:
        return False
    moved_primary_providers = {c["provider"] for c in moved if not c["is_alias"]}
    if not any(
        (not c["is_alias"]) or c["provider"] in moved_primary_providers for c in remaining
    ):
        return False
    for item in moved:
        if item["provider"] != "apple":
            continue
        ids = _apple_binding_ids(item)
        if any(
            ids & _apple_binding_ids(other)
            for other in remaining
            if other["provider"] == "apple"
        ):
            return False
    return True


def _track_choices(track: dict[str, Any]) -> list[dict[str, Any]]:
    choices: list[dict[str, Any]] = []
    for p in track["providers"]:
        cid = p.get("catalog_id")
        if isinstance(cid, str) and cid.strip():
            choices.append(
                {
                    "provider": p["provider"],
                    "catalog_id": cid,
                    "library_item_id": p.get("library_item_id"),
                    "album": p.get("album") or "",
                    "is_alias": False,
                }
            )
        for alias in p.get("aliases") or ():
            acid = alias.get("catalog_id")
            if isinstance(acid, str) and acid.strip():
                choices.append(
                    {
                        "provider": p["provider"],
                        "catalog_id": acid,
                        "library_item_id": alias.get("library_item_id"),
                        "album": alias.get("album") or "",
                        "is_alias": True,
                    }
                )
    return choices


def _split_picks(
    track: dict[str, Any],
    choices: list[dict[str, Any]],
    duplicate_keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    if len(choices) < 2:
        return []
    primary = (track.get("album") or "").strip() or next(
        (c["album"].strip() for c in choices if not c["is_alias"] and c["album"].strip()),
        "",
    )
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for choice in choices:
        album = choice["album"].strip()
        norm = normalize_album(album)
        if not norm or (primary and not distinct_albums(primary, album)):
            continue
        groups[norm].append(choice)
    picks: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) >= len(choices) or len({m["provider"] for m in members}) != len(members):
            continue
        moved = {(m["provider"], m["catalog_id"]) for m in members}
        if not _valid_split_subset(choices, moved, duplicate_keys):
            continue
        picks.append(
            {
                "album": members[0]["album"].strip(),
                "bindings": [[m["provider"], m["catalog_id"]] for m in members],
            }
        )
    return picks


def _mark_split_eligibility(conn: sqlite3.Connection, tracks: list[dict[str, Any]]) -> None:
    choices_by_id = {track["canonical_id"]: _track_choices(track) for track in tracks}
    active_by_id = {
        cid: {(c["provider"], c["catalog_id"]) for c in choices}
        for cid, choices in choices_by_id.items()
    }
    all_keys = {key for active in active_by_id.values() for key in active}
    history = merged_sources(conn, catalog_ids={c for _, c in all_keys})
    duplicate_keys = _duplicate_catalog_keys(conn, all_keys)
    for track in tracks:
        cid = track["canonical_id"]
        choices = choices_by_id[cid]
        active = active_by_id[cid]
        has_valid_extraction = track["source_type"] == "catalog" and len(choices) > 1 and any(
            _valid_split_subset(choices, {(c["provider"], c["catalog_id"])}, duplicate_keys)
            for c in choices
        )
        track["can_split_release"] = has_valid_extraction and (
            any(p["aliases"] or p.get("distinct_album") for p in track["providers"])
            or bool(surviving_merges(history, cid, active))
        )
        track["split_picks"] = (
            _split_picks(track, choices, duplicate_keys) if track["can_split_release"] else []
        )


def playlist_audit(db: Database, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    if conn is not None:
        return _playlist_audit_conn(conn)
    with db.connect() as owned:
        owned.execute("BEGIN")
        return _playlist_audit_conn(owned)


def _playlist_audit_conn(conn: sqlite3.Connection) -> dict[str, Any]:
    playlists = conn.execute(
        f"""
        SELECT playlist_id, name, description, sync_mode, sync_mode_locked,
               {ytm_mirror_sql("p.playlist_id")} AS from_ytm_eligible
        FROM playlists AS p
        WHERE deleted_at IS NULL
        ORDER BY name, playlist_id
        """
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for playlist in playlists:
        rows.append(_playlist_row(conn, playlist))
    modes = Counter(row["sync_mode"] for row in rows)
    drifted = sum(1 for row in rows if row["drift_count"] > 0)
    return {
        "total": len(rows),
        "two_way": modes["two_way"],
        "from_ytm": modes["from_ytm"],
        "ignored": modes["ignored"],
        "drifted": drifted,
        "playlists": rows,
    }


def list_reviews(
    db: Database,
    *,
    status: str = "pending",
    review_id: str | None = None,
    reason: str | None = None,
    q: str = "",
    scope: ReviewScope = "all",
    confidence: ReviewConfidence = "all",
    decision: ReviewDecision = "all",
    with_research: bool = False,
    sort: ReviewSort = "confidence_desc",
    limit: int = 50,
    offset: int = 0,
    store: Any = None,
) -> dict[str, Any]:
    """Same payload as ``GET /api/reviews``. Imported lazily to keep this module read-only."""
    from music_brain.matching.reviews import list_review_page

    return list_review_page(
        db,
        review_id=review_id,
        status=status,
        reason=reason,
        q=q,
        scope=scope,
        confidence=confidence,
        decision=decision,
        with_research=with_research,
        sort=sort,
        limit=limit,
        offset=offset,
        store=store,
    )


def review_reason_counts(db: Database, *, conn: sqlite3.Connection | None = None) -> dict[str, int]:
    if conn is not None:
        return _review_reason_counts_conn(conn)
    with db.connect() as owned:
        return _review_reason_counts_conn(owned)


def _review_reason_counts_conn(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT reason, COUNT(*) AS total
        FROM review_queue
        WHERE status = 'pending'
        GROUP BY reason
        """
    ).fetchall()
    return {str(row["reason"]): int(row["total"]) for row in rows}


def active_provider_sets(
    db: Database, *, conn: sqlite3.Connection | None = None
) -> dict[str, set[str]]:
    if conn is not None:
        return _active_provider_sets_conn(conn)
    with db.connect() as owned:
        return _active_provider_sets_conn(owned)


def _active_provider_sets_conn(conn: sqlite3.Connection) -> dict[str, set[str]]:
    found = {provider: set() for provider in PROVIDERS}
    rows = conn.execute(
        """
        SELECT canonical_id, provider
        FROM track_provider_map
        WHERE status = 'active'
        """
    )
    for row in rows:
        provider = str(row["provider"])
        if provider in found:
            found[provider].add(str(row["canonical_id"]))
    return found


def overlap_counts(sets: dict[str, set[str]]) -> dict[str, int]:
    by_track: dict[str, set[str]] = defaultdict(set)
    for provider, canonical_ids in sets.items():
        for canonical_id in canonical_ids:
            by_track[canonical_id].add(provider)
    counts = {
        "all_three": 0,
        "spotify_apple": 0,
        "spotify_ytm": 0,
        "apple_ytm": 0,
        "spotify_only": 0,
        "apple_only": 0,
        "ytm_only": 0,
    }
    for providers in by_track.values():
        bucket = _overlap_bucket(providers)
        if bucket in counts:
            counts[bucket] += 1
    return counts


def _track_filters(
    conn: sqlite3.Connection,
    *,
    q: str,
    provider: str | None,
    overlap: str,
    release_state: str,
    liked_only: bool,
    ytm_uploads_only: bool,
    songs: bool = False,
) -> tuple[str, list[Any]]:
    clauses = []
    params: list[Any] = []
    if q:
        like = _like(q)
        folded = _like(normalize_text(q))
        isrc = _like((normalize_isrc(q) or q).upper())
        clauses.append(
            """
            (
                t.display_artist LIKE ? ESCAPE '\\'
                OR t.display_title LIKE ? ESCAPE '\\'
                OR t.display_album LIKE ? ESCAPE '\\'
                OR IFNULL(t.isrc, '') LIKE ? ESCAPE '\\'
                OR t.norm_artist LIKE ? ESCAPE '\\'
                OR t.canonical_id = ?
                OR t.canonical_id IN (
                    SELECT canonical_id FROM track_provider_bindings WHERE catalog_id = ?
                )
                OR t.norm_title LIKE ? ESCAPE '\\'
            )
            """
        )
        params.extend([like, like, like, isrc, folded, q, q, folded])
    if provider is not None:
        clauses.append(
            """
            EXISTS (
                SELECT 1 FROM track_provider_map AS filter_provider
                WHERE filter_provider.canonical_id = t.canonical_id
                  AND filter_provider.provider = ?
                  AND filter_provider.status = 'active'
            )
            """
        )
        params.append(provider)
    if ytm_uploads_only:
        clauses.append(
            f"""t.canonical_id IN (
                SELECT canonical_id FROM track_provider_bindings
                WHERE status = 'active' AND {YTM_UPLOAD_BINDING}
            )"""
        )
    if liked_only:
        clauses.append(
            """
            EXISTS (
                SELECT 1 FROM likes AS filter_like
                WHERE filter_like.canonical_id = t.canonical_id
                  AND filter_like.is_liked = 1
                  AND filter_like.deleted_at IS NULL
            )
            """
        )
    if release_state == "linked":
        clauses.append(
            "EXISTS (SELECT 1 FROM recording_group_members m WHERE m.canonical_id=t.canonical_id)"
        )
    elif release_state == "fallbacks":
        clauses.append("t.canonical_id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(active_fallback_canonical_ids(conn)))
    elif release_state == "split_candidates":
        # Defer the split module's sync dependencies until the audit module is initialized.
        from music_brain.matching.split_release import actionable_split_ids

        clauses.append("t.canonical_id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(actionable_split_ids(conn)))
    if overlap == "all_three":
        clauses.append(_count_clause("= 3", songs))
    elif overlap == "two_services":
        clauses.append(_count_clause("= 2", songs))
    elif overlap == "single_service":
        clauses.append(_count_clause("= 1", songs))
    return ("WHERE " + " AND ".join(clauses) if clauses else ""), params


def _count_clause(comparison: str, songs: bool) -> str:
    # A linked release makes the song available on its services too.
    releases = "= t.canonical_id" if not songs else """IN (
                SELECT t.canonical_id UNION ALL
                SELECT other.canonical_id FROM recording_group_members AS own
                JOIN recording_group_members AS other USING (group_id)
                WHERE own.canonical_id = t.canonical_id
            )"""
    return f"""
        (
            SELECT COUNT(DISTINCT counted.provider)
            FROM track_provider_map AS counted
            WHERE counted.canonical_id {releases} AND counted.status = 'active'
        ) {comparison}
    """


def _binding_details(
    row: sqlite3.Row, storefront: str, supplemental: str | None = None
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "provider_url": provider_url(row["provider"], row["catalog_id"], storefront=storefront)
    }
    if row["is_ytm_upload"]:
        # YouTube Music opens an upload by its video id too, but only for its owner.
        return {"is_ytm_upload": True, **details}
    if row["provider"] == "apple" and (row["catalog_id"] or "").strip():
        # Only this copy can attest to its status. Never choose between duplicate JSON keys.
        try:
            raw = _load_unique_json(row["raw_json"])
        except (ValueError, RecursionError):
            return details
        if not isinstance(raw, dict):
            return details
        status = raw.get("apple_cloud_status")
        if status in APPLE_UPLOAD_STATUSES:
            details["apple_cloud_status"] = status
        elif supplemental:
            details["apple_cloud_status"] = supplemental
        elif kind := _apple_file_kind(row["catalog_id"], raw):
            details["apple_cloud_status"] = kind
    return details


def _apple_file_kind(catalog_id: str, raw: dict[str, Any]) -> str | None:
    """What kind of file the owner has at Apple when it has no store number.

    Apple marks the ones it sold. It keeps the rest as they were uploaded, except
    for a few Matched ones that only the supplemental labels know.
    """
    if raw.get("apple_cloud_status") is None and valid_library_song_id(catalog_id):
        return {"purchase": "Purchased", "upload": "Uploaded"}.get(str(raw.get("source_kind")))
    return None


def _page_providers(
    conn: sqlite3.Connection,
    tracks: list[sqlite3.Row],
    storefront: str,
    labels: dict[str, str],
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    providers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    upload_owners: set[str] = set()
    if not tracks:
        return providers, upload_owners
    marks = ",".join("?" for _ in tracks)
    primary_albums = {row["canonical_id"]: row["album"] for row in tracks}
    aliases = defaultdict(list)
    for alias in conn.execute(
        f"SELECT id, canonical_id, provider, catalog_id, library_item_id, raw_json, "
        f"({YTM_UPLOAD_BINDING}) AS is_ytm_upload "
        f"FROM track_provider_aliases WHERE canonical_id IN ({marks}) ORDER BY id",
        tuple(row["canonical_id"] for row in tracks),
    ):
        if alias["is_ytm_upload"]:
            upload_owners.add(alias["canonical_id"])
        try:
            metadata = json.loads(alias["raw_json"] or "{}")
        except (ValueError, RecursionError):
            metadata = {}
        aliases[alias["canonical_id"], alias["provider"]].append(
            {
                "id": alias["id"],
                "catalog_id": alias["catalog_id"],
                "library_item_id": alias["library_item_id"],
                **_binding_details(alias, storefront),
                **{
                    key: metadata[key]
                    for key in ("title", "album")
                    if isinstance(metadata, dict) and isinstance(metadata.get(key), str)
                },
                **(
                    {"artwork_url": art}
                    if isinstance(metadata, dict)
                    and (art := sanitize_artwork_url(metadata.get("artwork_url")))
                    else {}
                ),
            }
        )
    active_rows = conn.execute(
        f"""
        SELECT id, canonical_id, provider, catalog_id, library_item_id, match_tier, status,
               ({YTM_UPLOAD_BINDING}) AS is_ytm_upload,
               CASE WHEN provider='apple' THEN raw_json END AS raw_json,
               tracks.source_type,
               CASE WHEN json_valid(raw_json) THEN json_extract(raw_json,'$.album') END AS album,
               CASE WHEN json_valid(raw_json) THEN json_extract(raw_json,'$.artwork_url') END
                   AS artwork_url
        FROM track_provider_map JOIN tracks USING (canonical_id)
        WHERE canonical_id IN ({marks}) AND status = 'active'
        ORDER BY canonical_id, CASE provider
            WHEN 'spotify' THEN 1 WHEN 'apple' THEN 2 WHEN 'ytm' THEN 3 ELSE 4 END
        """,
        tuple(row["canonical_id"] for row in tracks),
    ).fetchall()
    supplemental = primary_labels(
        conn,
        [
            r for r in active_rows
            if r["provider"] == "apple" and not aliases[r["canonical_id"], "apple"]
        ],
        labels,
    )
    fallback_primary: dict[str, str] = {}
    for item in active_rows:
        cid = item["canonical_id"]
        if item["is_ytm_upload"]:
            upload_owners.add(cid)
        if (
            cid not in fallback_primary
            and isinstance(item["catalog_id"], str)
            and item["catalog_id"].strip()
            and isinstance(item["album"], str)
            and item["album"].strip()
        ):
            fallback_primary[cid] = item["album"].strip()
    for item in active_rows:
        album = item["album"] if isinstance(item["album"], str) else ""
        primary = (primary_albums[item["canonical_id"]] or "").strip() or fallback_primary.get(
            item["canonical_id"], ""
        )
        copies = aliases[item["canonical_id"], item["provider"]]
        providers[item["canonical_id"]].append(
            {
                "provider": item["provider"],
                "catalog_id": item["catalog_id"],
                "library_item_id": item["library_item_id"],
                "match_tier": item["match_tier"],
                **(
                    {"album": album, "distinct_album": distinct_albums(primary, album)}
                    if album else {}
                ),
                **(
                    {"artwork_url": art}
                    if (art := sanitize_artwork_url(item["artwork_url"]))
                    else {}
                ),
                "aliases": copies,
                "status": item["status"],
                **_binding_details(item, storefront, supplemental.get(item["id"])),
            }
        )
    return providers, upload_owners


def _track_row(row: sqlite3.Row, providers: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "canonical_id": row["canonical_id"],
        "source_type": row["source_type"],
        "artist": row["artist"] or "",
        "title": row["title"] or "",
        "album": row["album"] or "",
        "isrc": row["isrc"],
        "duration_ms": row["duration_ms"],
        "artwork_url": sanitize_artwork_url(
            row["artwork_url"] if isinstance(row["artwork_url"], str) else None
        ),
        "liked": bool(row["liked"]),
        "overlap": _overlap_label(len(providers)),
        "providers": providers,
    }


def _playlist_row(conn: sqlite3.Connection, playlist: sqlite3.Row) -> dict[str, Any]:
    playlist_id = str(playlist["playlist_id"])
    maps = conn.execute(
        """
        SELECT provider, is_owner, is_collaborative
        FROM playlist_provider_map
        WHERE playlist_id = ?
        ORDER BY CASE provider
            WHEN 'spotify' THEN 1
            WHEN 'apple' THEN 2
            WHEN 'ytm' THEN 3
            ELSE 4
        END
        """,
        (playlist_id,),
    ).fetchall()
    if synced := _synced_copies(conn, playlist_id):
        sizes, counts, labels = synced
        warnings = []
    else:
        sizes, counts, labels, warnings = _mapped_copies(conn, playlist)
    providers = [str(row["provider"]) for row in maps]
    drift_count, only_on, missing_on = _drift(providers, counts, labels)
    owned = bool(maps) and all(
        established_owner(
            str(row["provider"]), bool(row["is_owner"]), bool(row["is_collaborative"])
        )
        for row in maps
    )
    return {
        "playlist_id": playlist_id,
        "name": playlist["name"],
        "sync_mode": playlist["sync_mode"],
        "sync_mode_locked": bool(playlist["sync_mode_locked"]),
        "drift_count": drift_count,
        "mirror_eligible": playlist["sync_mode"] == "two_way" and owned,
        "from_ytm_eligible": bool(playlist["from_ytm_eligible"]),
        "missing_providers": [provider for provider in PROVIDERS if provider not in providers],
        "providers": [
            {
                "provider": row["provider"],
                "track_count": sizes[row["provider"]]
                if row["provider"] in sizes
                else sum(counts.get(str(row["provider"]), Counter()).values()),
                "is_owner": bool(row["is_owner"]),
                "is_collaborative": bool(row["is_collaborative"]),
            }
            for row in maps
        ],
        "only_on_provider": only_on,
        "missing_on": missing_on,
        "warnings": warnings,
    }


def _mapped_copies(conn: sqlite3.Connection, playlist: sqlite3.Row) -> tuple:
    """The same as ``_synced_copies`` for a playlist that is not synced per song, and warnings."""
    from music_brain.sync.snapshots import resolve_snapshot_ids

    playlist_id = str(playlist["playlist_id"])
    items = conn.execute(
        """
        SELECT pi.canonical_id, pip.provider, t.display_artist, t.display_title, t.display_album
        FROM playlist_items AS pi
        JOIN playlist_item_provider_map AS pip ON pip.playlist_item_id = pi.id
        JOIN tracks AS t ON t.canonical_id = pi.canonical_id
        WHERE pi.playlist_id = ? AND pi.deleted_at IS NULL
        """,
        (playlist_id,),
    ).fetchall()
    counts: dict[str, Counter[str]] = {}
    labels: dict[tuple[str, str], tuple[str, str, str]] = {}
    for item in items:
        provider = str(item["provider"])
        canonical_id = str(item["canonical_id"])
        counts.setdefault(provider, Counter())[canonical_id] += 1
        labels[(provider, canonical_id)] = (
            item["display_artist"] or "",
            item["display_title"] or "",
            item["display_album"] or "",
        )
    # A fresh audit can observe a mirror while the live reconciler still owns
    # the old occurrence bindings. Report the read without rewriting history.
    warnings, observed = _playlist_observations(conn, playlist_id, playlist["sync_mode"])
    for provider, entries in observed.items():
        ids = resolve_snapshot_ids(conn, provider, entries)
        counts[provider] = Counter(cid for cid in ids if cid)
        for cid, entry in zip(ids, entries, strict=True):
            if cid and (provider, cid) not in labels:
                labels[provider, cid] = (
                    entry.get("artist") or "", entry.get("title") or "", entry.get("album") or ""
                )
    sizes = {provider: len(entries) for provider, entries in observed.items()}
    return sizes, counts, labels, warnings


def _synced_copies(conn: sqlite3.Connection, playlist_id: str) -> tuple | None:
    """What the per-song playlist sync last saw: rows per service, songs, and labels.

    Linked releases count as one song. A repeat in one copy is no difference,
    because the sync neither spreads nor removes the old ones.
    """
    sizes = {
        row[0]: 0 for row in conn.execute(
            "SELECT provider FROM playlist_sync_copies WHERE playlist_id=?", (playlist_id,)
        )
    }
    if not sizes:
        return None
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    labels: dict[tuple[str, str], tuple[str, str, str]] = {}
    first: dict[str, str] = {}
    for provider, song, cid, *label in conn.execute(
        """
        SELECT c.provider,
               COALESCE('g:' || g.group_id, 't:' || t.canonical_id, json_extract(e.value, '$.k')),
               t.canonical_id, t.display_artist, t.display_title, t.display_album
        FROM playlist_sync_copies AS c, json_each(c.state_json, '$.entries') AS e
        LEFT JOIN tracks AS t ON t.canonical_id = json_extract(e.value, '$.cid')
        LEFT JOIN recording_group_members AS g ON g.canonical_id = t.canonical_id
        WHERE c.playlist_id = ?
        ORDER BY t.canonical_id IS NULL
        """,
        (playlist_id,),
    ):
        sizes[provider] += 1
        if song:
            cid = first.setdefault(song, cid or song)
            counts[provider][cid] = 1
            labels.setdefault((provider, cid), tuple(text or "" for text in label))
    return sizes, counts, labels


def _drift(
    providers: list[str],
    counts: dict[str, Counter[str]],
    labels: dict[tuple[str, str], tuple[str, str, str]],
) -> tuple[int, dict[str, int], dict[str, list[dict[str, str]]]]:
    only_on = {provider: 0 for provider in providers}
    missing: dict[str, list[dict[str, str]]] = {provider: [] for provider in providers}
    if len(providers) < 2:
        return 0, only_on, missing
    canonical_ids: set[str] = set()
    for provider in providers:
        canonical_ids.update(counts.get(provider, Counter()))
    drift = 0
    for canonical_id in sorted(canonical_ids):
        present = {
            provider: counts.get(provider, Counter())[canonical_id] for provider in providers
        }
        highest = max(present.values())
        lowest = min(present.values())
        drift += highest - lowest
        artist, title, album = _label_for(canonical_id, providers, present, labels)
        for provider, count in present.items():
            only_on[provider] += count - lowest
            gap = highest - count
            for _ in range(gap):
                if len(missing[provider]) >= _MISSING_CAP:
                    break
                missing[provider].append(
                    {
                        "canonical_id": canonical_id,
                        "artist": artist,
                        "title": title,
                        "album": album,
                    }
                )
    return drift, only_on, missing


def _label_for(
    canonical_id: str,
    providers: list[str],
    present: dict[str, int],
    labels: dict[tuple[str, str], tuple[str, str, str]],
) -> tuple[str, str, str]:
    for provider in providers:
        if present.get(provider, 0) > 0 and (provider, canonical_id) in labels:
            return labels[(provider, canonical_id)]
    return "", "", ""


def _playlist_observations(
    conn: sqlite3.Connection, playlist_id: str, mode: str
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    rows = conn.execute(
        """
        SELECT provider, snapshot_json, latest_read_complete FROM sync_snapshots
        WHERE scope = ?
        ORDER BY provider
        """,
        (f"playlist:{playlist_id}",),
    ).fetchall()
    warnings: list[str] = []
    observed = {}
    if mode == "from_ytm" and any(not row["latest_read_complete"] for row in rows):
        warnings.append(
            "The last read missed all or part of a linked playlist. Counts may be out of date."
        )
    for row in rows:
        payload = _object(row["snapshot_json"])
        if mode == "from_ytm" and row["latest_read_complete"]:
            entries = payload.get("items") if isinstance(payload, dict) else payload
            if isinstance(entries, list) and all(isinstance(item, dict) for item in entries):
                observed[row["provider"]] = entries
        if (
            isinstance(payload, dict)
            and isinstance(payload.get("warning"), str)
            and payload["warning"]
        ):
            warnings.append(payload["warning"])
    return warnings, observed


def _apple_storefront(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT storefront FROM provider_accounts WHERE provider = 'apple'"
    ).fetchone()
    if row is None or not isinstance(row["storefront"], str):
        return "us"
    text = row["storefront"].strip()
    if len(text) == 2 and text.isalpha():
        return text.lower()
    return "us"


def _overlap_bucket(providers: set[str]) -> str:
    if providers >= {"spotify", "apple", "ytm"}:
        return "all_three"
    if providers == {"spotify", "apple"}:
        return "spotify_apple"
    if providers == {"spotify", "ytm"}:
        return "spotify_ytm"
    if providers == {"apple", "ytm"}:
        return "apple_ytm"
    if providers == {"spotify"}:
        return "spotify_only"
    if providers == {"apple"}:
        return "apple_only"
    return "ytm_only"


def _overlap_label(count: int) -> str:
    if count >= 3:
        return "all_three"
    if count == 2:
        return "two_services"
    return "single_service"


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _object(raw: object) -> Any:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
