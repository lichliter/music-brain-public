"""Preview and explicitly extract historical release bindings without provider calls."""

import hashlib
import json
import sqlite3
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from functools import partial
from itertools import groupby

from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow
from music_brain.history import RecordingEvent, record_events
from music_brain.ingest.album_context import album_fields
from music_brain.ingest.artwork import sanitize_artwork_url
from music_brain.ingest.models import valid_library_song_id
from music_brain.ingest.snapshots import (
    _spotify_veto_state,
    legacy_apple_alias,
    playlist_fallback_receipt,
    resolve_snapshot_bindings,
)
from music_brain.matching.artwork_similarity import compare_artwork_urls, load_cached_fingerprints
from music_brain.matching.guards import ReviewConflict, ReviewRejected, _merge_job_lock
from music_brain.matching.like_holds import _groups_for_writes
from music_brain.matching.merge_state import _replace_snapshot, _rewrite_spotify_veto
from music_brain.matching.normalize import (
    album_variant_compatible,
    album_versions_compatible,
    distinct_albums,
    normalize_album,
    normalize_isrc,
)
from music_brain.matching.recording_groups import (
    _catalog_ids,
    _exact,
    _fill_candidates,
    _idle,
    _slots,
    _snapshot,
    _streaming_slot,
    _validate_tracks,
    group_exclusions,
    group_pair_reviews,
    link_canonical_aliases,
    reconcile_provider_fallbacks,
)
from music_brain.matching.release_history import merged_sources, surviving_merges
from music_brain.matching.reviews import (
    _check_pending_writes,
    _refresh_primary_metadata,
    _require_recording_owner,
)
from music_brain.matching.split_tracklists import split_tracklist_verdict
from music_brain.matching.tracklist_similarity import (
    album_recording_version_conflict,
    compatible_tracks,
    load_cached_tracklist_context,
)
from music_brain.matching.uploads import restricted_video_ids
from music_brain.sync.snapshots import (
    _like_scopes,
    inherit_playlist_item_ids,
    load_json,
    pending_review_blocks,
    restore_legacy_playlist_owners,
)

type Key = tuple[str, str]


def _key(row) -> Key:
    return row["provider"], row["catalog_id"]


def _binding(row, *, evidence=None):
    raw = load_json(row["raw_json"])
    if not isinstance(raw, dict):
        raw = {}
    if evidence is not None:
        evidence[_key(row)] = raw
    return dict(
        **album_fields(raw),
        **{k: raw[k] for k in ("artist", "title", "explicit", "content_rating", "source_type")
           if k in raw},
        provider=row["provider"],
        catalog_id=row["catalog_id"],
        library_item_id=row["library_item_id"],
        is_alias=row["id"] < 0,
        artwork_url=sanitize_artwork_url(raw.get("artwork_url")),
        album=raw.get("album") if isinstance(raw.get("album"), str) else "",
        isrc=raw.get("isrc") if isinstance(raw.get("isrc"), str) else None,
        duration_ms=raw.get("duration_ms") if type(raw.get("duration_ms")) is int else None,
    )


def _mixed_metadata(bindings, *, tolerance=3000):
    codes = {code for b in bindings if (code := normalize_isrc(b["isrc"]))}
    times = [b["duration_ms"] for b in bindings if b["duration_ms"]]
    return len(codes) > 1 or bool(times and max(times) - min(times) > tolerance)


def list_split_release_candidates(
    conn, *, limit=100, offset=0, q="", classification="all", source: str = "all"
):
    """Stream the active catalog, including historical merges of disjoint primaries."""
    if classification not in {"all", "cross_release", "same_release", "ambiguous"}:
        raise ReviewRejected("Unknown release classification.")
    if source not in {"all", "actionable", "aliased", "merged"}:
        raise ReviewRejected("Unknown release source.")
    limit, offset = min(200, max(1, limit)), max(0, offset)
    total, candidates = 0, []
    for item in _split_candidates(
        conn, query=q.strip().casefold(), classification=classification, source=source
    ):
        if offset <= total < offset + limit:
            candidates.append(item)
        total += 1
    return dict(total=total, limit=limit, offset=offset, candidates=candidates)


_PROVIDER_ORDER = {p: i for i, p in enumerate(PROVIDERS)}


def _apple_binding_ids(binding):
    return {
        value
        for value in (binding.get("catalog_id"), binding.get("library_item_id"))
        if isinstance(value, str) and value
    }


def _duplicate_catalog_keys(conn, keys):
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


def _valid_extraction_subset(bindings, moved_keys, duplicate_keys=frozenset()):
    if not moved_keys or moved_keys & duplicate_keys:
        return False
    moved = [b for b in bindings if _key(b) in moved_keys]
    if not 1 <= len(moved) <= 3 or len({b["provider"] for b in moved}) != len(moved):
        return False
    remaining = [b for b in bindings if _key(b) not in moved_keys]
    if not remaining:
        return False
    moved_primary_providers = {b["provider"] for b in moved if not b["is_alias"]}
    if not any(
        (not b["is_alias"]) or b["provider"] in moved_primary_providers for b in remaining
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


def actionable_split_ids(conn) -> list[str]:
    """Library search needs every qualifying ID before applying its own SQL pagination."""
    return [
        item["canonical_id"]
        for item in _split_candidates(
            conn, classification="cross_release", source="actionable", require_splittable=True
        )
    ]


def _recording_version_conflict(left: str, right: str) -> bool:
    return album_recording_version_conflict(left, right)


def _is_cross_release_cluster(
    primary: str,
    album: str,
    members: list[dict],
    primary_codes: set[str],
    primary_urls: list[str | None],
    covers: dict,
) -> bool:
    if distinct_albums(primary, album):
        return not all(
            album_versions_compatible(primary, b["album"])
            and (
                normalize_isrc(b["isrc"]) in primary_codes
                or album_variant_compatible(primary, b["album"])
            )
            and compare_artwork_urls(primary_urls, [b["artwork_url"]], covers)[0] == "same"
            for b in members
        )
    # Packaging/remaster labels like "(2018 Remaster)" or "(Deluxe Edition)" strip to the same
    # album; only split them as cross_release when recording versions differ or covers disagree.
    return any(
        _recording_version_conflict(primary, b["album"])
        or (
            not album_versions_compatible(primary, b["album"])
            and compare_artwork_urls(primary_urls, [b["artwork_url"]], covers)[0] == "different"
        )
        for b in members
    )


def _split_candidates(conn, *, classification, source, query="", require_splittable=False):
    history = merged_sources(conn)
    alias_visibility = (
        "AND EXISTS (SELECT 1 FROM track_provider_map m "
        "WHERE m.canonical_id = a.canonical_id AND m.provider = a.provider AND m.status = 'active')"
        if require_splittable
        else ""
    )
    if source != "all":
        # Find current owners by physical ID, since a later merge can rewrite canonical IDs.
        # Alias owners already cover historical sources that are now aliases.
        owners = conn.execute(
            f"""
            SELECT a.canonical_id FROM track_provider_aliases a
            WHERE trim(a.catalog_id) != '' {alias_visibility}
            UNION
            SELECT m.canonical_id FROM json_each(?) h JOIN track_provider_map m
              ON m.provider = h.value->>0 AND m.catalog_id = h.value->>1
            WHERE m.status='active' AND trim(m.catalog_id) != ''
            """,
            (json.dumps(list(history)),),
        )
        owner_ids = [row[0] for row in owners]
        if not owner_ids:
            return
        # Single JSON parameter avoids SQLite variable limits while hitting owner indexes.
        rows = conn.execute(
            f"""
            WITH target(canonical_id) AS (SELECT value FROM json_each(?))
            SELECT b.*, t.display_artist, t.display_title, t.display_album, t.isrc, t.duration_ms
            FROM (
                SELECT id, canonical_id, provider, catalog_id, library_item_id, status, raw_json
                FROM track_provider_map
                WHERE canonical_id IN target AND status='active' AND trim(catalog_id)!=''
                UNION ALL
                SELECT -a.id AS id, a.canonical_id, a.provider, a.catalog_id, a.library_item_id,
                       'active' AS status, a.raw_json
                FROM track_provider_aliases a
                WHERE a.canonical_id IN target AND trim(a.catalog_id)!='' {alias_visibility}
            ) b JOIN tracks t USING(canonical_id)
            WHERE coalesce(t.source_type,'catalog')='catalog'
            ORDER BY t.display_artist,t.display_title,b.canonical_id,b.id
        """,
            (json.dumps(owner_ids),),
        )
    else:
        rows = conn.execute(
            """
            SELECT b.*, t.display_artist, t.display_title, t.display_album, t.isrc, t.duration_ms
            FROM track_provider_bindings b JOIN tracks t USING(canonical_id)
            WHERE b.status='active' AND trim(b.catalog_id)!=''
              AND coalesce(t.source_type,'catalog')='catalog'
            ORDER BY t.display_artist,t.display_title,b.canonical_id,b.id
        """
        )
    covers = load_cached_fingerprints(conn)
    tracklists = load_cached_tracklist_context(conn)
    staged = []
    for cid, group in groupby(rows, lambda r: r["canonical_id"]):
        first, *rest = group
        # Match Python's whitespace rules (SQLite trim() does not strip tabs/newlines).
        evidence = {}
        bindings = [
            _binding(r, evidence=evidence)
            for r in [first, *rest]
            if (r["catalog_id"] or "").strip()
        ]
        if not bindings:
            continue
        if require_splittable and (
            len(bindings) < 2 or not any(not b["is_alias"] for b in bindings)
        ):
            continue
        artist, title = first["display_artist"], first["display_title"]
        primary = (first["display_album"] or "").strip() or next(
            (
                b["album"].strip()
                for b in sorted(
                    (b for b in bindings if not b["is_alias"] and b["album"].strip()),
                    key=lambda b: _PROVIDER_ORDER.get(b["provider"], 99),
                )
            ),
            "",
        )
        if query and not any(
            query in s.casefold()
            for s in (
                cid,
                artist,
                title,
                primary,
                *(b["album"] for b in bindings),
                *(b["catalog_id"] for b in bindings),
            )
        ):
            continue
        merged = surviving_merges(history, cid, {_key(b) for b in bindings})
        # A matching cluster can contain only primaries while its alias is on the original.
        has_aliases = any(b["is_alias"] for b in bindings)
        if (
            (source == "aliased" and not has_aliases)
            or (source == "merged" and not merged)
            or (source == "actionable" and not (has_aliases or merged))
        ):
            continue
        compare = partial(
            split_tracklist_verdict, ctx=tracklists, covers=covers, raw=evidence,
            canonical_isrc=first["isrc"],
        )
        primaries = [
            b for b in bindings if not b["is_alias"] and not distinct_albums(primary, b["album"])
        ]
        # A reused name and cover can hide a second release even among primaries.
        ordered = sorted(primaries, key=lambda b: (
            _key(b) in merged, _PROVIDER_ORDER.get(b["provider"], 99)
        ))
        primaries = []
        displaced = set()
        confirmed = set()
        for b in ordered:
            # Compare to every retained primary. The first may lack cached evidence.
            result = compare(primaries, [b])
            if result == "different":
                displaced.add(_key(b))
                continue
            if (result == "same" and b["album"] != primary
                    and compare_artwork_urls(
                        [p["artwork_url"] for p in primaries], [b["artwork_url"]], covers
                    )[0] == "same"):
                confirmed.add(_key(b))
            primaries.append(b)
        cluster_bindings = []
        apple = next((b for b in bindings if b["provider"] == "apple" and not b["is_alias"]), None)
        for b in bindings:
            if (
                apple
                and not b["album"]
                and legacy_apple_alias(
                    b["provider"], apple["catalog_id"], b["catalog_id"], apple["library_item_id"]
                )
            ):
                b["album"] = apple["album"] or primary
            if (b["is_alias"] or _key(b) in merged or _key(b) in displaced
                    or _key(b) in confirmed or distinct_albums(primary, b["album"])):
                cluster_bindings.append(b)
        album_groups: list[tuple[str, list[dict]]] = []
        for b in cluster_bindings:
            norm = normalize_album(b["album"])
            b_displaced = _key(b) in displaced
            b_diff = compare([p for p in primaries if p is not b], [b]) == "different"
            placed = False
            for existing_norm, members in album_groups:
                if existing_norm != norm:
                    continue
                if any((_key(m) in displaced) != b_displaced for m in members):
                    continue
                if any(
                    (compare([p for p in primaries if p is not m], [m]) == "different")
                    != b_diff
                    for m in members
                ):
                    continue
                if compare(members, [b]) == "different":
                    continue
                members.append(b)
                placed = True
                break
            if not placed:
                album_groups.append((norm, [b]))
        primary_urls = [b["artwork_url"] for b in primaries]
        primary_codes = {normalize_isrc(b["isrc"]) for b in [first, *primaries]} - {None}

        clusters = []
        for normalized, members in album_groups:
            album = members[0]["album"]
            peers = [b for b in primaries if b not in members]
            peer_art = [p["artwork_url"] for p in peers]
            result = compare(peers, members)
            if result == "different":
                kind = "cross_release"
            elif result in {"ambiguous", "same"} and all(
                compare_artwork_urls(peer_art, [b["artwork_url"]], covers)[0] == "same"
                and (result == "same" or compare(peers, [b]) in {"same", "ambiguous"})
                for b in members
            ):
                if any(_recording_version_conflict(primary, b["album"]) for b in members):
                    kind = "cross_release"
                elif result == "same" and compatible_tracks(peers, members, first["isrc"]):
                    kind = "same_release"
                else:
                    kind = "ambiguous"
            elif not normalized or not normalize_album(primary) or _mixed_metadata(members):
                kind = "ambiguous"
            elif _is_cross_release_cluster(
                primary, album, members, primary_codes, primary_urls, covers
            ):
                kind = "cross_release"
            elif any(_key(b) in merged for b in members) or _mixed_metadata(
                [first, *primaries, *members], tolerance=3500
            ):
                kind = "ambiguous"
            else:
                kind = "same_release"
            if classification in ("all", kind):
                clusters.append(
                    dict(
                        classification=kind,
                        album=album,
                        bindings=members,
                        provider_count=len({b["provider"] for b in members}),
                    )
                )
        if not clusters:
            continue
        item = dict(
            canonical_id=cid,
            artist=artist,
            title=title,
            primary_album=primary,
            clusters=clusters,
            has_aliases=has_aliases,
            has_merge_history=bool(merged),
        )
        if require_splittable:
            staged.append((item, bindings))
        else:
            yield item
    if require_splittable and staged:
        all_keys = {
            _key(b)
            for item, _ in staged
            for cluster in item["clusters"]
            for b in cluster["bindings"]
        }
        dup_keys = _duplicate_catalog_keys(conn, all_keys)
        for item, bindings in staged:
            if any(
                _valid_extraction_subset(bindings, {_key(b)}, dup_keys)
                for cluster in item["clusters"]
                for b in cluster["bindings"]
            ):
                yield item


def _safe_to_split(conn, cid, providers):
    _idle(conn)
    _validate_tracks(conn, [cid])
    if cid not in _catalog_ids(conn, [cid]):
        raise ReviewConflict("Only catalog tracks can be split into catalog releases.")
    _check_pending_writes(conn, cid, cid)
    pending = {
        r["canonical_id"]: dict(r) for r in conn.execute("SELECT * FROM pending_like_writes")
    }
    groups, _, _ = _groups_for_writes(conn, pending)
    if any(cid in linked for linked in groups.values()):
        raise ReviewConflict("Wait for the interrupted Likes write to be verified.")
    if conn.execute(
        """
        SELECT 1 FROM pending_like_sources WHERE binding_canonical_id=:cid
        UNION ALL SELECT 1 FROM pending_like_writes w JOIN track_provider_bindings b
          USING(provider,catalog_id) WHERE b.canonical_id=:cid
        UNION ALL SELECT 1 FROM shared_like_resolutions r JOIN track_provider_bindings b
          ON b.provider=r.provider AND b.catalog_id=r.physical_catalog_id WHERE b.canonical_id=:cid
        UNION ALL SELECT 1 FROM shared_like_resolutions WHERE canonical_id=:cid
          OR keep_canonical_id=:cid OR :cid IN (SELECT value FROM json_each(owners_json))
          OR json_extract(target_json,'$.binding_canonical_id')=:cid
        UNION ALL SELECT 1 FROM shared_like_absences a JOIN like_fallback_claims c
          USING(provider,scope,physical_catalog_id)
          WHERE c.logical_canonical_id=:cid OR c.binding_canonical_id=:cid
        UNION ALL SELECT 1 FROM routine_like_conflicts WHERE canonical_id=:cid
    """,
        {"cid": cid},
    ).fetchone():
        raise ReviewConflict("Resolve pending Like changes or holds before splitting.")
    if conn.execute(
        """
        SELECT 1 FROM playlist_items i WHERE i.canonical_id=:cid AND (
          json_extract(i.provider_item_meta_json,'$.ytm_video_swap') IS NOT NULL OR EXISTS (
            SELECT 1 FROM pending_playlist_writes w WHERE w.scope='playlist:' || i.playlist_id))
        UNION ALL SELECT 1 FROM playlist_items i,
          json_tree(i.provider_item_meta_json,'$.ytm_video_swap') j
          JOIN track_provider_bindings b ON b.provider='ytm' AND b.catalog_id=j.value
          WHERE b.canonical_id=:cid
        UNION ALL SELECT 1 FROM pending_playlist_writes w, json_tree(w.entries_json) j
          WHERE j.value=:cid
        UNION ALL SELECT 1 FROM pending_playlist_writes w, json_tree(w.entries_json) j
          JOIN track_provider_bindings b ON b.provider=w.provider AND b.catalog_id=j.value
          WHERE j.key='catalog_id' AND b.canonical_id=:cid
    """,
        {"cid": cid},
    ).fetchone():
        raise ReviewConflict("Reconcile pending playlist changes before splitting.")
    blocks = pending_review_blocks(conn)
    if any(cid in blocks[p] for p in providers):
        raise ReviewConflict("Resolve the pending review on the selected service first.")


@dataclass
class _Plan:
    cid: str
    moved: set[Key]
    rows: dict[Key, sqlite3.Row]
    promotions: set[Key]
    preview: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # Only changed documents are serialized, once, after the new group revision is known.
    documents: dict[int, dict | list] = field(default_factory=dict)
    receipts: list[tuple[dict, int | None]] = field(default_factory=list)
    move_items: set[int] = field(default_factory=set)

    claims: list[sqlite3.Row] = field(default_factory=list)
    siblings: set[str] = field(default_factory=set)
    retarget: set[Key] = field(default_factory=set)
    move_veto: bool = False
    copy_unlike: bool = False
    has_extracted_like_receipt: bool = False


def _group_effect(conn, plan, linked, group, auto_fill):
    ids = [
        plan.cid,
        *(m["canonical_id"] for m in group["members"] if m["canonical_id"] != plan.cid),
    ]
    if linked and group_exclusions(conn, ids):
        raise ReviewConflict("A manual exclusion blocks linking these releases.")
    slots = _slots(conn, ids)
    # None denotes the new ID. Project the selected primaries and promotions
    # in memory so preview is usable even on a query-only SQLite connection.
    for key in plan.moved:
        p = key[0]
        slots[None, p] = plan.rows[key]
        if plan.rows[key]["id"] > 0:
            slots.pop((plan.cid, p))
    for key in plan.promotions:
        slots[plan.cid, key[0]] = plan.rows[key]
    plan.siblings = set(ids[1:])
    # Preserve explicit fill-ins even if auto-fill is disabled or an alias
    # was promoted in the vacated slot. Existing claims identify the copy used.
    claimed = {
        (c["logical_canonical_id"], c["provider"])
        for c in plan.claims
        if c["representation"] == "recording_fallback"
        and (c["provider"], c["physical_catalog_id"]) in plan.moved
    }
    existing = {}
    for f in group["fallbacks"]:
        cid, p, via = f["canonical_id"], f["provider"], f["via_canonical_id"]
        if (
            linked
            and via == plan.cid
            and (
                (cid, p) in claimed or any(k[0] == p and plan.rows[k]["id"] > 0 for k in plan.moved)
            )
        ):
            plan.retarget.add((cid, p))
            via = None
        if _exact(slots.get((via, p))):
            existing[cid, p] = via
    catalog_ids = _catalog_ids(conn, ids) | {None}
    order = [plan.cid, None, *ids[1:]]
    fills = (
        [
            dict(provider=p, canonical_id=cid, via_canonical_id=via)
            for cid, p, via in _fill_candidates(order, slots, catalog_ids)
            if (cid, p) not in existing
        ]
        if linked and auto_fill
        else []
    )
    # Likes never write to upload tracks, Apple library-only songs, or private videos.
    restricted = restricted_video_ids(conn)
    targets = {
        key: slot["catalog_id"]
        for key, slot in slots.items()
        if key[0] in catalog_ids and _streaming_slot(slot)
        and not (key[1] == "ytm" and slot["catalog_id"] in restricted)
    }
    for f in fills:
        existing[f["canonical_id"], f["provider"]] = f["via_canonical_id"]
    for (cid, provider), via in existing.items():
        if (via, provider) in targets:
            targets.setdefault((cid, provider), targets[via, provider])
    # An unrelated pending Like on a sibling is outside this split. Only
    # project new or redirected fill-ins for those existing group members.
    affected = plan.retarget | {(f["canonical_id"], f["provider"]) for f in fills}
    targets = {
        key: catalog
        for key, catalog in targets.items()
        if key[0] in (plan.cid, None) or key in affected
    }
    return targets, dict(
        link_as_alias=linked,
        auto_fill_unavailable=auto_fill,
        redirected_fallbacks=[
            dict(canonical_id=cid, provider=p) for cid, p in sorted(plan.retarget)
        ],
        auto_fallbacks=fills,
        group_id=group["groups"][0]["group_id"] if group["groups"] else None,
    )


def _project_changes(plan, targets, observed, desired, mapping, unremovable=frozenset()):
    """Project physical writes, collapsing shared Likes and honoring alias receipts."""
    adds, removes = [], []
    for p in PROVIDERS:
        for scope, _ in _like_scopes(p, mapping):
            copies = observed[p, scope]
            present = {catalog for catalogs in copies.values() for catalog in catalogs}
            wanted = {}
            for cid, liked in desired.items():
                if not liked:
                    continue
                if copies.get(cid):
                    wanted.update(dict.fromkeys(sorted(copies[cid]), cid))
                elif catalog := targets.get((cid, p)):
                    wanted[catalog] = cid
            for catalog in sorted(wanted.keys() - present):
                adds.append(
                    dict(provider=p, scope=scope, catalog_id=catalog, canonical_id=wanted[catalog])
                )
            for catalog in sorted(present - wanted.keys()):
                if (p, catalog) in unremovable or (p == "apple" and valid_library_song_id(catalog)):
                    continue
                owners = [cid for cid, catalogs in copies.items() if catalog in catalogs]
                if all(cid in (plan.cid, None) for cid in owners):
                    removes.append(
                        dict(
                            provider=p,
                            scope=scope,
                            catalog_id=catalog,
                            canonical_id=owners[0],
                        )
                    )
    for action, changes in [("add", adds), ("remove", removes)]:
        if changes:
            details = ", ".join(
                f"{c['provider']} {c['scope']} ({c['catalog_id']})" for c in changes
            )
            plan.warnings.append(f"The next sync may {action} Likes on {details}.")
    return adds, removes


def _likes(plan, conn, snapshots, like_mode, local, disputed, mapping, targets):
    liked = bool(local and local["is_liked"] and not local["deleted_at"])
    moved, kept = set(), set()
    observed = defaultdict(lambda: defaultdict(set))
    live_observed = defaultdict(lambda: defaultdict(set))
    public_observed = defaultdict(lambda: defaultdict(set))
    spotify_sides = set()
    relevant = set(plan.rows) | {(p, catalog) for (_, p), catalog in targets.items()}
    scopes = {(r["provider"], r["scope"]) for r in snapshots}
    for row in snapshots:
        p, scope = row["provider"], row["scope"]
        name = scope.removeprefix("live:")
        if name not in {"likes", "apple_library"}:
            continue
        is_live = scope.startswith("live:")
        current = is_live or (p, "live:" + name) not in scopes
        verified = (
            current
            and name in dict(_like_scopes(p, mapping))
            and row["latest_read_complete"]
            and row["id"] not in disputed
        )
        payload = json.loads(row["snapshot_json"])
        items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            continue
        # Skip unrelated rows in large Like libraries. A library handle may be
        # the only physical identity on an old Apple observation.
        handles = {
            r["library_item_id"]
            for r in plan.rows.values()
            if r["provider"] == p and r["library_item_id"]
        }
        items = [
            e
            for e in items
            if isinstance(e, dict)
            and (
                (p, e.get("catalog_id")) in relevant
                or e.get("library_item_id") in handles
                or e.get("canonical_id") == plan.cid
            )
        ]
        resolved = resolve_snapshot_bindings(conn, p, items, require_recording=name == "likes")
        for item, (owner, catalog) in zip(items, resolved, strict=True):
            extracted = (p, catalog) in plan.moved
            if playlist_fallback_receipt(item):
                owner = item["canonical_id"]
            if p == "spotify" and scope == "live:likes" and owner == plan.cid:
                spotify_sides.add(extracted if (p, catalog) in plan.rows else None)
            if catalog and owner and ((p, catalog) in relevant or owner == plan.cid):
                logical = None if extracted and owner == plan.cid else owner
                if current:
                    observed[p, name][logical].add(catalog)
                if is_live:
                    live_observed[p, name][logical].add(catalog)
                else:
                    public_observed[p, name][logical].add(catalog)
            if (p, catalog) not in plan.rows and not (
                playlist_fallback_receipt(item) and item["canonical_id"] == plan.cid
            ):
                continue
            if extracted:
                plan.documents[row["id"]] = payload
                plan.receipts.append((item, None))
                plan.has_extracted_like_receipt = True
                if local and not liked and like_mode == "evidence":
                    plan.copy_unlike = True
            if playlist_fallback_receipt(item) and item["canonical_id"] != plan.cid:
                continue
            if verified and not any(
                item.get(k)
                for k in (
                    "like_receipt_unverified",
                    "removal_unverified",
                    "catalog_retry_only",
                    "catalog_hold",
                )
            ):
                (moved if extracted else kept).add(p)
    if any(p == "spotify" for p, _ in plan.moved) and plan.cid in _spotify_veto_state(conn)[0]:
        if len(spotify_sides) != 1 or None in spotify_sides:
            raise ReviewConflict("Verify the ambiguous Spotify save before splitting.")
        plan.move_veto = True in spotify_sides
    if not moved:
        plan.warnings.append("No verified Like was found for the extracted release.")
    elif not kept:
        plan.warnings.append("No verified Like was found for the original release.")
    if like_mode == "evidence":
        # A local unlike takes precedence over older positive receipts. Without any
        # evidence for either side leave the existing membership where it was.
        original = bool(kept or (liked and not moved)) and (not local or liked)
        extracted = bool(moved) and (not local or liked)
    else:
        original = like_mode in {"both", "keep_original"}
        extracted = like_mode in {"both", "move_to_extracted"}
        plan.warnings.append("Overriding Likes may cause changes on the next sync.")
    desired = {plan.cid: original, None: extracted}
    for (cid,) in conn.execute(
        "SELECT canonical_id FROM likes WHERE is_liked AND deleted_at IS NULL "
        "AND canonical_id IN (SELECT value FROM json_each(?)) ORDER BY canonical_id",
        (json.dumps(sorted(plan.siblings)),),
    ):
        desired[cid] = True
    unremovable = {("ytm", vid) for vid in restricted_video_ids(conn)}
    adds, removes = _project_changes(plan, targets, observed, desired, mapping, unremovable)
    # Cached sync reads the public snapshot as current against live: as baseline.
    # If a newer public audit gained a split release, include its projected adds/removes.
    divergent = False
    cached_observed = defaultdict(lambda: defaultdict(set))
    cached_desired = dict(desired)
    for p in PROVIDERS:
        for scope_name, _ in _like_scopes(p, mapping):
            has_live = (p, "live:" + scope_name) in scopes
            has_public = (p, scope_name) in scopes
            current_view = (
                public_observed[p, scope_name]
                if has_public
                else live_observed[p, scope_name]
            )
            cached_observed[p, scope_name] = current_view
            if has_live and has_public:
                for logical_key in (plan.cid, None):
                    live_set = live_observed[p, scope_name].get(logical_key, set())
                    pub_set = public_observed[p, scope_name].get(logical_key, set())
                    if pub_set != live_set:
                        divergent = True
                    if pub_set - live_set:
                        cached_desired[logical_key] = True
    if divergent:
        c_adds, c_removes = _project_changes(
            plan, targets, cached_observed, cached_desired, mapping, unremovable
        )
        seen_adds = {(c["provider"], c["scope"], c["catalog_id"], c["canonical_id"]) for c in adds}
        for item in c_adds:
            key = (item["provider"], item["scope"], item["catalog_id"], item["canonical_id"])
            if key not in seen_adds:
                seen_adds.add(key)
                adds.append(item)
        seen_removes = {
            (c["provider"], c["scope"], c["catalog_id"], c["canonical_id"]) for c in removes
        }
        for item in c_removes:
            key = (item["provider"], item["scope"], item["catalog_id"], item["canonical_id"])
            if key not in seen_removes:
                seen_removes.add(key)
                removes.append(item)
    return dict(
        like_mode=like_mode,
        projected_adds=adds,
        projected_removes=removes,
        original_liked=original,
        extracted_liked=extracted,
        extracted_providers=sorted(moved),
        remaining_providers=sorted(kept),
    )


def _playlists(plan, conn, snapshots, items, maps):
    """Classify by occurrence, never by playlist position or canonical membership alone."""
    by_playlist = defaultdict(list)
    by_id = {}
    for item in items:
        by_id[str(item["id"])] = item
        by_playlist[item["playlist_id"]].append(item)
    evidence = defaultdict(lambda: defaultdict(set))
    prior = {}
    uncertain = set()
    for row in snapshots:  # live before public
        p, scope = row["provider"], row["scope"]
        name = scope.removeprefix("live:")
        if not name.startswith("playlist:"):
            continue
        pid = name.removeprefix("playlist:")
        payload = json.loads(row["snapshot_json"])
        entries = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            continue
        resolved = resolve_snapshot_bindings(conn, p, entries)
        restored = [dict(e) if isinstance(e, dict) else e for e in entries]
        if scope.startswith("live:"):
            prior[p, pid] = restored
        elif (p, pid) in prior:
            inherit_playlist_item_ids(p, restored, prior[p, pid])
        owners = [owner for owner, _ in resolved]
        restore_legacy_playlist_owners(conn, p, pid, restored, owners)
        for entry, copy, (owner, catalog) in zip(entries, restored, resolved, strict=True):
            if not isinstance(entry, dict):
                continue
            item = by_id.get(str(copy.get("item_id")))
            if item and item["playlist_id"] != pid:
                item = None
            if (
                not item
                and not copy.get("item_id")
                and owner == plan.cid
                and len(by_playlist[pid]) == 1
                and owners.count(plan.cid) == 1
            ):
                item = by_playlist[pid][0]
            key = p, catalog
            extracted = key in plan.moved
            if item and owner == plan.cid:
                side = "extracted" if extracted else "remaining" if key in plan.rows else "unknown"
                evidence[item["id"]][p].add(side)
            if not extracted:
                continue
            iid = None
            if owner == plan.cid:
                if item:
                    iid = item["id"]
                    # Mirror deletion requires a previously stamped occurrence receipt.
                    if item["sync_mode"] != "from_ytm":
                        entry["item_id"] = iid
                elif by_playlist[pid]:
                    # Several indistinguishable copies lack even a restorable item ID.
                    # Keep logical ownership sticky on every possible survivor.
                    uncertain.add(pid)
                    iid = 0
                else:
                    plan.warnings.append(
                        f"{pid} has an unmatched {p} receipt. Check its membership."
                    )
            plan.documents[row["id"]] = payload
            plan.receipts.append((entry, iid))

    for row in maps:
        # Spotify and handle-less rows store <remote playlist>:<index>:<catalog>.
        # Opaque Apple and YouTube handles need independent catalog evidence.
        p, item_id = row["provider"], row["playlist_item_id"]
        raw = row["provider_item_id"].removeprefix(f"{row['provider_playlist_id']}:")
        position, sep, suffix = raw.partition(":")
        catalog = suffix if sep and position.isdecimal() else raw
        if p == "apple" and (p, catalog) not in plan.rows:
            handle = raw.split("#")[0]
            matches = [
                r["catalog_id"]
                for r in plan.rows.values()
                if r["provider"] == p and r["library_item_id"] == handle
            ]
            if len(matches) == 1:
                catalog = matches[0]
        if (p, catalog) in plan.rows:
            evidence[item_id][p].add("extracted" if (p, catalog) in plan.moved else "remaining")
        elif not evidence[item_id][p]:
            evidence[item_id][p].add("unknown")

    result = []
    for pid, occurrences in by_playlist.items():
        if not occurrences:
            continue
        details = []
        for item in occurrences:
            iid = item["id"]
            sides = evidence[iid]
            moved = sorted(p for p in sides if "extracted" in sides[p])
            kept = sorted(p for p in sides if "remaining" in sides[p])
            unknown = (
                pid in uncertain or not sides or any("unknown" in seen for seen in sides.values())
            )
            if moved and not kept and not unknown:
                plan.move_items.add(iid)
            ambiguous = unknown or bool(moved and kept)
            if ambiguous:
                plan.warnings.append(
                    f"{item['name']} · item {iid} has mixed or incomplete evidence. "
                    "It stays on the original release."
                )
            details.append(
                dict(
                    item_id=iid,
                    position=item["position"],
                    extracted_providers=moved,
                    remaining_providers=kept,
                    move=iid in plan.move_items,
                    ambiguous=ambiguous,
                )
            )
        result.append(
            dict(
                playlist_id=pid,
                name=occurrences[0]["name"],
                sync_mode=occurrences[0]["sync_mode"],
                occurrences=details,
            )
        )
    return result


def _review_effect(conn, plan, linked):
    resolving = group_pair_reviews(conn, {plan.cid, *plan.siblings}) if linked else {}

    def involves(track, provider):
        if not isinstance(track, dict):
            return False
        if track.get("canonical_id") == plan.cid:
            return True
        service = track.get("provider") or provider
        catalog = track.get("catalog_id")
        return (
            isinstance(service, str)
            and isinstance(catalog, str)
            and (service, catalog) in plan.rows
        )

    pending = []
    for row in conn.execute("SELECT * FROM review_queue WHERE status='pending' ORDER BY review_id"):
        source = load_json(row["source_track_json"])
        candidates = load_json(row["candidates_json"])
        research = load_json(row["research_json"])
        target = row["target_provider"]
        if (
            row["review_id"] in resolving
            or row["canonical_id"] == plan.cid
            or involves(source, row["source_provider"])
            or (isinstance(candidates, list) and any(involves(c, target) for c in candidates))
            or (isinstance(research, dict) and involves(research.get("candidate"), target))
        ):
            pending.append(dict(row))
    return pending, [
        dict(
            review_id=r["review_id"],
            reason=r["reason"],
            source_provider=r["source_provider"],
            target_provider=r["target_provider"],
            will_resolve=r["review_id"] in resolving,
        )
        for r in pending
    ]


def _split_state(conn, cid):
    state = {}
    for table in (
        "split_guards",
        "routine_observed_work",
        "routine_like_absences",
        "contradicted_like_receipts",
    ):
        state[table] = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM {table} WHERE canonical_id=? ORDER BY rowid", (cid,)
            )
        ]
    state["split_checkpoints"] = [
        dict(row)
        for row in conn.execute(
            """SELECT c.* FROM split_checkpoints c JOIN track_provider_map m ON m.id=c.binding_id
               WHERE m.canonical_id=? ORDER BY c.binding_id,c.snapshot_id""",
            (cid,),
        )
    ]
    return state


def _prepare(
    conn, cid, bindings, linked, like_mode, auto_fill, *, confirming=False,
):
    if like_mode not in {"evidence", "both", "keep_original", "move_to_extracted"}:
        raise ReviewRejected("Unknown Like mode.")
    if not 1 <= len(bindings) <= 3 or len({p for p, _ in bindings}) != len(bindings):
        raise ReviewRejected("Choose one binding per service, from one to three services.")
    moved = {(p, c) for p, c in bindings}
    if any(p not in PROVIDERS or not c.strip() for p, c in moved):
        raise ReviewRejected("Choose active provider bindings.")
    _safe_to_split(conn, cid, {p for p, _ in moved})
    all_rows = list(
        conn.execute(
            "SELECT * FROM track_provider_bindings WHERE canonical_id=? ORDER BY provider,id",
            (cid,),
        )
    )
    rows = {
        _key(r): r for r in all_rows if r["status"] == "active" and (r["catalog_id"] or "").strip()
    }
    if not moved <= rows.keys():
        raise ReviewConflict("Selected bindings changed. Refresh the library.")
    remaining = rows.keys() - moved

    def apple_ids(k):
        return {k[1], rows[k]["library_item_id"]} - {None, ""}

    promotions = set()
    for key in moved:
        _require_recording_owner(conn, key, cid)
        if key[0] == "apple":
            # A library spelling and its numeric catalog ID cannot be split into
            # different recordings without invalidating Apple removal evidence.
            if any(apple_ids(key) & apple_ids(k) for k in remaining if k[0] == "apple"):
                raise ReviewConflict("These Apple IDs share a library song and must stay together.")
        if rows[key]["id"] > 0:
            aliases = [k for k in remaining if k[0] == key[0]]
            if aliases:
                promotions.add(min(aliases, key=lambda k: abs(rows[k]["id"])))
    if not promotions and not any(rows[k]["id"] > 0 for k in remaining):
        if confirming:
            raise ReviewConflict("Remaining bindings changed. Refresh the library.")
        raise ReviewRejected("The original release must retain an active primary binding.")
    plan = _Plan(cid, moved, rows, promotions)
    group = _snapshot(conn, [cid])
    local = conn.execute("SELECT * FROM likes WHERE canonical_id=?", (cid,)).fetchone()
    state = _split_state(conn, cid)
    disputed = {
        r["snapshot_id"]
        for table in ("routine_like_absences", "contradicted_like_receipts")
        for r in state[table]
    }
    mapping = conn.execute("SELECT apple_likes_mapping FROM sync_settings").fetchone()[0]
    items = list(
        conn.execute(
            """
        SELECT i.*,p.name,p.sync_mode FROM playlist_items i JOIN playlists p USING(playlist_id)
        WHERE i.canonical_id=? ORDER BY i.playlist_id,i.position,i.id
    """,
            (cid,),
        )
    )
    maps = list(
        conn.execute(
            """
        SELECT m.*,pm.provider_playlist_id FROM playlist_item_provider_map m
        JOIN playlist_items i ON i.id=m.playlist_item_id
        LEFT JOIN playlist_provider_map pm ON pm.playlist_id=i.playlist_id
          AND pm.provider=m.provider WHERE i.canonical_id=? ORDER BY m.id
    """,
            (cid,),
        )
    )
    plan.claims = list(
        conn.execute(
            """
        SELECT * FROM like_fallback_claims WHERE logical_canonical_id=? OR binding_canonical_id=?
        ORDER BY provider,scope,physical_catalog_id,logical_canonical_id
    """,
            (cid, cid),
        )
    )
    snapshots = list(
        conn.execute(
            """
        SELECT * FROM sync_snapshots s WHERE scope IN (
          'likes','apple_library','live:likes','live:apple_library','veto:likes')
          OR ((scope LIKE 'playlist:%' OR scope LIKE 'live:playlist:%') AND (
            replace(scope,'live:','') IN (
              SELECT 'playlist:' || playlist_id FROM playlist_items WHERE canonical_id=:cid)
            OR instr(snapshot_json,:cid)
            OR EXISTS (SELECT 1 FROM json_each(:moved) k
                       WHERE k.value->>0=s.provider AND instr(snapshot_json,k.value->>1))
          ))
        ORDER BY scope LIKE 'live:%' DESC,id
    """,
            dict(cid=cid, moved=json.dumps(sorted(moved))),
        )
    )
    targets, effect = _group_effect(conn, plan, linked, group, auto_fill)
    state["review_queue"], reviews = _review_effect(conn, plan, linked)
    likes = _likes(plan, conn, snapshots, like_mode, local, disputed, mapping, targets)
    playlists = _playlists(plan, conn, snapshots, items, maps)
    if any(playlist_fallback_receipt(entry) for entry, _ in plan.receipts):
        plan.warnings.append("Historical fill-in receipts retain their logical owners.")
    if not linked and any(
        iid is not None and iid not in plan.move_items for _, iid in plan.receipts
    ):
        plan.warnings.append("Mixed playlist copies will keep detached receipts.")
    extracted = [_binding(rows[k]) for k in sorted(moved)]
    kept = [dict(_binding(rows[k]), promoted=k in promotions) for k in sorted(remaining)]
    if _mixed_metadata(extracted):
        plan.warnings.append("The selected recordings disagree on ISRC or duration.")
    albums = {normalize_album(b["album"]) for b in extracted}
    if len(albums) != 1 or "" in albums:
        plan.warnings.append("The selected bindings have missing or conflicting album names.")
    elif any(normalize_album(b["album"]) in albums for b in kept):
        plan.warnings.append(
            "These may be regional IDs for the same release. Check before splitting."
        )
    plan.preview = dict(
        canonical_id=cid,
        extracted_bindings=extracted,
        remaining_bindings=kept,
        recording_group_effect=effect,
        likes_effect=likes,
        playlists_effect=playlists,
        reviews_effect=reviews,
        warnings=plan.warnings,
    )
    # Include actual JSON, even if a legacy writer failed to advance the saved hash.
    digest = hashlib.sha256(
        json.dumps([plan.preview, group, mapping, state], sort_keys=True).encode()
    )
    track = conn.execute("SELECT * FROM tracks WHERE canonical_id=?", (cid,)).fetchone()
    for row in [track, local, *all_rows, *items, *maps, *plan.claims, *snapshots]:
        if row:
            digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
    plan.preview["split_revision"] = digest.hexdigest()
    return plan


def preview_split_release(
    conn,
    canonical_id,
    bindings,
    *,
    link_as_alias=True,
    like_mode="evidence",
    auto_fill_unavailable=True,
):
    return _prepare(
        conn, canonical_id, bindings, link_as_alias, like_mode, auto_fill_unavailable
    ).preview


def _move_bindings(conn, plan, new, now):
    conn.execute("INSERT INTO tracks(canonical_id) VALUES(?)", (new,))
    for key in [*sorted(plan.moved), *sorted(plan.promotions)]:
        row = plan.rows[key]
        owner = new if key in plan.moved else plan.cid
        if row["id"] < 0:
            conn.execute("DELETE FROM track_provider_aliases WHERE id=?", (-row["id"],))
            conn.execute(
                """
                INSERT INTO track_provider_map (
                  canonical_id,provider,catalog_id,library_item_id,raw_json,match_tier,
                  match_confidence,status,updated_at
                ) VALUES(?,?,?,?,?,'manual',1,'active',?)
            """,
                (owner, *key, row["library_item_id"], row["raw_json"], now),
            )
        else:
            conn.execute(
                """
                UPDATE track_provider_map SET canonical_id=?, match_tier='manual',
                    match_confidence=1,updated_at=? WHERE id=?
            """,
                (new, now, row["id"]),
            )
    for p, _ in plan.moved:
        if not any(provider == p for _, provider in plan.retarget):
            reconcile_provider_fallbacks(conn, plan.cid, p, now)
    for cid in (plan.cid, new):
        conn.executemany(
            """
            INSERT OR IGNORE INTO split_guards(provider,canonical_id)
            SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM track_provider_map
              WHERE provider=? AND canonical_id=? AND status='active' AND trim(catalog_id)!='')
        """,
            [(p, cid, p, cid) for p in PROVIDERS],
        )
        _refresh_primary_metadata(conn, cid, now, {p for p, _ in plan.promotions})


def _moved_receipt(plan, new, group, owner, representation):
    """Retarget saved receipts and physical claims under the same ownership rules."""
    if owner == plan.cid:
        return dict(
            binding_canonical_id=new, representation="exact", group_id=None, group_revision=None
        )
    if group and owner in plan.siblings and representation == "recording_fallback":
        return dict(
            binding_canonical_id=new,
            representation=representation,
            group_id=group["group_id"],
            group_revision=group["group_revision"],
        )
    # A detached receipt keeps its historical group provenance.
    return dict(binding_canonical_id=new, representation="detached")


def _apply_memberships(conn, plan, new, group, now):
    effect = plan.preview["likes_effect"]
    for cid, liked in ((plan.cid, effect["original_liked"]), (new, effect["extracted_liked"])):
        if liked:
            conn.execute(
                """
                INSERT INTO likes(canonical_id,updated_at) VALUES(?,?)
                ON CONFLICT(canonical_id) DO UPDATE SET is_liked=1,deleted_at=NULL,updated_at=?
                WHERE NOT is_liked OR deleted_at IS NOT NULL
            """,
                (cid, now, now),
            )
        elif cid == new and plan.copy_unlike:
            conn.execute(
                """
                INSERT INTO likes(canonical_id,is_liked,liked_at,deleted_at,updated_at)
                SELECT ?,0,liked_at,coalesce(deleted_at,updated_at),updated_at
                FROM likes WHERE canonical_id=?
            """,
                (new, plan.cid),
            )
        elif cid == new and plan.has_extracted_like_receipt:
            # An unverified positive receipt excluded from evidence must not
            # seed a brand-new Like under union bootstrap on the next sync.
            conn.execute(
                """
                INSERT INTO likes(canonical_id,is_liked,deleted_at,updated_at)
                VALUES(?,0,?,?) ON CONFLICT(canonical_id) DO UPDATE
                SET is_liked=0,deleted_at=excluded.deleted_at,updated_at=excluded.updated_at
            """,
                (new, now, now),
            )
        elif effect["like_mode"] != "evidence":
            # An explicit unlike must survive bootstrap even without a prior local row.
            conn.execute(
                """
                INSERT INTO likes(canonical_id,is_liked,deleted_at,updated_at)
                VALUES(?,0,?,?) ON CONFLICT(canonical_id) DO UPDATE
                SET is_liked=0,deleted_at=excluded.deleted_at,updated_at=excluded.updated_at
            """,
                (cid, now, now),
            )
        elif cid == plan.cid:
            conn.execute(
                """
                UPDATE likes SET is_liked=0,deleted_at=?,updated_at=?
                WHERE canonical_id=? AND is_liked AND deleted_at IS NULL
            """,
                (now, now, cid),
            )
    conn.executemany(
        "UPDATE playlist_items SET canonical_id=?,updated_at=? WHERE id=?",
        [(new, now, iid) for iid in plan.move_items],
    )
    # Occurrence IDs (and thus all provider handles) stay unchanged. A mixed
    # occurrence keeps its logical owner even when that owner has an exact slot.
    saves, absent = _spotify_veto_state(conn)
    for entry, iid in plan.receipts:
        if playlist_fallback_receipt(entry) and entry["canonical_id"] != plan.cid:
            entry.update(
                _moved_receipt(plan, new, group, entry["canonical_id"], entry["representation"])
            )
        elif iid is not None and iid not in plan.move_items:
            entry.update(
                canonical_id=plan.cid,
                binding_canonical_id=new,
                representation="recording_fallback" if group else "detached",
                group_id=group.get("group_id"),
                group_revision=group.get("group_revision"),
            )
        else:
            entry["canonical_id"] = new
            if entry.get("representation") or entry.get("binding_canonical_id"):
                entry.update(_moved_receipt(plan, new, group, plan.cid, "exact"))
    for sid, payload in plan.documents.items():
        _replace_snapshot(conn, sid, payload)
    vacated = {p for p, _ in plan.moved} - {p for p, _ in plan.rows.keys() - plan.moved}
    if saves:
        if plan.move_veto:
            _rewrite_spotify_veto(conn, saves, absent, plan.cid, new)
        else:
            _rewrite_spotify_veto(conn, saves, absent)
    for p, _ in plan.moved:
        # Hash replacement keeps revocations pinned. Carry the original safety
        # constraints to the physical release too when both sides had a copy.
        for table, extra in (
            ("routine_like_absences", ""),
            ("contradicted_like_receipts", ",observed_absent"),
        ):
            conn.execute(
                f"""
                INSERT OR IGNORE INTO {table}(snapshot_id,canonical_id{extra})
                SELECT snapshot_id,?{extra} FROM {table} WHERE canonical_id=? AND snapshot_id IN (
                  SELECT id FROM sync_snapshots WHERE provider=?)
            """,
                (new, plan.cid, p),
            )
        if p in vacated:
            conn.execute(
                """
                UPDATE routine_observed_work SET canonical_id=?
                WHERE canonical_id=? AND source_provider=?
            """,
                (new, plan.cid, p),
            )
    for claim in plan.claims:
        if (
            claim["binding_canonical_id"] != plan.cid
            or (claim["provider"], claim["physical_catalog_id"]) not in plan.moved
        ):
            continue
        owner = claim["logical_canonical_id"]
        receipt = _moved_receipt(plan, new, group, owner, claim["representation"])
        conn.execute(
            """UPDATE like_fallback_claims SET binding_canonical_id=:binding_canonical_id,
                  logical_canonical_id=:owner, representation=:representation,
                  group_id=:group_id, group_revision=:group_revision, updated_at=:now
               WHERE provider=:provider AND scope=:scope
                 AND physical_catalog_id=:physical_catalog_id
                 AND logical_canonical_id=:logical_canonical_id""",
            {**claim, **receipt, "owner": new if owner == plan.cid else owner, "now": now},
        )


def execute_split_release(
    db: Database,
    canonical_id: str,
    bindings: list[Key],
    *,
    expected_split_revision: str,
    link_as_alias=True,
    auto_fill_unavailable=True,
    like_mode="evidence",
    allow_remote_changes=False,
):
    with _merge_job_lock(db), db.transaction(immediate=True) as conn:
        plan = _prepare(
            conn,
            canonical_id,
            bindings,
            link_as_alias,
            like_mode,
            auto_fill_unavailable,
            confirming=True,
        )
        preview = plan.preview
        if expected_split_revision != preview["split_revision"]:
            raise ReviewConflict("The release changed. Refresh the library and preview again.")
        likes = preview["likes_effect"]
        if (
            likes["projected_adds"] or likes["projected_removes"]
        ) and allow_remote_changes is not True:
            raise ReviewConflict("Acknowledge the projected remote Like changes before splitting.")
        new, now = str(uuid.uuid4()), utcnow()
        _move_bindings(conn, plan, new, now)
        group = (
            link_canonical_aliases(
                conn,
                canonical_id,
                new,
                auto_fill_unavailable=auto_fill_unavailable,
                redirect_fallbacks=plan.retarget,
                from_split_release=True,
            )
            if link_as_alias
            else {}
        )
        _apply_memberships(conn, plan, new, group, now)
        record_events(
            conn,
            [
                RecordingEvent(
                    kind="confirmed",
                    canonical_id=cid,
                    reason="split_release",
                    catalog_keys=tuple(sorted(keys)),
                    run_id=new,
                )
                for cid, keys in [(canonical_id, plan.rows.keys() - plan.moved), (new, plan.moved)]
            ],
            recorded_at=now,
        )
        return dict(
            original_canonical_id=canonical_id,
            new_canonical_id=new,
            group_id=group.get("group_id"),
            group_revision=group.get("group_revision"),
            extracted_bindings=preview["extracted_bindings"],
            remaining_bindings=preview["remaining_bindings"],
            likes_split=preview["likes_effect"],
            playlists_updated=len(
                {
                    p["playlist_id"]
                    for p in preview["playlists_effect"]
                    if any(i["extracted_providers"] for i in p["occurrences"])
                }
            ),
        )
