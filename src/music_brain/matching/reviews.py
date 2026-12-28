"""Needs-review listing and local resolution. Nothing here writes to a provider."""

import hashlib
import json
import sqlite3
import uuid
from collections import Counter, defaultdict
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import combinations
from pathlib import Path
from typing import Any, Literal

from music_brain.constants import AUDIT_REASONS, PAIR_AUDIT_REASONS, PROVIDERS
from music_brain.db import Database, live_job_running, utcnow
from music_brain.ingest.album_context import album_fields, positive, valid_album_id
from music_brain.ingest.artwork import provider_url, sanitize_artwork_url
from music_brain.ingest.models import valid_library_song_id
from music_brain.ingest.snapshots import _catalog_hash, legacy_apple_alias
from music_brain.matching.artwork_similarity import compare_artwork_urls, load_cached_fingerprints
from music_brain.matching.exclusions import (
    canonical_pair,
    exclusion_id,
    insert_exclusion,
    link_exclusion_review,
    unlink_exclusion_review,
)
from music_brain.matching.guards import (
    ReviewConflict,
    ReviewRejected,
    _merge_job_lock,
    check_pending_writes,
)
from music_brain.matching.matcher import title_features
from music_brain.matching.merge_state import move_sync_state, split_sync_state
from music_brain.matching.normalize import (
    album_versions_compatible,
    distinct_albums,
    extract_version_tags,
    normalize_album,
    normalize_isrc,
    normalize_text,
    repeated_surname_album,
    versions_compatible,
)
from music_brain.matching.recording import recording_conflict, stored_recording
from music_brain.matching.recording_groups import (
    confirm_review_fallback,
    group_exclusions,
    group_track_ids,
    hand_over_links,
    hydrate_recording_groups,
    link_canonical_aliases,
    reciprocal_pair_review_ids,
    reconcile_provider_fallbacks,
    sibling_identities,
    undo_link_alias,
    undo_review_fallback,
    usable_catalog_slot,
)
from music_brain.matching.review_album_alignment import individual_album_alignment
from music_brain.matching.split_tracklists import aligned_review_recording
from music_brain.matching.tracklist_similarity import (
    UNKNOWN,
    TracklistContext,
    compare_binding_tracklists,
    compare_track_album_context,
    compatible_tracks,
    load_cached_tracklist_context,
    mixed_release_evidence,
    private,
)
from music_brain.matching.uploads import APPLE_UPLOAD_STATUSES, YTM_UPLOAD_INVENTORY_ORIGIN
from music_brain.models import (
    PrimaryOverrides,
    ReviewConfidence,
    ReviewDecision,
    ReviewResearchIn,
    ReviewScope,
    ReviewSort,
)
from music_brain.playlist_ownership import not_adopted_sql, ytm_mirror_sql
from music_brain.secrets_store import SecretsStore
from music_brain.sync.catalog_disappearance import _hold_memory, account_market
from music_brain.sync.catalog_healing import (
    KINDS as HEAL_HOLD_KINDS,
)
from music_brain.sync.catalog_healing import (
    _account_generation,
    replace_dead_catalog_binding,
    replacement_compatible,
    replacement_requires_individual_bind,
    undo_replacement,
)
from music_brain.sync.catalog_lookup import _ytm_private
from music_brain.sync.known_ids import _facts as _catalog_facts
from music_brain.sync.snapshots import scoped_likes
from music_brain.sync.ytm_pages import _PUBLIC_VIDEO_TYPES

_ACTIVE_SECRETS: ContextVar[SecretsStore | None] = ContextVar("_ACTIVE_SECRETS", default=None)

CATALOG_HEAL_REASONS = frozenset({"catalog_relink", "catalog_replacement"})
_STATUSES = frozenset({"pending", "resolved", "skipped", "all"})
_MAX_LIMIT = 200
_UNSET = object()
_PROVIDER_NAMES = {"spotify": "Spotify", "apple": "Apple Music", "ytm": "YouTube Music"}

MERGE_UNDO_MESSAGE = "Merged reviews cannot be undone."
SLOT_FILLED_UNDO_MESSAGE = (
    "This review was resolved automatically when another track filled the same provider slot."
)
NOT_PENDING_MESSAGE = "This review is not pending."
NOT_UNDOABLE_MESSAGE = "This review is not resolved or skipped."
MISSING_TARGET_MESSAGE = "Choose a candidate track to merge."
MISSING_SOURCE_MESSAGE = "The source recording is no longer in the library."
OWNED_CATALOG_MESSAGE = "That catalog id already belongs to a different track."
ALREADY_CLAIMED_MESSAGE = "This review is no longer pending."
UNKNOWN_TARGET_MESSAGE = "That track is not an active recording in the library."
MISSING_BIND_MESSAGE = "Choose a catalog recording to bind."
RESEARCH_CHANGED = "This suggestion or its catalog ownership changed. Refresh the review."


class ReviewNotFound(Exception):
    """No review row with this id."""


def _apple_cloud_status(provider, raw):
    """Only a stored physical Apple binding attests to the origin of that copy."""
    if provider == "apple" and isinstance(raw, dict):
        status = raw.get("apple_cloud_status")
        if status in APPLE_UPLOAD_STATUSES:
            return status
    return None


def _binding_origin(provider, raw, owner_type):
    """Classify a stored copy. Sparse legacy uploads can lack any marker of their own."""
    data = raw if isinstance(raw, dict) else {}
    if _apple_cloud_status(provider, data):
        return "upload"
    if (kind := _payload_type(data, provider)) != "catalog":
        return kind
    parts = [part for part in (data, data.get("raw_metadata")) if isinstance(part, dict)]
    # Audits retain the normalized playback role instead of the raw videoType.
    if provider == "spotify" or any(
        part.get("origin") in ("catalog_lookup", "manual_review")
        or part.get("source_type") == "catalog" or part.get("source_kind") == "catalog"
        or part.get("media") in ("audio", "video")
        or (provider == "ytm" and (
            part.get("videoType") in _PUBLIC_VIDEO_TYPES
            or part.get("musicVideoType") in _PUBLIC_VIDEO_TYPES
        ))
        for part in parts
    ):
        return "catalog"
    return owner_type or "catalog"


def _owner_conflict(owner_type, provider, raw, origin):
    # An unsplit Apple file holds the entire owner. A legacy private YouTube
    # binding on a catalog owner is checked when selected, moved or displaced.
    return (owner_type == "catalog" and bool(_apple_cloud_status(provider, raw))
            or owner_type == "upload" and origin != "upload")


def _copy_origin(binding):
    return _binding_origin(
        binding["provider"], _object(binding["raw_json"]), binding["source_type"]
    )


def _public_bindings(conn, cid, storefront):
    bindings = []
    owner_type = _track_source_type(conn, cid)
    for row in _active_maps(conn, cid):
        raw = _object(row["raw_json"])
        data = dict(raw) if isinstance(raw, dict) else {}
        data.update(provider=row["provider"], catalog_id=row["catalog_id"], canonical_id=cid)
        track = _public_track(data, row["provider"], storefront)
        track["source_type"] = _binding_origin(row["provider"], raw, owner_type)
        if status := _apple_cloud_status(row["provider"], raw):
            track["apple_cloud_status"] = status
        bindings.append(dict(track, is_alias=row["id"] < 0))
    return sorted(bindings, key=lambda b: (b["is_alias"], b["provider"], b["catalog_id"]))


def _attach_bindings(track, bindings):
    track["bindings"] = bindings
    if track["provider"] == "apple" and track.get("source_type") != "local":
        for binding in bindings:
            if (binding["provider"] == "apple" and binding["catalog_id"] == track["catalog_id"]
                    and (status := binding.get("apple_cloud_status"))):
                track.update(source_type="upload", apple_cloud_status=status)


def _binding_conflict_reason(conn, cid, bindings):
    origins = {b["source_type"] for b in bindings}
    if "catalog" in origins and ("upload" in origins or _track_source_type(conn, cid) == "upload"):
        return (
            "This track mixes uploads and catalog recordings. Separating one service could "
            "mislabel a copy. A checked local correction is required."
        )
    if _has_origin_conflict(conn, cid):
        return (
            "Music Brain still treats this Apple upload as a catalog track. A checked local "
            "correction is needed to preserve the saved copies and playlist history."
        )
    return None


def _check_binding_conflict(conn, cid):
    bindings = _public_bindings(conn, cid, _storefront(conn))
    if reason := _binding_conflict_reason(conn, cid, bindings):
        raise ReviewConflict(reason)


def list_review_page(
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
    store: SecretsStore | None = None,
) -> dict[str, Any]:
    token = _ACTIVE_SECRETS.set(store or _secrets_for_db(db))
    try:
        return _list_review_page_impl(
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
        )
    finally:
        _ACTIVE_SECRETS.reset(token)


def _secrets_for_db(db: Database) -> SecretsStore:
    return SecretsStore(db.db_path.parent / "secrets")


def _secrets_for_conn(conn: sqlite3.Connection) -> SecretsStore | None:
    if (store := _ACTIVE_SECRETS.get()) is not None:
        return store
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row[2] if row and len(row) > 2 else ""
    return SecretsStore(Path(db_file).parent / "secrets") if db_file else None


def _list_review_page_impl(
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
) -> dict[str, Any]:
    if status not in _STATUSES:
        raise ValueError("Unknown review status.")
    counts_decision = {"bind_release": 0, "link_group": 0, "binding_conflict": 0}
    if decision != "all" and decision not in counts_decision:
        raise ValueError("Unknown review decision.")
    safe_limit = min(max(int(limit), 1), _MAX_LIMIT)
    safe_offset = max(int(offset), 0)
    reason_text = reason.strip() if isinstance(reason, str) else ""
    query = q.strip().lower()
    reviews = []
    counts_status: Counter[str] = Counter()
    counts_reason: Counter[str] = Counter()
    counts_confidence = {"high": 0, "medium": 0, "low": 0}
    with db.connect() as conn:
        # The queue and its impact/facet counts must describe the same snapshot.
        conn.execute("BEGIN")
        owners = None
        scoped = []
        release_ids = set()
        sql = "SELECT * FROM review_queue"
        conditions = ["research_json IS NOT NULL"] if with_research else []
        params = []
        if query:
            conditions.append(
                r"(lower(source_track_json) LIKE ? ESCAPE '\'"
                r" OR lower(candidates_json) LIKE ? ESCAPE '\'"
                r" OR lower(research_json) LIKE ? ESCAPE '\')"
            )
            params = [_like(query)] * 3
        if review_id is not None:
            conditions.append("review_id = ?")
            params.append(review_id)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        for row in conn.execute(sql, params):
            status_ok = status == "all" or row["status"] == status
            reason_ok = not reason_text or row["reason"] == reason_text
            if not status_ok and not reason_ok:
                continue
            if not status_ok and scope == confidence == decision == "all":
                # Only counted. Thousands of settled questions would take seconds to describe.
                counts_status[row["status"]] += 1
                continue
            if owners is None:
                # An empty queue or search needs no library-wide impact lookups.
                storefront = _storefront(conn)
                likes = scoped_likes(conn)
                playlists, paired = _playlist_memberships(conn)
                owners = defaultdict(list)
                for link in conn.execute(
                    "SELECT provider, catalog_id, canonical_id, status "
                    "FROM track_provider_bindings "
                    "WHERE catalog_id IS NOT NULL"
                ):
                    key = (link["provider"], link["catalog_id"])
                    owners[key].append((link["canonical_id"], link["status"]))
            review = _review_row(row, storefront)
            tracks = [review["source_track"], *review["candidates"]]
            ids = {review["canonical_id"]}
            for track in tracks:
                bindings = owners.get((track["provider"], track["catalog_id"]))
                if bindings:
                    ids.update(owner for owner, _ in bindings)
                else:
                    ids.add(track["canonical_id"])
            in_likes = not ids.isdisjoint(likes)
            in_scope = in_likes or not ids.isdisjoint(paired)
            if (scope == "likes_only" and not in_likes) or (
                scope == "likes_and_paired" and not in_scope
            ):
                continue
            # Only project public copies, after computing scope from the stored evidence.
            suggested = _research_candidate(row)
            extra = (
                [_public_track(suggested, row["target_provider"], storefront)] if suggested else []
            )
            candidates = review["candidates"]
            if review["resolution_action"] not in ("merge", "slot_filled", "link_alias"):
                _project_candidate_owners(row, candidates, owners)
            _project_candidate_owners(row, extra, owners)
            release_ids.add(row["canonical_id"])
            release_ids.update(t["canonical_id"] for t in candidates + extra)
            scoped.append((row, review, extra, ids, in_likes, in_scope))

        releases = _ReleaseIndex.load(conn, release_ids, (
            track for row, *_ in scoped for track in _review_payloads(row)
        ))
        for row, review, extra, ids, in_likes, in_scope in scoped:
            status_ok = status == "all" or row["status"] == status
            reason_ok = not reason_text or row["reason"] == reason_text
            source_type = releases.source_origin(row)
            review["source_track"]["source_type"] = source_type
            candidates = review["candidates"] + extra
            for candidate in candidates:
                _describe_candidate(conn, row, candidate, source_type, releases=releases)
            kind = _decision_kind(
                review,
                _effective_decision_candidates(review, extra, row["target_provider"]),
                releases=releases,
            )
            review["decision_kind"] = kind
            tier = review["confidence_tier"]
            confidence_ok = confidence == "all" or tier == confidence
            # Each facet ignores only its own selection, before pagination.
            if status_ok and reason_ok and confidence_ok:
                counts_decision[kind] += 1
            if decision != "all" and kind != decision:
                continue
            if status_ok and reason_ok:
                counts_confidence[tier] += 1
            if reason_ok and confidence_ok:
                counts_status[row["status"]] += 1
            if status_ok and confidence_ok:
                counts_reason[row["reason"]] += 1
            if status_ok and reason_ok and confidence_ok:
                names = {name for cid in ids for name in playlists.get(cid, ())}
                review.update(
                    in_likes=in_likes,
                    in_sync_scope=in_scope,
                    affected_playlists=sorted(names, key=lambda n: (n.casefold(), n))[:5],
                )
                review["_row"] = row
                reviews.append(review)
        # Establish the tie-break first. Python's stable sort preserves it within a bucket.
        reviews.sort(key=lambda r: (r["created_at"], r["review_id"]))
        if sort == "confidence_desc":
            reviews.sort(key=lambda r: r["confidence_score"], reverse=True)
        elif sort == "reason":
            reviews.sort(key=lambda r: r["reason"])
        page = reviews[safe_offset : safe_offset + safe_limit]
        pending_index = (
            _PendingSlotIndex.from_conn(conn)
            if any(r["_row"]["status"] == "pending" for r in page)
            else None
        )
        preview = _ReviewPage(conn, page, owners, releases) if page else None
        bindings_by_id = {}
        hydrate = []
        for review in page:
            row = review.pop("_row")
            for candidate in review["candidates"]:
                target = candidate.get("canonical_id")
                if row["status"] != "pending":
                    continue
                if target and target != row["canonical_id"]:
                    _preview_aliases(
                        preview, row, candidate, target, pending_index=pending_index
                    )
                elif not target:
                    _preview_remote(preview, row, candidate, pending_index=pending_index)
                _preview_manual(
                    preview, row, candidate, releases=releases, pending_index=pending_index
                )
            if isinstance(research := _object(row["research_json"]), dict):
                review["research"] = _research_view(
                    preview,
                    row,
                    research,
                    storefront,
                    releases=releases,
                    pending_index=pending_index,
                )
            review["choice_revision"] = _choice_revision(
                preview, row, review.get("research"), owners=owners, releases=releases
            )
            source_id = review["canonical_id"]
            hydrate.extend([(source_id, review), (source_id, review["source_track"])])
            suggested = (review.get("research") or {}).get("candidate")
            if suggested and suggested.get("canonical_id"):
                hydrate.append((suggested.get("canonical_id"), suggested))
            hydrate.extend((t["canonical_id"], t) for t in review["candidates"])
            review.update(source_in_likes=source_id in likes,
                          source_playlists=sorted(playlists.get(source_id, ())))
            for track in [review["source_track"], *review["candidates"]]:
                cid = source_id if track is review["source_track"] else track["canonical_id"]
                if not cid:
                    continue
                if cid not in bindings_by_id:
                    bindings_by_id[cid] = _public_bindings(preview, cid, storefront)
                _attach_bindings(track, bindings_by_id[cid])
                if track is not review["source_track"]:
                    track.update(in_likes=cid in likes, playlists=sorted(playlists.get(cid, ())))
                elif row["reason"] == "binding_conflict" and row["status"] == "pending":
                    if blocked := _binding_conflict_reason(preview, cid, track["bindings"]):
                        review["binding_conflict_reason"] = blocked
        groups = hydrate_recording_groups(conn, {cid for cid, _ in hydrate if cid})
        for cid, track in hydrate:
            group = groups.get(cid)
            track.update(
                recording_group=group, provider_fallbacks=group["fallbacks"] if group else {}
            )
    return {
        "total": len(reviews),
        "limit": safe_limit,
        "offset": safe_offset,
        "counts_by_decision": counts_decision,
        "counts_by_status": counts_status,
        "counts_by_reason": counts_reason,
        "counts_by_confidence": counts_confidence,
        "reviews": page,
    }


def _same_candidate(left, right, provider):
    key = _identity(left, provider)
    return key is not None and key == _identity(right, provider)


def _effective_decision_candidates(review, extra, provider):
    if not extra:
        return review["candidates"]
    suggestion = extra[0]
    return [c for c in review["candidates"] if not _same_candidate(c, suggestion, provider)] + extra


def _providers_overlap(source_cid, track, target_provider, releases) -> bool:
    if releases is None or not source_cid:
        return False
    source_providers = releases.active_providers.get(source_cid, set())
    if not source_providers:
        return False
    target_cid = track.get("canonical_id")
    if target_cid:
        return bool(source_providers & releases.active_providers.get(target_cid, set()))
    provider = track.get("provider") or target_provider
    return bool(provider and (not isinstance(provider, str) or provider in source_providers))


def _decision_kind(review, candidates, *, releases=None) -> ReviewDecision:
    action = review["resolution_action"]
    if review["reason"] == "binding_conflict" or action in ("confirm_bindings", "split_provider"):
        return "binding_conflict"
    if action == "link_alias":
        return "link_group"
    if action in ("merge", "auto_heal", "slot_filled"):
        return "bind_release"
    if any(
        not track["requires_alias_link"]
        and not (review["reason"] in CATALOG_HEAL_REASONS and track.get("comparison_reason"))
        and "local" not in (review["source_track"]["source_type"], track["source_type"])
        and track["canonical_id"] != review["canonical_id"]
        and (review["reason"] in CATALOG_HEAL_REASONS or not _providers_overlap(
            review["canonical_id"], track, review["target_provider"], releases
        ))
        for track in candidates
    ):
        return "bind_release"
    if review["status"] == "pending" and any(t.get("mixed_release") for t in candidates):
        return "binding_conflict"
    return "link_group"


def _project_candidate_owners(
    row: sqlite3.Row,
    candidates: list[dict[str, Any]],
    owners: dict[tuple[str, str], list[tuple[str, str]]],
) -> None:
    """Update selection targets after the stored candidates have contributed to scope and counts."""
    for track in candidates:
        if not isinstance(track.get("canonical_id"), str):
            track["canonical_id"] = None
        key = _identity(track, row["target_provider"])
        if key is None:
            continue
        bindings = owners.get(key, ())
        track["canonical_id"] = None
        if not bindings and row["reason"] in PAIR_AUDIT_REASONS:
            track["comparison_reason"] = "This recording no longer has a library owner."
        if len(bindings) == 1:
            current_owner, state = bindings[0]
            if state == "active":
                track["canonical_id"] = current_owner
            elif current_owner != row["canonical_id"]:
                track["comparison_reason"] = (
                    "Another library track holds an inactive link to this recording."
                )
        elif bindings:
            track["comparison_reason"] = "Multiple library tracks claim this recording."


def _playlist_memberships(conn: sqlite3.Connection) -> tuple[dict[str, set[str]], set[str]]:
    names: dict[str, set[str]] = defaultdict(set)
    paired = set()
    for row in conn.execute(
        f"""
        WITH paired AS (
            SELECT playlist_id FROM playlist_provider_map
            GROUP BY playlist_id HAVING COUNT(DISTINCT provider) >= 2
        )
        SELECT DISTINCT i.canonical_id, p.name, paired.playlist_id IS NOT NULL AS is_paired
        FROM playlist_items i JOIN playlists p USING (playlist_id)
        LEFT JOIN paired USING (playlist_id)
        WHERE p.deleted_at IS NULL AND i.deleted_at IS NULL AND {not_adopted_sql("p.playlist_id")}
          AND (p.sync_mode = 'two_way' OR (
              p.sync_mode = 'from_ytm' AND {ytm_mirror_sql("p.playlist_id")}
              AND json_extract(i.provider_item_meta_json, '$.local_to') IS NULL
              AND EXISTS (SELECT 1 FROM playlist_item_provider_map m
                          WHERE m.playlist_item_id = i.id AND m.provider = 'ytm')
          ))
        """
    ):
        names[row["canonical_id"]].add(row["name"])
        if row["is_paired"]:
            paired.add(row["canonical_id"])
    for cid, name in conn.execute(
        "SELECT song.key, p.name FROM playlist_sync_state s JOIN playlists p USING (playlist_id), "
        "json_each(s.desired_json) song WHERE p.deleted_at IS NULL"
    ):
        names[cid].add(name)
        paired.add(cid)
    return names, paired


def put_review_research(
    db: Database,
    review_id: str,
    body: ReviewResearchIn,
    *,
    store: SecretsStore | None = None,
) -> dict[str, Any]:
    token = _ACTIVE_SECRETS.set(store or _secrets_for_db(db))
    try:
        return _put_review_research_impl(db, review_id, body)
    finally:
        _ACTIVE_SECRETS.reset(token)


def _put_review_research_impl(
    db: Database, review_id: str, body: ReviewResearchIn
) -> dict[str, Any]:
    with db.transaction(immediate=True) as conn:
        row = _lock_review(conn, review_id)
        if row["status"] != "pending":
            raise ReviewConflict(NOT_PENDING_MESSAGE)
        if body.candidate and (
            body.candidate.provider != row["target_provider"]
            or row["reason"] == "binding_conflict"
            or (body.candidate.provider == row["source_provider"]
                and row["reason"] not in PAIR_AUDIT_REASONS | CATALOG_HEAL_REASONS)
        ):
            raise ReviewRejected("Choose a catalog recording on this review's target provider.")
        research = body.model_dump(mode="json")
        encoded = json.dumps(research, sort_keys=True, ensure_ascii=False)
        if encoded != row["research_json"]:
            conn.execute(
                "UPDATE review_queue SET research_json = ? WHERE review_id = ?",
                (encoded, review_id),
            )
            # Preview the same evidence that resolution will read in its transaction.
            row = _lock_review(conn, review_id)
        storefront = _storefront(conn)
        view = _research_view(conn, row, research, storefront)
        suggestion = view.get("candidate")
        if suggestion and (cid := suggestion.get("canonical_id")):
            group = hydrate_recording_groups(conn, [cid]).get(cid)
            suggestion.update(
                recording_group=group, provider_fallbacks=group["fallbacks"] if group else {}
            )
        return {"review_id": review_id, "status": row["status"], "research": view}


def _release_payload(data, fallback, catalog=None):
    """Legacy review payloads sometimes rely on the provider on the queue row."""
    data = data if isinstance(data, dict) else {}
    key = (fallback, catalog) if catalog is not None else _identity(data, fallback)
    provider, catalog = key or (fallback, None)
    result = dict(data, provider=provider, catalog_id=catalog)
    if data.get("provider", provider) != provider or data.get("catalog_id", catalog) != catalog:
        result["_identity_conflict"] = True
    return result


def _review_payloads(row):
    """Include every appearance of an ID, even when another copy omits its cache keys."""
    yield _release_payload(_object(row["source_track_json"]), row["source_provider"])
    for choice in _candidates(row["candidates_json"]):
        yield _release_payload(choice, row["target_provider"])
    if suggestion := _research_candidate(row):
        yield _release_payload(suggestion, row["target_provider"])


@dataclass
class _ReleaseIndex:
    types: dict[str, str]
    albums: dict[str, set[str]]
    inactive: dict[tuple[str, str, str], set[str]]
    active_providers: dict[str, set[str]]

    recordings: dict[str, list[dict]] = field(default_factory=lambda: defaultdict(list))
    inactive_recordings: dict[tuple[str, str, str], list[dict]] = field(
        default_factory=lambda: defaultdict(list)
    )
    codes: dict[str, str | None] = field(default_factory=dict)
    display: dict[str, dict] = field(default_factory=dict)
    covers: dict = field(default_factory=dict)
    tracklists: TracklistContext = field(default_factory=TracklistContext)
    bind_anchors: dict = field(default_factory=dict)
    linked: set[str] = field(default_factory=set)
    origin_conflicts: set[str] = field(default_factory=set)
    origins: dict[tuple[str, str, str], str] = field(default_factory=dict)

    def copy_origin(self, cid, item, provider):
        data = item if isinstance(item, dict) else {}
        if not cid:
            return _payload_type(data, data.get("provider") or provider)
        owner = self.types.get(cid, "catalog")
        key = _identity(data, provider)
        return self.origins.get((cid, *key), owner) if key and owner != "local" else owner

    def source_origin(self, row):
        return self.copy_origin(
            row["canonical_id"], _object(row["source_track_json"]), row["source_provider"]
        )

    def individual_replacement(self, row):
        # The queued payload describes the disappearance. The split veto lives
        # on the current binding and can change after the card was queued.
        source = _release_payload(_object(row["source_track_json"]), row["source_provider"])
        return any(
            track["provider"] == source["provider"] and track["catalog_id"] == source["catalog_id"]
            and replacement_requires_individual_bind(track)
            for track in self.recordings.get(row["canonical_id"], ())
        )

    def compare(self, row, candidate, *, source_row=None):
        cid, target = row["canonical_id"], candidate.get("canonical_id")
        source_dict = _release_payload(_object(row["source_track_json"]), row["source_provider"])
        candidate = _release_payload(candidate, row["target_provider"])
        source_extra: list[dict] = []
        if source_row is not None and source_row["status"] != "active":
            if isinstance(data := _object(source_row["raw_json"]), dict):
                source_extra.append(_release_payload(
                    data, source_row["provider"], source_row["catalog_id"]
                ))
        elif source_key := _identity(source_dict, row["source_provider"]):
            source_extra.extend(self.inactive_recordings.get((cid, *source_key), ()))
        left_current = [*self.recordings.get(cid, ()), *source_extra]
        left = [source_dict, *left_current]
        target_current = self.recordings.get(target, ()) if target else ()
        right = [candidate, *target_current]
        left_art = [
            url for t in left_current if (url := sanitize_artwork_url(t.get("artwork_url")))
        ] or [source_dict.get("artwork_url")]
        if row["reason"] in CATALOG_HEAL_REASONS:
            left_art.append(source_dict.get("artwork_url"))
        right_art = [
            url for t in target_current if (url := sanitize_artwork_url(t.get("artwork_url")))
        ] or [candidate.get("artwork_url")]
        verdict, similarity = compare_artwork_urls(left_art, right_art, self.covers)
        no_cover_conflict = all(
            compare_artwork_urls([la], [ra], self.covers)[0] != "different"
            for la in left_art
            for ra in right_art
        )
        catalog = (
            self.types.get(cid) == self.types.get(target, "catalog") == "catalog"
            and self.origin_conflicts.isdisjoint((cid, target))
            and self.copy_origin(cid, source_dict, row["source_provider"]) == "catalog"
            and self.copy_origin(target, candidate, row["target_provider"]) == "catalog"
        )
        comparison = (
            compare_binding_tracklists(left, right, self.tracklists) if catalog else UNKNOWN
        )
        codes = self.codes.get(cid), self.codes.get(target)
        can_confirm = (
            verdict == "same"
            and no_cover_conflict
            and candidate.get("playable") is not False
            and catalog
            and comparison.verdict != "different"
        )
        confirmed = (
            can_confirm and cid not in self.linked
            and (compatible_tracks(left, right, *codes)
                 if comparison.verdict == "same" else _compatible_recordings(left, right, *codes))
        )
        # Filling a vacant provider slot leaves the source release and its group
        # intact. Never use this evidence to merge owners or replace an existing ID.
        if (
            can_confirm and not confirmed and target is None
            and row["reason"] not in AUDIT_REASONS | CATALOG_HEAL_REASONS
            and candidate["provider"] == row["target_provider"]
            and candidate["provider"] not in self.active_providers.get(cid, ())
            and comparison.reason in {"matching_tracklist", "insufficient_overlap"}
            and aligned_review_recording(left, candidate, self.tracklists, codes[0])
        ):
            confirmed = True
            comparison = replace(comparison, reason="aligned_recording")
        # A manual exception cannot promote an owned candidate, imply a cover
        # match, or restrict a bind already supported by ordinary evidence.
        individual_only = (
            catalog and not confirmed and target is None and no_cover_conflict
            and candidate["provider"] == row["target_provider"]
            and candidate["provider"] not in self.active_providers.get(cid, ())
            and row["reason"] in {"album", "album_mismatch", "multiple_candidates"}
            and _individual_album_bind(
                self, row, left, candidate, comparison.reason, cover_same=verdict == "same"
            )
        )
        return verdict, similarity, confirmed, comparison, individual_only

    @classmethod
    def for_review(cls, conn, row, ids, choices):
        candidates = [_release_payload(c, row["target_provider"]) for c in choices]
        return cls.load(conn, ids, [*_review_payloads(row), *candidates])

    @classmethod
    def load(cls, conn, ids, tracks=()):
        index = cls({}, defaultdict(set), defaultdict(set), defaultdict(set))
        if not ids:
            return index
        params = (json.dumps(list(ids)),)
        index.linked = {r[0] for r in conn.execute(
            "SELECT canonical_id FROM recording_group_members "
            "WHERE canonical_id IN (SELECT value FROM json_each(?))", params
        )}
        for track in conn.execute("""
            SELECT canonical_id, source_type, display_album AS album, isrc, display_title AS title,
                   display_artist AS artist, duration_ms, artwork_url,
                   local_file_path IS NOT NULL AS has_local_file FROM tracks
            WHERE canonical_id IN (SELECT value FROM json_each(?))
        """, params):
            cid, album = track["canonical_id"], track["album"]
            index.display[cid] = dict(track)
            index.types[cid] = track["source_type"] or "catalog"
            index.codes[cid] = normalize_isrc(track["isrc"])
            if album and album.strip():
                index.albums[cid].add(album)
        for cid, provider, catalog, status, raw in conn.execute("""
            SELECT canonical_id, provider, catalog_id, status, raw_json
            FROM track_provider_bindings WHERE catalog_id != ''
            AND canonical_id IN (SELECT value FROM json_each(?))
        """, params):
            data = _release_payload(_object(raw), provider, catalog)
            owner_type = index.types.get(cid, "catalog")
            origin = _binding_origin(provider, data, owner_type)
            index.origins[cid, provider, catalog] = origin
            if status == "active":
                index.active_providers[cid].add(provider)
                if _owner_conflict(owner_type, provider, data, origin):
                    index.origin_conflicts.add(cid)
                index.recordings[cid].append(data)
            else:
                index.inactive_recordings[cid, provider, catalog].append(data)
            album = data.get("album") if isinstance(data, dict) else None
            if isinstance(album, str) and album.strip():
                if status == "active":
                    index.albums[cid].add(album)
                else:
                    index.inactive[cid, provider, catalog].add(album)
        tracks = [t for t in tracks if isinstance(t, dict)]
        tracks.extend(t for group in index.recordings.values() for t in group)
        tracks.extend(t for group in index.inactive_recordings.values() for t in group)
        urls, nested_albums = [], []
        for t in tracks:
            for data in _bind_claims(t):
                if isinstance(data, dict):
                    urls.append(data.get("artwork_url"))
                    # A null outer field can mask a legacy album ID in album_fields.
                    if data is not t and (aid := data.get("album_id")):
                        nested_albums.append(dict(provider=t.get("provider"), album_id=aid))
        index.tracklists = load_cached_tracklist_context(conn, [*tracks, *nested_albums])
        urls.extend(t["artwork_url"] for t in index.display.values())
        index.covers = load_cached_fingerprints(conn, urls)
        return index


def _bind_claims(item):
    for data in (item, item.get("raw_metadata"), item.get("attributes")):
        if data is not None:
            yield data


def _cached_bind_anchor(album, catalog):
    """A complete cached release must identify one unambiguous slot by ID alone."""
    ids, slots, other_codes = set(), set(), set()
    anchor = None
    for i, track in enumerate(album.tracks, 1):
        disc = 1 if track.disc_number is None else positive(track.disc_number)
        number = i if track.track_number is None else positive(track.track_number)
        if (
            not isinstance(track.catalog_id, str) or not track.catalog_id.strip()
            or track.catalog_id in ids or not disc or not number or number > album.track_count
            or (disc, number) in slots
        ):
            return None, set()
        ids.add(track.catalog_id)
        slots.add((disc, number))
        if track.catalog_id == catalog:
            anchor = dict(
                title=track.title, duration_ms=track.duration_ms, isrc=track.isrc,
                disc_number=disc, track_number=number, total_tracks=album.track_count,
                album_type=album.album_type,
            )
        elif code := normalize_isrc(track.isrc):
            other_codes.add(code)
    return anchor, other_codes


def _consistent_bind_metadata(sides, releases, *, cached_names):
    """Validate raw claims and collect the release names for the surname check."""
    ratings, codes, covers, clocks = set(), set(), set(), set()
    claims = []
    album_ids, titles = {}, {}
    items = ((item, reference.title) for reference, side in sides for item in side)
    for item, title in items:
        key = item.get("provider"), item.get("catalog_id")
        if key != (None, None):
            if not provider_url(*key) or item.get("_identity_conflict"):
                return False
            if key not in titles and (ref := releases.tracklists.refs.get(key)):
                claims.append(vars(ref))
                if ref.album_id:
                    album_ids[key] = ref.album_id
            titles[key] = title
        for data in _bind_claims(item):
            if (
                not isinstance(data, dict)
                or data.get("provider", key[0]) != key[0]
                or data.get("catalog_id", key[1]) != key[1]
                or data.get("videoId", key[1]) != key[1]
                or data.get("source_type") not in (None, "catalog")
                or any(data.get(k) is not None and data[k] is not True
                       for k in ("playable", "isAvailable"))
                or any(data.get(k) is not None and data[k] is not False
                       for k in ("rating_conflict", "removal_unverified", "isPrivate"))
                or data.get("local_file_path") or private(data)
                or "FEmusic_library_privately_owned_" in str(data.get("artists"))
                or any(data.get(k) not in (None, "MUSIC_VIDEO_TYPE_ATV")
                       for k in ("videoType", "musicVideoType"))
                or any(data.get(k) is not None and not isinstance(data[k], str)
                       for k in ("artist", "artistName", "title", "name", "album", "albumName",
                                 "album_type"))
            ):
                return False
            for name in ("explicit", "isExplicit"):
                if (flag := data.get(name)) is not None:
                    if type(flag) is not bool:
                        return False
                    ratings.add(flag)
            for name in ("content_rating", "contentRating"):
                if (rating := data.get(name)) is not None:
                    if not isinstance(rating, str) or rating.strip().lower() not in (
                        "clean", "cleaned", "explicit"
                    ):
                        return False
                    ratings.add(rating.strip().lower() == "explicit")
            if data.get("artwork_url") is not None:
                if not (url := sanitize_artwork_url(data["artwork_url"])):
                    return False
                covers.add(url)
            if (album_id := data.get("album_id")) is not None:
                if not valid_album_id(key[0], album_id):
                    return False
                if album_ids.setdefault(key, album_id.strip()) != album_id.strip():
                    return False
            claims.append(data)
    # Pairwise comparison reports missing_tracklist when only one side is cached.
    # Check that side independently, once per ID regardless of how many copies name it.
    other_codes = set()
    for key, album_id in album_ids.items():
        if album := releases.tracklists.albums.get((key[0], album_id)):
            if album.album_name:
                cached_names.append(album.album_name)
            lookup = (*key, album_id)
            if lookup not in releases.bind_anchors:
                releases.bind_anchors[lookup] = _cached_bind_anchor(album, key[1])
            anchor, neighbors = releases.bind_anchors[lookup]
            if not anchor or normalize_text(anchor["title"]) != normalize_text(titles[key]):
                return False
            other_codes.update(neighbors)
            claims.append(anchor)
    for data in claims:
        for name in ("duration_ms", "durationInMillis"):
            if (ms := data.get(name)) is not None:
                if not positive(ms):
                    return False
                clocks.add(ms)
        if data.get("isrc") is not None:
            if not (code := normalize_isrc(data["isrc"])):
                return False
            codes.add(code)
    if len(ratings) > 1 or len(codes) > 1 or codes & other_codes:
        return False
    if not clocks or max(clocks) - min(clocks) > 1000:
        return False
    for names in (("disc_number", "discNumber"), ("track_number", "trackNumber"),
                  ("total_tracks", "trackCount")):
        values = {positive(p[k]) for p in claims for k in names if p.get(k) is not None}
        if None in values or len(values) > 1:
            return False
    if len({p["album_type"] for p in claims if p.get("album_type")}) > 1:
        return False
    return all(compare_artwork_urls([x], [y], releases.covers)[0] != "different"
               for x, y in combinations(covers, 2))


def _individual_album_bind(releases, row, left, candidate, reason, *, cover_same):
    source = left[0]
    cid, key = row["canonical_id"], _identity(candidate, row["target_provider"])
    surname = (
        candidate["provider"] == "ytm"
        and reason in {"missing_tracklist", "matching_tracklist"}
        and any(":" in str(t.get("album") or "") for t in (source, candidate))
    )
    aligned = (
        {source["provider"], candidate["provider"]} == {"apple", "ytm"}
        and reason in {"matching_tracklist", "insufficient_overlap"}
    )
    if (
        not (surname or aligned) or not key or not source.get("catalog_id")
        or source["provider"] != row["source_provider"] or source["provider"] == key[0]
    ):
        return False
    a, b = stored_recording(source), stored_recording(candidate)
    if not (distinct_albums(a.album, b.album) and all(
        normalize_text(t.artist) and normalize_text(t.title) and positive(t.duration_ms)
        for t in (a, b)
    )):
        return False
    # Use the queued and current recordings, including aliases. A research
    # annotation must not conceal contrary evidence for this same catalog ID.
    right = [candidate]
    right.extend(t for t in _review_payloads(row) if _identity(t, row["target_provider"]) == key)
    right.extend(releases.inactive_recordings.get((cid, *key), ()))
    display = releases.display[cid]
    sides = ((a, [*left, display]), (b, right))
    cached_names = []
    if not _consistent_bind_metadata(sides, releases, cached_names=cached_names):
        return False
    # Compare every album reference, even if the selected copy omitted its ID.
    for x, y in combinations([*left, *right], 2):
        comparison = compare_track_album_context(x, y, releases.tracklists)
        if comparison.verdict == "different" or comparison.reason == "unresolved_anchor":
            return False
        if comparison.reason not in {"missing_tracklist", "matching_tracklist"}:
            surname = False
    artists = []
    for reference, side in sides:
        for data in (claim for item in side for claim in _bind_claims(item)):
            if any(data.get(k) and normalize_text(data[k]) != normalize_text(reference.album)
                   for k in ("album", "albumName")) or any(
                data.get(k) and data[k].strip().casefold() != reference.title.strip().casefold()
                for k in ("title", "name")
            ):
                return False
            for name in ("artist", "artistName"):
                if artist := data.get(name):
                    artists.append(artist)
                    if normalize_text(artist) != normalize_text(reference.artist):
                        aligned = False
    code = releases.codes.get(cid)
    if aligned and individual_album_alignment(
        left, right, releases.tracklists, code, cover_same=cover_same
    ):
        return True
    if not (
        surname and a.title.strip().casefold() == b.title.strip().casefold()
        and repeated_surname_album(a.album, b.album, artists)
    ):
        return False
    # The album cache can use either spelling of the repeated composer.
    # Other alignment proofs above validate their own release labels.
    for name in cached_names:
        if not isinstance(name, str) or not any(
            normalize_text(name) == normalize_text(label) and album_versions_compatible(name, label)
            for label in (a.album, b.album)
        ):
            return False
    # Only the order of already verified credits may differ. Retain the normal
    # checks for title, version, ratings, private recordings and all known ISRCs.
    def ordered(bindings):
        return [dict(t, artist=a.artist) if t.get("artist") else t for t in bindings]

    return compatible_tracks(ordered([*left, display]), ordered(right), code)


def _compatible_recordings(left, right, source_code, target_code):
    def codes(tracks, canonical):
        return {canonical, *(normalize_isrc(t.get("isrc")) for t in tracks)} - {None}

    source = codes(left, source_code)
    if len(source) != 1 or source != codes(right, target_code):
        return False
    recordings = []
    for item in (*left, *right):
        if _payload_type(item) != "catalog":
            return False
        recordings.append(stored_recording(item))
    return all(
        not recording_conflict(a, b, same_isrc=True)
        and (not a.album or not b.album or album_versions_compatible(a.album, b.album))
        for a, b in combinations(recordings, 2)
    )


def _payload_type(item, provider=None):
    """Private evidence vetoes catalog treatment, even after a public lookup."""
    provider = provider or item.get("provider")
    raw = item.get("raw_metadata")
    kind = item.get("source_type") or (isinstance(raw, dict) and raw.get("source_type"))
    if kind in ("local", "upload"):
        return kind
    parts = (item, raw) if isinstance(raw, dict) else (item,)
    if provider == "apple" and any(
        part.get("apple_library_only") is True or part.get("source_type") == "purchase"
        or part.get("source_kind") in ("upload", "purchase")
        for part in parts
    ):
        return "upload"
    if provider == "ytm" and (_ytm_private(item) or any(
        part.get("origin") == YTM_UPLOAD_INVENTORY_ORIGIN or part.get("source_kind") == "upload"
        for part in parts
    )):
        return "upload"
    return "upload" if private(item) else "catalog"


def _catalog_choice_block(row, key):
    """A research annotation cannot erase a veto on the same provider recording."""
    choices = _candidates(row["candidates_json"])
    if suggestion := _research_candidate(row):
        choices.append(suggestion)
    for item in choices:
        if _identity(item, row["target_provider"]) != key:
            continue
        if _payload_type(item, key[0] if key else row["target_provider"]) != "catalog":
            return "Only streaming catalog recordings can be selected here."
        raw = item.get("raw_metadata")
        if item.get("playable") is False or (
            isinstance(raw, dict) and raw.get("playable") is False
        ):
            return "This recording is unavailable."
    return None


def _release_albums(conn, canonical, extra_rows=(), *, releases=None):
    albums = set()
    active = () if releases is not None else _active_maps(conn, canonical)
    for binding in (*active, *extra_rows):
        data = _object(binding["raw_json"])
        if isinstance(data, dict) and isinstance(album := data.get("album"), str) and album.strip():
            albums.add(album)
    if releases is not None:
        return albums | releases.albums.get(canonical, set())
    if isinstance(conn, _ReviewPage):
        if canonical in conn.tracks and (album := conn.tracks[canonical][1]):
            albums.add(album)
        return albums
    display = conn.execute(
        "SELECT display_album FROM tracks WHERE canonical_id=?", (canonical,)
    ).fetchone()
    if display and display[0].strip():
        albums.add(display[0])
    return albums


def _source_release_albums(conn, row, source_row=None, *, releases=None):
    canonical = (source_row or row)["canonical_id"]
    if not canonical:
        return set()
    extra_rows = []
    extra_albums = set()
    if source_row is not None and "raw_json" in set(source_row.keys()):
        extra_rows.append(source_row)
    row_keys = set(row.keys())
    if "raw_json" in row_keys:
        extra_rows.append(row)
    if "source_track_json" in row_keys:
        source_payload = _object(row["source_track_json"])
        if isinstance(source_payload, dict):
            if isinstance(album := source_payload.get("album"), str) and album.strip():
                extra_albums.add(album)
            if source_row is None:
                key = _identity(source_payload, row["source_provider"])
                if key is not None and releases is not None:
                    extra_albums.update(releases.inactive.get((canonical, *key), ()))
                elif key is not None:
                    for binding in _lookup_provider_catalog_rows(conn, *key):
                        if binding["canonical_id"] == canonical:
                            extra_rows.append(binding)
    return _release_albums(conn, canonical, extra_rows=extra_rows, releases=releases) | extra_albums


def _release_album_match(conn, row, candidate, *, source_row=None, releases=None):
    # An owned candidate represents the entire current track, even if the review
    # payload is stale. An unowned selection has only its catalog metadata.
    target = candidate.get("canonical_id")
    if target == (source_row or row)["canonical_id"]:
        return "same"
    if target:
        albums = _release_albums(conn, target, releases=releases)
    else:
        album = candidate.get("album")
        albums = {album} if isinstance(album, str) and album.strip() else set()
    source_albums = _source_release_albums(conn, row, source_row=source_row, releases=releases)
    if not source_albums or not albums:
        return "unknown"
    if any(distinct_albums(left, right) for left in source_albums for right in albums):
        return "different"
    return "same"


def _release_requirement(conn, row, candidate, *, source_row):
    releases = _ReleaseIndex.for_review(
        conn, row, {row["canonical_id"], candidate.get("canonical_id")}, [candidate]
    )
    _, _, _, comparison, individual_only = releases.compare(row, candidate, source_row=source_row)
    if comparison.verdict == "different":
        return "different"
    if individual_only:
        return "individual"
    return _release_album_match(
        conn, row, candidate, source_row=source_row, releases=releases
    )


def _track_source_type(conn, cid):
    if isinstance(conn, _ReviewPage):
        return (conn.tracks[cid][2] if cid in conn.tracks else None) or "catalog"
    if cid:
        track = conn.execute(
            "SELECT source_type FROM tracks WHERE canonical_id=?", (cid,)
        ).fetchone()
        if track and track[0]:
            return track[0]
    return "catalog"


def _describe_candidate(conn, row, candidate, source_type, *, releases=None):
    cid = candidate.get("canonical_id")
    if releases is None:
        releases = _ReleaseIndex.for_review(conn, row, {row["canonical_id"], cid}, [candidate])
    kind = releases.copy_origin(cid, candidate, row["target_provider"])
    unsplit = (
        not releases.origin_conflicts.isdisjoint((row["canonical_id"], cid))
        or releases.types.get(row["canonical_id"], "catalog") != source_type
        or (cid is not None and releases.types.get(cid, "catalog") != kind)
    )
    blocked = None if cid else _catalog_choice_block(
        row, _identity(candidate, row["target_provider"])
    )
    if blocked:
        candidate["comparison_reason"] = blocked
    verdict, similarity, confirmed, comparison, individual_only = releases.compare(row, candidate)
    album_match = "same" if individual_only else _release_album_match(
        conn, row, candidate, releases=releases
    )
    if comparison.reason == "track_count_mismatch" and source_type == kind == "catalog":
        source = _release_payload(_object(row["source_track_json"]), row["source_provider"])
        current = [
            *releases.recordings.get(row["canonical_id"], ()), *releases.recordings.get(cid, ())
        ]
        if evidence := mixed_release_evidence(source, candidate, current, releases.tracklists):
            candidate["mixed_release"] = evidence
    distinct = album_match == "different" or comparison.verdict == "different"
    candidate.update(
        source_type=kind,
        album_match=album_match,
        distinct_album=album_match == "different",
        tracklist_verdict=comparison.verdict,
        tracklist_overlap=comparison.overlap,
        **({"ordered_durations_match": True} if comparison.reason == "aligned_recording" else {}),
        source_track_count=comparison.left_count,
        candidate_track_count=comparison.right_count,
        artwork_match=verdict,
        artwork_similarity=similarity,
        cover_confirmed_release=confirmed and not blocked,
        **({"individual_bind_only": True} if individual_only else {}),
        requires_alias_link=unsplit or bool(blocked) or kind != source_type or (distinct and (
            not confirmed or _providers_overlap(row["canonical_id"], candidate,
                                                 row["target_provider"], releases)
        )),
    )
    if row["reason"] in CATALOG_HEAL_REASONS:
        if not cid and releases.individual_replacement(row):
            candidate["individual_bind_only"] = True
        candidate["requires_alias_link"] = bool(cid or (distinct and not confirmed))
        if unsplit or source_type != "catalog" or kind != "catalog":
            candidate["requires_alias_link"] = True
            candidate["comparison_reason"] = "Replacement requires streaming catalog tracks."
    if cid and cid != row["canonical_id"] and row["canonical_id"] in releases.linked:
        candidate["requires_alias_link"] = True
    if "local" in (source_type, kind):
        candidate["comparison_reason"] = "Local files cannot be merged or linked."


class _ReviewPage:
    """Read-only inputs to the same guards used at resolution, batched for the visible page."""

    def __init__(self, conn, page, owners, releases):
        self.origin_conflicts = releases.origin_conflicts
        self.holds = {p: _hold_memory(conn, p) or {} for p in PROVIDERS}
        self.markets = {p: account_market(conn, p) for p in PROVIDERS}
        store = _secrets_for_conn(conn)
        healing = {r["source_provider"] for r in page if r["reason"] in CATALOG_HEAL_REASONS}
        self.generations = {p: _account_generation(store, p) for p in healing}
        ids = set()
        for review in page:
            row = review["_row"]
            ids.add(row["canonical_id"])
            tracks = [review["source_track"], *_candidates(row["candidates_json"])]
            if suggestion := _research_candidate(row):
                tracks.append(suggestion)
            for track in tracks:
                if isinstance(cid := track.get("canonical_id"), str):
                    ids.add(cid)
                key = _identity(track, row["target_provider"])
                ids.update(cid for cid, _ in owners.get(key, ()))
        ids.discard(None)
        self.groups = {}
        self.members = defaultdict(list)
        for cid, gid, revision in conn.execute("""
            SELECT canonical_id, group_id, revision FROM recording_group_members
            JOIN recording_groups USING(group_id)
            WHERE group_id IN (SELECT group_id FROM recording_group_members
                               WHERE canonical_id IN (SELECT value FROM json_each(?)))
        """, (json.dumps(sorted(ids)),)):
            self.groups[cid] = gid
            self.members[gid].append((cid, gid, revision))
            ids.add(cid)
        params = (json.dumps(sorted(ids)),)
        self.fallbacks = {
            (cid, provider): via for cid, provider, via in conn.execute("""
                SELECT canonical_id,provider,via_canonical_id FROM track_provider_fallbacks
                WHERE canonical_id IN (SELECT value FROM json_each(?))
            """, params)
        }
        self.tracks = {r[0]: tuple(r) for r in conn.execute("""
            SELECT canonical_id,display_album,source_type FROM tracks
            WHERE canonical_id IN (SELECT value FROM json_each(?))
        """, params)}
        self.active = defaultdict(list)
        self.owners = defaultdict(list)
        self.slots = defaultdict(dict)
        # SQLite uses the index of a view only for a plain list, not for json_each.
        for binding in conn.execute(f"""
            SELECT m.*, t.source_type FROM track_provider_bindings m
            JOIN tracks t USING(canonical_id)
            WHERE m.canonical_id IN ({",".join("?" * len(ids))}) ORDER BY m.id < 0, abs(m.id)
        """, sorted(ids)):
            cid = binding["canonical_id"]
            provider, catalog = binding["provider"], binding["catalog_id"]
            if binding["id"] > 0:
                self.slots[cid][provider] = binding
            if catalog:
                self.owners[provider, catalog].append(binding)
                if binding["status"] == "active":
                    self.active[cid].append(binding)
        self.exclusions = {
            ((r["provider_a"], r["catalog_id_a"]), (r["provider_b"], r["catalog_id_b"])): dict(r)
            for r in conn.execute("SELECT * FROM manual_exclusions ORDER BY id")
        }
        self.running = {r[0] for r in conn.execute(
            "SELECT mode FROM sync_runs WHERE status='running'"
        )}
        self.removals = {r[0] for r in conn.execute(
            "SELECT canonical_id FROM pending_removal_evidence"
        )}
        self.writes = {r[0] for r in conn.execute("""
            SELECT canonical_id FROM pending_like_writes UNION ALL
            SELECT alias_id FROM pending_like_aliases UNION ALL
            SELECT c.binding_canonical_id FROM pending_like_writes w JOIN like_fallback_claims c
            ON c.provider=w.provider AND c.scope=w.scope AND c.physical_catalog_id=w.catalog_id
        """)}
        self.handles = {tuple(r) for r in conn.execute("""
            SELECT DISTINCT i.canonical_id, h.provider FROM playlist_items i
            JOIN playlist_item_provider_map h ON h.playlist_item_id=i.id
            WHERE i.canonical_id IN (SELECT value FROM json_each(?))
        """, params)}

    def memberships(self, ids):
        return sorted(m for gid in {self.groups.get(cid) for cid in ids}
                      for m in self.members.get(gid, ()))


def _review_group_ids(conn, *ids):
    if isinstance(conn, _ReviewPage):
        return {*ids, *(cid for cid, _, _ in conn.memberships(ids))}
    return group_track_ids(conn, *ids)


def _review_group_exclusions(conn, ids):
    if isinstance(conn, _ReviewPage):
        keys = {key for cid in ids for key in _active_identities(conn, cid)}
        return [e for (a, b), e in conn.exclusions.items() if a in keys and b in keys]
    return group_exclusions(conn, ids)


def _live_running(conn):
    return "live" in conn.running if isinstance(conn, _ReviewPage) else live_job_running(conn)


def _require_link_idle(conn):
    running = conn.running if isinstance(conn, _ReviewPage) else conn.execute(
        "SELECT 1 FROM sync_runs WHERE status='running'"
    ).fetchone()
    if running:
        raise ReviewConflict("A sync or audit is running. Retry after the run.")


def _group_identities(conn, canonical):
    return {
        key for cid in _review_group_ids(conn, canonical) for key in _active_identities(conn, cid)
    }


def _preview_link(conn, row, candidate, target=None, *, pending_index=None):
    if target:
        candidate["owned_link_available"] = False
    if not row["canonical_id"]:
        return
    ids = _review_group_ids(conn, row["canonical_id"], target or row["canonical_id"])
    blocked = [
        dict(exclusion_id=e["id"], provider_a=e["provider_a"], catalog_id_a=e["catalog_id_a"],
             provider_b=e["provider_b"], catalog_id_b=e["catalog_id_b"])
        for e in _review_group_exclusions(conn, ids)
    ]
    if not target and (key := _identity(candidate, row["target_provider"])):
        # A future binding is not yet visible to group_exclusions.
        identities = {item for cid in ids for item in _active_identities(conn, cid)}
        blocked.extend(_blocking_exclusions(conn, identities, {key}))
    candidate.update(link_exclusion_blocked=bool(blocked), link_blocking_exclusions=blocked)
    if target:
        try:
            confirmation = _check_owned_link(
                conn, row, target, _identity(candidate, row["target_provider"]),
                override_exclusions=bool(blocked), pending_index=pending_index,
            )
        except (ReviewConflict, ReviewRejected) as exc:
            if candidate["requires_alias_link"]:
                candidate["comparison_reason"] = exc.message
        else:
            candidate["owned_link_available"] = True
            if confirmation:
                candidate["link_fallback"] = confirmation[1]


def _hold_signature(entry: Any) -> tuple[Any, Any, Any] | None:
    if not isinstance(entry, dict):
        return None
    return (entry.get("kind"), entry.get("blocking"), entry.get("candidate_catalog_id"))


def _review_hold(conn, provider, catalog):
    if isinstance(conn, _ReviewPage):
        memory = conn.holds.get(provider) or {}
        market = conn.markets.get(provider)
        generation = conn.generations.get(provider)
    else:
        memory = _hold_memory(conn, provider) or {}
        market = account_market(conn, provider)
        generation = _account_generation(_secrets_for_conn(conn), provider)
    if memory.get("market") != market or memory.get("generation") != generation:
        return None
    entries = memory.get("entries")
    entry = entries.get(catalog) if isinstance(entries, dict) else None
    if (
        isinstance(entry, dict)
        and entry.get("blocking") is True
        and entry.get("kind") in HEAL_HOLD_KINDS
    ):
        return entry
    return None


def _check_healing_choice(conn, row, candidate, target=None):
    source = _review_source_map(conn, row)
    _check_catalog_bind(conn, source)
    key = _identity(candidate, row["target_provider"])
    cid = row["canonical_id"]
    if (source["status"] != "active" or source["id"] <= 0 or not key
            or key[0] != source["provider"] or key[0] != row["target_provider"]):
        raise ReviewConflict("Replacement requires the original active primary on this provider.")
    owners = _lookup_provider_catalog_rows(conn, *key)
    if target:
        if (target == cid or len(owners) != 1 or owners[0]["canonical_id"] != target
                or owners[0]["status"] != "active"
                or owners[0]["source_type"] in ("local", "upload")
                or _copy_origin(owners[0]) != "catalog"
                or _has_origin_conflict(conn, target)):
            raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    elif owners:
        raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    original = _object(row["source_track_json"])
    if not isinstance(original, dict):
        original = {}
    current_hold = _review_hold(conn, source["provider"], source["catalog_id"])
    orig_sig = _hold_signature(original.get("catalog_hold"))
    curr_sig = _hold_signature(current_hold)
    if target is None:
        if current_hold is None:
            raise ReviewConflict(
                "The disappearance hold is no longer active. Recheck this recording."
            )
        if orig_sig and orig_sig != curr_sig:
            raise ReviewConflict("The disappearance hold changed. Recheck this recording.")
    elif orig_sig and orig_sig != curr_sig:
        raise ReviewConflict("The disappearance hold changed. Recheck this recording.")
    evidence = [original]
    evidence.extend(_object(m["raw_json"]) or {} for m in _active_maps(conn, cid))
    if target:
        evidence.extend(_object(m["raw_json"]) or {} for m in _active_maps(conn, target))
    if not replacement_compatible(
        candidate,
        [e for e in evidence if isinstance(e, dict)],
        require_playable=(target is None),
    ):
        raise ReviewConflict(
            "Replacement must be verified playable and compatible with existing bindings."
        )
    if _live_running(conn):
        raise ReviewConflict("Retry this review after the live sync finishes.")
    _check_pending_writes(conn, cid, target or cid)


def _preview_remote(conn, row, candidate, *, pending_index=None):
    _preview_link(conn, row, candidate)
    if candidate.get("comparison_reason"):
        return
    if row["reason"] in PAIR_AUDIT_REASONS:
        candidate["comparison_reason"] = "This recording no longer has a library owner."
        return
    key = _identity(candidate, row["target_provider"])
    if not key:
        candidate["comparison_reason"] = MISSING_BIND_MESSAGE
        return
    try:
        source = _review_source_map(conn, row)
        if row["reason"] in CATALOG_HEAL_REASONS:
            _check_healing_choice(conn, row, candidate)
        if candidate["requires_alias_link"]:
            _check_remote_link(conn, row, source, key, pending_index=pending_index)
        else:
            _checked_bind_slot(conn, row, source, *key, pending_index=pending_index)
    except (ReviewConflict, ReviewRejected) as exc:
        candidate["comparison_reason"] = exc.message


def _group_id(conn: sqlite3.Connection, canonical_id: str | None) -> str | None:
    if not canonical_id:
        return None
    if isinstance(conn, _ReviewPage):
        return conn.groups.get(canonical_id)
    row = conn.execute(
        "SELECT group_id FROM recording_group_members WHERE canonical_id=?",
        (canonical_id,),
    ).fetchone()
    return row[0] if row else None


def _review_fallback(conn, cid, provider):
    if isinstance(conn, _ReviewPage):
        return conn.fallbacks.get((cid, provider))
    edge = conn.execute(
        "SELECT via_canonical_id FROM track_provider_fallbacks "
        "WHERE canonical_id=? AND provider=?", (cid, provider),
    ).fetchone()
    return edge[0] if edge else None


def _check_link_confirmation(conn, row, target, key, *, pending_index=None):
    """Use the same guards in the batched preview and under the resolution lock."""
    source = _review_source_map(conn, row)
    original = _object(row["source_track_json"])
    cid, provider = row["canonical_id"], row["target_provider"]
    gid = _group_id(conn, cid)
    if (row["reason"] in AUDIT_REASONS | CATALOG_HEAL_REASONS
            or original.get("origin") != "catalog_lookup" or source["provider"] == provider
            or not gid or target == cid or _group_id(conn, target) != gid):
        raise ReviewConflict("These releases are already linked.")
    if not key or key[0] != provider or key not in _link_choices(row):
        raise ReviewConflict("Choose a recording on this review's target provider.")
    if blocked := _catalog_choice_block(row, key):
        raise ReviewConflict(blocked)
    _require_recording_owner(conn, key, target)
    supply = _review_slot(conn, target, provider)
    if (not usable_catalog_slot(supply) or supply["catalog_id"] != key[1]
            or not usable_catalog_slot(source)
            or any(_track_source_type(conn, track) != "catalog" or _has_origin_conflict(conn, track)
                   for track in (cid, target))):
        raise ReviewConflict("A fill-in requires active streaming catalog recordings.")
    if _review_group_exclusions(conn, _review_group_ids(conn, cid)):
        raise ReviewConflict("A manual exclusion blocks this fill-in.")
    _require_link_idle(conn)
    _check_pending_writes(conn, cid, target)
    for binding in (source, supply):
        raw = _object(binding["raw_json"])
        if _binding_origin(binding["provider"], raw, "catalog") != "catalog":
            raise ReviewConflict("Private recordings cannot supply a catalog fill-in.")
        if isinstance(raw, dict) and raw.get("playable") is False:
            raise ReviewConflict("An unplayable recording cannot supply a fill-in.")
        service = binding["provider"]
        memory = (conn.holds.get(service) if isinstance(conn, _ReviewPage)
                  else _hold_memory(conn, service)) or {}
        entries = memory.get("entries")
        entry = entries.get(binding["catalog_id"]) if isinstance(entries, dict) else None
        if isinstance(entry, dict) and entry.get("blocking"):
            raise ReviewConflict("A catalog hold blocks this fill-in.")
    index = pending_index or _PendingSlotIndex.from_conn(conn)
    if index.conflicts & {cid, target}:
        raise ReviewConflict("Resolve the binding conflict or catalog hold first.")
    slot = _review_slot(conn, cid, provider)
    if slot and slot["status"] == "needs_review":
        if not _disposable_lookup_slot(
            conn, slot, row, choices=_link_choices(row), pending_index=index
        ):
            raise ReviewConflict("A protected mapping or another pending review uses this slot.")
    elif slot and (slot["status"] != "unavailable" or slot["library_item_id"] is not None
                   or slot["catalog_id"] is not None):
        raise ReviewConflict("This release already has a binding on this service.")
    elif index.blocks(cid, provider, None, retiring=False, excluded={row["review_id"]}):
        raise ReviewConflict("Another pending review uses this slot.")
    via = _review_fallback(conn, cid, provider)
    if via and via != target:
        raise ReviewConflict("This service already uses a different fill-in.")
    return "confirm" if via else "set"


def _preview_aliases(conn, row, candidate, target, *, researched=False, pending_index=None):
    _preview_link(conn, row, candidate, target, pending_index=pending_index)
    if row["reason"] in CATALOG_HEAL_REASONS or candidate.get("comparison_reason"):
        return
    if _group_id(conn, row["canonical_id"]) and target != row["canonical_id"]:
        # A linked release cannot be merged away; only a recording-group link is valid.
        candidate["requires_alias_link"] = True
        return
    if candidate.get("tracklist_verdict") == "different":
        return
    try:
        source = _review_source_map(conn, row)
    except (ReviewConflict, ReviewRejected) as exc:
        candidate["comparison_reason"] = exc.message
        return
    if candidate["requires_alias_link"] and (
        candidate["source_type"] != "catalog"
        or _copy_origin(source) != "catalog"
        or _has_origin_conflict(conn, row["canonical_id"]) or _has_origin_conflict(conn, target)
    ):
        return
    destination = {
        m["provider"]: m["catalog_id"] for m in _active_maps(conn, target) if m["id"] > 0
    }
    collisions = [
        {
            "provider": m["provider"],
            "catalog_id": m["catalog_id"],
            "primary_catalog_id": destination[m["provider"]],
        }
        for m in _active_maps(conn, row["canonical_id"])
        if m["id"] > 0
        and m["provider"] in destination
        and m["catalog_id"] != destination[m["provider"]]
    ]
    source_ids = _source_identities(conn, row)
    blocked = _blocking_exclusions(conn, source_ids, _active_identities(conn, target))
    options = dict(allow_aliases=bool(collisions), override_exclusions=bool(blocked))
    try:
        if researched:
            _research_target(conn, row, candidate, pending_index=pending_index, **options)
        else:
            _checked_merge_maps(
                conn, row, source, target, _identity(candidate, row["target_provider"]),
                pending_index=pending_index, **options,
            )
    except (ReviewConflict, ReviewRejected) as exc:
        candidate["comparison_reason"] = exc.message
    else:
        if collisions:
            candidate["merge_aliases"] = collisions
        if blocked:
            candidate.update(exclusion_blocked=True, blocking_exclusions=blocked)


def _research_view(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    research: dict[str, Any],
    storefront: str,
    *,
    pending_index=None,
    releases=None,
    preview_manual=True,
) -> dict[str, Any]:
    candidate = research.get("candidate")
    view = {**research, "resolution": None, "comparison_reason": None}
    if candidate is None:
        return view
    if not isinstance(candidate, dict):
        return dict(view, candidate=None, comparison_reason=MISSING_BIND_MESSAGE)
    track = _public_track(candidate, row["target_provider"], storefront)
    key = _identity(candidate, "")
    if not key:
        track.update(requires_alias_link=True, comparison_reason=MISSING_BIND_MESSAGE)
        return dict(view, candidate=track, comparison_reason=MISSING_BIND_MESSAGE)
    owners = _lookup_provider_catalog_rows(conn, *key)
    track["canonical_id"] = None
    if len(owners) == 1 and owners[0]["status"] == "active":
        track["canonical_id"] = owners[0]["canonical_id"]
    cid = row["canonical_id"]
    if releases is None:
        releases = _ReleaseIndex.for_review(conn, row, {cid, track["canonical_id"]}, [track])
    source_type = releases.source_origin(row)
    _describe_candidate(conn, row, track, source_type, releases=releases)
    if track["canonical_id"]:
        _attach_bindings(track, _public_bindings(conn, track["canonical_id"], storefront))
    view["candidate"] = track
    if row["status"] == "pending":
        if preview_manual:
            _preview_manual(
                conn, row, track, researched=True, releases=releases, pending_index=pending_index,
            )
        if (target := track["canonical_id"]) and (
            row["reason"] in CATALOG_HEAL_REASONS
            or (target != cid and (gid := _group_id(conn, cid)) and _group_id(conn, target) == gid)
            or (track["requires_alias_link"] and (
                source_type != "catalog" or track["source_type"] != "catalog"
                or not releases.origin_conflicts.isdisjoint((cid, target))
            ))
        ):
            _preview_aliases(conn, row, track, target, pending_index=pending_index)
            view["comparison_reason"] = track.get("comparison_reason")
            return view
        if not track["canonical_id"]:
            if track.get("comparison_reason"):
                view["comparison_reason"] = track["comparison_reason"]
                return view
            if track["requires_alias_link"]:
                _preview_remote(conn, row, track, pending_index=pending_index)
                view["comparison_reason"] = track.pop("comparison_reason", None)
                return view
            _preview_link(conn, row, track)
        try:
            target = _research_target(
                conn, row, candidate, owners=owners, pending_index=pending_index
            )
        except (ReviewRejected, ReviewConflict) as exc:
            view["comparison_reason"] = exc.message
            if track["canonical_id"] and track["canonical_id"] != row["canonical_id"]:
                _preview_aliases(
                    conn, row, track, owners[0]["canonical_id"],
                    researched=True, pending_index=pending_index,
                )
                if track.get("comparison_reason"):
                    view["comparison_reason"] = track.pop("comparison_reason")
        else:
            track["canonical_id"] = target
            if target:
                _preview_link(conn, row, track, target, pending_index=pending_index)
            if track["requires_alias_link"]:
                view["comparison_reason"] = track.get("comparison_reason")
                return view
            view["resolution"] = {
                "action": "merge",
                "research_catalog_id": track["catalog_id"],
                "target_canonical_id": target,
                "expected_source_canonical_id": row["canonical_id"],
            }
    return view


def _research_candidate(row: sqlite3.Row) -> dict[str, Any] | None:
    research = _object(row["research_json"])
    candidate = research.get("candidate") if isinstance(research, dict) else None
    return candidate if isinstance(candidate, dict) else None


def _identity(track: dict[str, Any], default_provider: str) -> tuple[str, str] | None:
    provider = track.get("provider")
    if not isinstance(provider, str) or not provider:
        provider = default_provider
    catalog = track.get("catalog_id")
    if (
        isinstance(provider, str) and provider in _PROVIDER_NAMES
        and isinstance(catalog, str) and catalog
    ):
        return provider, catalog
    return None


def _original_ids(row: sqlite3.Row) -> set[tuple[str, str]]:
    return {
        key
        for c in _candidates(row["candidates_json"])
        if (key := _identity(c, row["target_provider"]))
    }


def _manual_apple_identity(item, catalog, library_id):
    """Apple playback may name a catalog song or its exact existing library handle."""
    for part in _bind_claims(item):
        if (not isinstance(part, dict) or part.get("catalogId", catalog) != catalog
                or part.get("library_id") not in (None, library_id)
                or part.get("library_item_id") not in (None, library_id)):
            return False
        if "playParams" not in part:
            continue
        play = part["playParams"]
        if (not isinstance(play, dict) or play.get("catalogId", catalog) != catalog
                or play.get("kind", "song") != "song"):
            return False
        song = play.get("id")
        library = valid_library_song_id(song)
        if (not song or play.get("isLibrary", library) is not library
                or song != (library_id if library else catalog)):
            return False
    return True


def _manual_catalog_copy(conn, item, key, library_id):
    """Validate one physical copy, without comparing metadata across releases."""
    provider, catalog = key
    if not isinstance(item, dict) or item.get("_identity_conflict") or (catalog and (
        not provider_url(provider, catalog) or "FEmusic_library_privately_owned_" in catalog
    )):
        return False
    if provider == "apple" and not _manual_apple_identity(item, catalog, library_id):
        return False
    if isinstance(conn, _ReviewPage):
        market, memory = conn.markets[provider], conn.holds[provider]
    else:
        market, memory = account_market(conn, provider), _hold_memory(conn, provider) or {}
    entries = memory.get("entries")
    hold = entries.get(catalog) if isinstance(entries, dict) else None
    facts = _catalog_facts(item, provider, catalog, market)
    return (facts is not None and facts["playable"] is not False
            and not (isinstance(hold, dict) and hold.get("blocking")))


def _manual_copies_safe(conn, row, key, bindings, siblings, index):
    """Recheck the actual slots, including discarded IDs and empty lookup placeholders."""
    handles = {key: None}
    for binding in bindings:
        identity = binding["provider"], binding["catalog_id"]
        data = _object(binding["raw_json"]) if binding["raw_json"] is not None else {}
        if not _manual_catalog_copy(conn, data, identity, binding["library_item_id"]):
            return False
        if identity[1]:
            handles[identity] = binding["library_item_id"]
    # The public projection omits privacy and identity fields. A second appearance
    # of the selected or displaced recording can carry contrary evidence.
    for item in _review_payloads(row):
        identity = _identity(item, row["target_provider"])
        if identity in handles and not _manual_catalog_copy(
            conn, item, identity, handles[identity]
        ):
            return False
    # A sibling can legitimately be private. Only check for outstanding work on it.
    if index.pending_copies:
        keys = set(handles)
        for sibling in siblings:
            keys.update(_active_identities(conn, sibling))
        if any(_catalog_hash(*identity) in index.pending_copies for identity in keys):
            return False
    return True


def _manual_choice(conn, row, key, target, *, researched=False, releases=None, pending_index=None):
    """Return only the extra action for this exact ranked or researched selection."""
    cid, provider = row["canonical_id"], row["target_provider"]
    if (not key or not cid or key[0] != provider or provider == row["source_provider"]
            or (target is not None and (not target or target != target.strip() or target == cid))
            or row["reason"] in CATALOG_HEAL_REASONS | {"binding_conflict"}):
        return None
    if researched:
        selected = _research_candidate(row)
        if not selected or _identity(selected, "") != key:
            return None
    else:
        ranked = [c for c in _candidates(row["candidates_json"]) if _identity(c, provider) == key]
        if len(ranked) != 1:
            return None
        selected = dict(ranked[0], provider=provider)

    source = _review_source_map(conn, row)
    ids = {cid, target} if target else {cid}
    if releases is None:
        releases = _ReleaseIndex.for_review(conn, row, ids, [selected])
    if (source["status"] != "active" or (target and ids & releases.linked)
            or releases.source_origin(row) != "catalog"
            or releases.copy_origin(target, selected, provider) != "catalog"
            or ids & releases.origin_conflicts
            or any(releases.types.get(i) != "catalog" or releases.display[i]["has_local_file"]
                   for i in ids)):
        return None
    track = dict(selected, canonical_id=target)
    _describe_candidate(conn, row, track, "catalog", releases=releases)
    if track.get("mixed_release") or track.get("comparison_reason"):
        return None
    bind = track["requires_alias_link"]
    if not bind and (target or track["distinct_album"]):
        return None  # Already linkable without a manual exception.
    index = pending_index or _PendingSlotIndex.from_conn(conn)
    running = conn.running if isinstance(conn, _ReviewPage) else conn.execute(
        "SELECT 1 FROM sync_runs WHERE status='running'"
    ).fetchone()
    # Link can add fill-ins throughout the group. Bind can retire an existing one.
    siblings = set()
    if not bind:
        members = _review_group_ids(conn, cid)
        if _review_group_exclusions(conn, members):
            return None
        siblings = members - ids
    elif not target and (via := _review_fallback(conn, cid, provider)):
        siblings.add(via)
    affected = ids | siblings
    if running or index.conflicts & affected or index.pending_tracks & affected:
        return None
    _check_pending_writes(conn, cid, target or cid)
    for sibling in siblings:
        _check_pending_writes(conn, sibling, sibling)
    if _research_target(conn, row, selected, pending_index=index) != target:
        return None
    bindings = _active_maps(conn, cid)
    if target:
        displaced = _retiring_slots(conn, row, source, pending_index=index)
        for moving in bindings:
            if moving["id"] > 0 and (slot := _review_slot(conn, target, moving["provider"])):
                displaced.append(slot)
        bindings.extend(displaced)
        bindings.extend(_active_maps(conn, target))
    else:
        _check_remote_link(conn, row, source, key, pending_index=index)
        slot = _review_slot(conn, cid, provider)
        if not slot and index.blocks(cid, provider, None, retiring=False,
                                     excluded={row["review_id"]}):
            return None
        if slot:
            bindings.append(slot)
    if not _manual_copies_safe(conn, row, key, bindings, siblings, index):
        return None
    return ("merge" if bind else "link_alias"), selected


def _preview_manual(conn, row, candidate, **options):
    try:
        choice = _manual_choice(
            conn, row, _identity(candidate, row["target_provider"]), candidate["canonical_id"],
            **options,
        )
    except (ReviewConflict, ReviewRejected):
        return
    if choice:
        field = "manual_bind_available" if choice[0] == "merge" else "manual_link_available"
        candidate[field] = True


def _choice_revision(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    research: dict[str, Any] | None,
    *,
    owners: dict[tuple[str, str], list[tuple[str, str]]] | None = None,
    releases=None,
) -> str:
    if row["status"] != "pending":
        # Undo applies to one saved decision, even when the same pair is reviewed again.
        return _undo_revision(row)
    source = _object(row["source_track_json"])
    source_id = _identity(source, row["source_provider"]) if isinstance(source, dict) else None
    suggested = research.get("candidate") if research else None
    suggested_id = _identity(suggested, row["target_provider"]) if suggested else None
    originals = sorted(_original_ids(row))
    recordings = sorted(set(originals).union(key for key in (source_id, suggested_id) if key))
    if owners is None:
        owners = {
            key: [
                (m["canonical_id"], m["status"]) for m in _lookup_provider_catalog_rows(conn, *key)
            ]
            for key in recordings
        }
    participants = {cid for key in recordings for cid, _ in owners.get(key, [])}
    # Legacy selections may name a canonical target whose candidate is unowned.
    stored_targets = sorted({
        c["canonical_id"] for c in _candidates(row["candidates_json"])
        if isinstance(c.get("canonical_id"), str) and c["canonical_id"]
    })
    participants.update(stored_targets)
    if row["canonical_id"]:
        participants.add(row["canonical_id"])
    choices = _candidates(row["candidates_json"])
    if proposed := _research_candidate(row):
        choices.append(proposed)
    _project_candidate_owners(row, choices, owners)
    if releases is None:
        releases = _ReleaseIndex.for_review(conn, row, participants, choices)
    evidence_by_choice = []
    for choice in choices:
        cover, similarity, confirmed, tracklist, individual_only = releases.compare(row, choice)
        mixed = None
        if tracklist.reason == "track_count_mismatch":
            current = [
                *releases.recordings.get(row["canonical_id"], ()),
                *releases.recordings.get(choice.get("canonical_id"), ()),
            ]
            mixed = mixed_release_evidence(
                _release_payload(source, row["source_provider"]),
                _release_payload(choice, row["target_provider"]), current, releases.tracklists,
            )
        evidence_by_choice.append((
            cover, similarity, confirmed, vars(tracklist), mixed, individual_only,
        ))
    memberships = conn.memberships(participants) if isinstance(conn, _ReviewPage) else [
        tuple(m) for m in conn.execute("""
        SELECT canonical_id, group_id, revision FROM recording_group_members
        JOIN recording_groups USING(group_id)
        WHERE group_id IN (SELECT group_id FROM recording_group_members
                           WHERE canonical_id IN (SELECT value FROM json_each(?)))
        ORDER BY canonical_id
    """, (json.dumps(sorted(participants)),))]
    participants.update(cid for cid, _, _ in memberships)
    maps = {cid: _active_maps(conn, cid) for cid in participants}
    moving = _source_identities(conn, row)
    evidence = [
        row["source_track_json"],
        sorted(_source_release_albums(conn, row, releases=releases)),
        evidence_by_choice,
        row["candidates_json"],
        _research_candidate(row),
        sorted(conn.tracks[cid] for cid in participants if cid in conn.tracks)
        if isinstance(conn, _ReviewPage) else sorted(tuple(track) for track in conn.execute(
            "SELECT canonical_id,display_album,source_type FROM tracks WHERE canonical_id IN "
            "(SELECT value FROM json_each(?))", (json.dumps(sorted(participants)),)
        )),
        _blocking_exclusions(conn, _group_identities(conn, row["canonical_id"]), set(recordings)),
        memberships,
        _review_group_exclusions(conn, participants) if memberships else [],
        row["reason"],
        _review_hold(conn, *source_id)
        if row["reason"] in CATALOG_HEAL_REASONS and source_id
        else None,
        _blocking_exclusions(conn, moving, {
            (m["provider"], m["catalog_id"]) for cid, rows in maps.items()
            if cid != row["canonical_id"] for m in rows
        }),
        stored_targets,
        sorted(
            (cid, m["provider"], m["catalog_id"], m["id"] < 0,
             m["library_item_id"], m["raw_json"])
            for cid, rows in maps.items() for m in rows
        ),
        row["canonical_id"],
        source_id,
        originals,
        suggested_id,
        [(key, sorted(owners.get(key, []))) for key in recordings],
        research.get("comparison_reason") if research else None,
    ]
    if row["reason"] in CATALOG_HEAL_REASONS and source_id:
        evidence.extend([_review_hold(conn, *source_id), releases.codes.get(row["canonical_id"])])
        if releases.individual_replacement(row):
            evidence.append("individual_bind_only")
    return hashlib.sha256(json.dumps(evidence).encode()).hexdigest()


def _research_target(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    candidate: dict[str, Any],
    *,
    owners: list[sqlite3.Row] | None = None,
    allow_aliases: bool = False,
    override_exclusions: bool = False,
    pending_index=None,
) -> str | None:
    """Return the current merge owner, or None for a bind. Both reads and writes use this."""
    source = _review_source_map(conn, row)
    canonical = row["canonical_id"]
    provider, catalog = candidate["provider"], candidate["catalog_id"]
    if _live_running(conn):
        raise ReviewConflict("Refresh this review after the live sync finishes.")
    if source["status"] == "unavailable":
        raise ReviewConflict("The source recording is unavailable in the library.")
    if row["reason"] in CATALOG_HEAL_REASONS:
        _check_healing_choice(conn, row, candidate)
        _checked_bind_slot(conn, row, source, provider, catalog)
        return None
    if provider != row["target_provider"] or (
        provider == source["provider"] and row["reason"] not in PAIR_AUDIT_REASONS
    ):
        raise ReviewRejected("The suggestion belongs to a different provider.")
    if owners is None:
        owners = _lookup_provider_catalog_rows(conn, provider, catalog)
    if len(owners) > 1:
        raise ReviewConflict("Multiple library tracks claim this catalog recording.")
    if source["source_type"] == "local" or (owners and owners[0]["source_type"] == "local"):
        raise ReviewConflict("Local files cannot be merged or linked.")
    if owners and owners[0]["canonical_id"] != canonical:
        owner = owners[0]
        if owner["status"] != "active":
            raise ReviewConflict("Another library track holds an inactive link to this recording.")
        if source["status"] != "active" and not source["library_item_id"]:
            raise ReviewConflict("The source needs a confirmed library recording before merging.")
        target = owner["canonical_id"]
        _checked_merge_maps(
            conn, row, source, target, (provider, catalog), allow_aliases=allow_aliases,
            override_exclusions=override_exclusions, pending_index=pending_index,
        )
        return target
    if not owners and row["reason"] in PAIR_AUDIT_REASONS:
        raise ReviewConflict("This recording no longer has a library owner.")
    if owners and owners[0]["status"] == "active":
        raise ReviewConflict("This catalog recording is already linked to the source.")
    _checked_bind_slot(conn, row, source, provider, catalog, pending_index=pending_index)
    return None


def resolve_review(
    db: Database,
    review_id: str,
    action: str,
    target_canonical_id: str | None = None,
    target_provider: str | None = None,
    target_catalog_id: str | None = None,
    research_catalog_id: str | None = None,
    expected_source_canonical_id: str | None = None,
    *,
    individual: bool = False,
    manual_release_choice: bool = False,
    expected_research_catalog_id: object = _UNSET,
    expected_choice_revision: str | None = None,
    allow_aliases: bool = False,
    primary_overrides: PrimaryOverrides | None = None,
    override_exclusions: bool = False,
    split_provider: Literal["spotify", "apple", "ytm"] | None = None,
    store: SecretsStore | None = None,
) -> dict[str, Any]:
    token = _ACTIVE_SECRETS.set(store or _secrets_for_db(db))
    try:
        return _resolve_review_impl(
            db,
            review_id,
            action,
            target_canonical_id,
            target_provider,
            target_catalog_id,
            research_catalog_id,
            expected_source_canonical_id,
            individual=individual,
            manual_release_choice=manual_release_choice,
            expected_research_catalog_id=expected_research_catalog_id,
            expected_choice_revision=expected_choice_revision,
            allow_aliases=allow_aliases,
            primary_overrides=primary_overrides,
            override_exclusions=override_exclusions,
            split_provider=split_provider,
        )
    finally:
        _ACTIVE_SECRETS.reset(token)


def _resolve_review_impl(
    db: Database,
    review_id: str,
    action: str,
    target_canonical_id: str | None = None,
    target_provider: str | None = None,
    target_catalog_id: str | None = None,
    research_catalog_id: str | None = None,
    expected_source_canonical_id: str | None = None,
    *,
    individual: bool = False,
    manual_release_choice: bool = False,
    expected_research_catalog_id: object = _UNSET,
    expected_choice_revision: str | None = None,
    allow_aliases: bool = False,
    primary_overrides: PrimaryOverrides | None = None,
    override_exclusions: bool = False,
    split_provider: Literal["spotify", "apple", "ytm"] | None = None,
) -> dict[str, Any]:
    if type(manual_release_choice) is not bool or (manual_release_choice and (
        individual is not True or action not in {"merge", "link_alias"} or allow_aliases
        or override_exclusions or primary_overrides is not None
        or expected_research_catalog_id is not _UNSET
    )):
        raise ReviewRejected("Choose Bind or Link individually without other overrides.")
    if type(override_exclusions) is not bool:
        raise ReviewRejected("Use a boolean to override exclusions.")
    if primary_overrides is not None and not allow_aliases:
        raise ReviewRejected("Primary selection requires an alias merge.")
    if (allow_aliases or (override_exclusions and action != "link_alias")) and (
        action != "merge" or not target_canonical_id
    ):
        raise ReviewRejected("Choose a destination track for this merge.")
    if split_provider is not None and action != "split_provider":
        raise ReviewRejected("Only a split can specify a provider to detach.")
    guarded = (manual_release_choice or allow_aliases or override_exclusions
               or action in {"split_provider", "link_alias"})
    if guarded and expected_choice_revision is None:
        raise ReviewConflict("Refresh the review before changing bindings.")
    guard = _merge_job_lock(db) if guarded or action == "confirm_bindings" else nullcontext()
    with guard, ExitStack() as locks, db.transaction(immediate=True) as conn:
        row = _lock_review(conn, review_id)
        _claim_pending(conn, review_id)
        before = (
            _pending_ids(conn) if action in {"merge", "link_alias", "split_provider"} else set()
        )

        def receipt(result):
            # A single link may close both directions, and binding can fill other slots.
            changed = before - _pending_ids(conn)
            if len(changed) > 1:
                result["changed_review_ids"] = sorted(changed)
            return result

        if manual_release_choice and row["reason"] in CATALOG_HEAL_REASONS:
            raise ReviewRejected("Use the catalog replacement action for this review.")
        if row["reason"] in CATALOG_HEAL_REASONS and action == "merge":
            if target_canonical_id is not None or allow_aliases or override_exclusions:
                raise ReviewConflict("Link an owned catalog recording into the group instead.")
            if expected_choice_revision is None:
                raise ReviewConflict("Refresh the review before replacing a binding.")
            locks.enter_context(_merge_job_lock(db))
        if expected_choice_revision is not None:
            saved = _object(row["research_json"])
            view = (
                _research_view(conn, row, saved, _storefront(conn), preview_manual=False)
                if isinstance(saved, dict) else None
            )
            if expected_choice_revision != _choice_revision(conn, row, view):
                raise ReviewConflict("The displayed recordings changed. Refresh the review.")
        if research_catalog_id is not None or expected_source_canonical_id is not None:
            if row["canonical_id"] != expected_source_canonical_id:
                raise ReviewConflict(RESEARCH_CHANGED)
        if research_catalog_id is not None and action not in {"merge", "link_alias"}:
            raise ReviewRejected("Choose one recording to resolve this review.")
        if row["reason"] == "binding_conflict":
            # Both confirmation and dismissal release the hold on every provider.
            if action in {"confirm_bindings", "skip"}:
                _check_binding_conflict(conn, row["canonical_id"])
            if action == "skip":
                return _skip(conn, row)
            if action == "confirm_bindings":
                if expected_choice_revision is None:
                    raise ReviewConflict("Refresh the review before confirming bindings.")
                _mark(conn, review_id, row["canonical_id"], {"action": action}, utcnow())
                return {"review_id": review_id, "status": "resolved", "action": action}
            if action == "split_provider":
                return receipt(_split_provider(conn, row, split_provider))
            raise ReviewRejected("Confirm the bindings or split one provider.")
        if action in {"confirm_bindings", "split_provider"}:
            raise ReviewRejected("This action requires a binding conflict.")
        if manual_release_choice:
            researched = research_catalog_id is not None
            if researched and (target_provider is not None or target_catalog_id is not None):
                raise ReviewRejected("Choose one ranked or researched recording.")
            key = ((row["target_provider"], research_catalog_id) if researched
                   else (target_provider, target_catalog_id))
            choice = _manual_choice(
                conn, row, key, target_canonical_id, researched=researched,
            )
            if not choice or choice[0] != action:
                raise ReviewConflict("This release choice is unavailable. Refresh the review.")
            if action == "merge":
                selected = choice[1]
                if target_canonical_id is None:
                    return receipt(_bind_catalog(conn, row, selected, manual_release_choice=True))
                return receipt(_merge(
                    conn, row, target_canonical_id, selected=selected, manual_release_choice=True,
                ))
        if action == "link_alias":
            return receipt(_link_review(
                conn, row, target_canonical_id, target_provider, target_catalog_id,
                research_catalog_id, override_exclusions,
                manual_release_choice=manual_release_choice,
            ))
        if action == "merge":
            # Only the single-review endpoint can consent to a manual exception,
            # and only for the exact ID in the revision checked under this lock.
            individual_choice = None
            if individual and expected_choice_revision is not None and target_canonical_id is None:
                if research_catalog_id is None and target_provider and target_catalog_id:
                    individual_choice = (target_provider, target_catalog_id)
                elif research_catalog_id and target_provider is None and target_catalog_id is None:
                    individual_choice = (row["target_provider"], research_catalog_id)
            return receipt(_resolve_choice(
                conn,
                row,
                target_canonical_id,
                target_provider,
                target_catalog_id,
                research_catalog_id,
                allow_aliases,
                primary_overrides,
                override_exclusions,
                individual_choice=individual_choice,
            ))
        if action == "keep_separate":
            if row["reason"] in PAIR_AUDIT_REASONS and expected_choice_revision is None:
                raise ReviewConflict("Refresh the review before excluding recordings.")
            candidate = None
            if expected_choice_revision is not None:
                _review_source_map(conn, row)
                candidate = _research_candidate(row)
            if expected_research_catalog_id is not _UNSET:
                candidate = _research_candidate(row)
                if expected_research_catalog_id != (candidate["catalog_id"] if candidate else None):
                    raise ReviewConflict(RESEARCH_CHANGED)
            return _keep_separate(conn, row, candidate)
        if action == "skip":
            return _skip(conn, row)
        raise ReviewRejected(NOT_PENDING_MESSAGE)


def _link_choices(row):
    choices = _original_ids(row)
    if suggestion := _research_candidate(row):
        if key := _identity(suggestion, row["target_provider"]):
            choices.add(key)
    return choices


def _require_active_link_source(source):
    if source["status"] != "active":
        raise ReviewConflict("Only an active source recording can be linked.")


def _check_owned_link(conn, row, target, selected, *, override_exclusions, pending_index=None):
    """Validate an owned Link without applying the separate Bind and slot guards."""
    source = _review_source_map(conn, row)
    _require_active_link_source(source)
    canonical = row["canonical_id"]
    if not target or target == canonical:
        raise ReviewRejected("Choose two different releases.")
    owned = _link_choices(row) & _active_identities(conn, target)
    if not owned:
        raise ReviewConflict("This release no longer owns a candidate in this review.")
    if selected is not None and selected not in owned:
        raise ReviewConflict("This candidate's catalog ownership changed.")
    for key in owned:
        _require_recording_owner(conn, key, target)
    gid = _group_id(conn, canonical)
    if gid and _group_id(conn, target) == gid:
        if override_exclusions:
            raise ReviewConflict("An existing link cannot override exclusions.")
        if selected is None and len(owned) != 1:
            raise ReviewConflict("Select the exact catalog recording to confirm.")
        key = selected or next(iter(owned))
        return key, _check_link_confirmation(conn, row, target, key, pending_index=pending_index)
    if row["reason"] in CATALOG_HEAL_REASONS:
        for choice in [*_candidates(row["candidates_json"]), _research_candidate(row)]:
            if choice and _identity(choice, row["target_provider"]) in owned:
                _check_healing_choice(conn, row, choice, target)
    # The final group mutation also checks these under its lock. Page previews
    # have the same inputs in memory, including both groups' other releases.
    _require_link_idle(conn)
    if any(_track_source_type(conn, cid) == "local"
           for cid in _review_group_ids(conn, canonical, target)):
        raise ReviewConflict("Local files cannot be linked.")
    return None


def _check_remote_link(conn, row, source, key, *, pending_index=None):
    provider, catalog = key
    if row["reason"] in AUDIT_REASONS:
        raise ReviewConflict("This recording no longer has a library owner.")
    if provider != row["target_provider"]:
        raise ReviewRejected("Choose a recording on this review's target provider.")
    _require_active_link_source(source)
    if source["source_type"] == "local":
        raise ReviewConflict("Local files cannot be linked.")
    _require_link_idle(conn)
    owners = _lookup_provider_catalog_rows(conn, provider, catalog)
    if owners and (
        len(owners) != 1 or owners[0]["canonical_id"] != row["canonical_id"]
        or owners[0]["status"] != "needs_review"
    ):
        raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    slot = _review_slot(conn, row["canonical_id"], provider)
    if slot and slot["status"] == "needs_review" and not _disposable_lookup_slot(
        conn, slot, row, choices=_link_choices(row), pending_index=pending_index
    ):
        raise ReviewConflict("A protected mapping or another pending review uses this slot.")


def _write_manual_binding(conn, canonical, selected, key, now, slot=None):
    provider, catalog_id = key
    selected = dict(selected)
    selected.pop("apple_cloud_status", None)  # Review payloads cannot attest to library origin.
    raw_payload = json.dumps(
        {**selected, "provider": provider, "canonical_id": canonical, "origin": "manual_review"},
        sort_keys=True,
    )
    if slot is None:
        return conn.execute(
            """
            INSERT INTO track_provider_map (
                canonical_id, provider, catalog_id, library_item_id, match_tier,
                match_confidence, status, raw_json, updated_at
            ) VALUES (?, ?, ?, NULL, 'manual', 1.0, 'active', ?, ?)
            """,
            (canonical, provider, catalog_id, raw_payload, now),
        ).lastrowid
    conn.execute(
        """
        UPDATE track_provider_map
        SET catalog_id = ?, match_tier = 'manual', match_confidence = 1.0,
            status = 'active', raw_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (catalog_id, raw_payload, now, slot["id"]),
    )
    return slot["id"]


def _create_release(conn, selected, key, now):
    target = str(uuid.uuid4())
    conn.execute("INSERT INTO tracks(canonical_id,source_type) VALUES(?,'catalog')", (target,))
    binding_id = _write_manual_binding(conn, target, selected, key, now)
    _refresh_primary_metadata(conn, target, now)
    return target, binding_id


def _link_review(conn, row, target, provider, catalog, research_id, override_exclusions, *,
                 manual_release_choice=False):
    canonical, review_id = row["canonical_id"], row["review_id"]
    choices = _link_choices(row)
    selected = None
    consumed = set()
    if target is not None:
        if research_id is not None:
            raise ReviewRejected("Choose one release to link.")
        identity = (provider, catalog) if provider is not None or catalog is not None else None
        confirmation = _check_owned_link(
            conn, row, target, identity, override_exclusions=override_exclusions
        )
        if confirmation:
            key, _ = confirmation
            now = utcnow()
            receipt = _clear_provisional_review_map(conn, row, now, manual=False, choices=choices)
            resolution = confirm_review_fallback(conn, canonical, key[0], target, key[1], review_id)
            resolution["provisional_slot"] = receipt
            _mark(conn, review_id, canonical, resolution, now)
            return {"review_id": review_id, "status": "resolved", **resolution}
        consumed = reciprocal_pair_review_ids(conn, canonical, target)
    else:
        source = _review_source_map(conn, row)
        _require_active_link_source(source)
        if research_id is not None:
            selected = _research_candidate(row)
            if (provider is not None or catalog is not None or not selected
                    or selected["catalog_id"] != research_id):
                raise ReviewConflict(RESEARCH_CHANGED)
        else:
            selected = next((
                c for c in _candidates(row["candidates_json"])
                if _identity(c, row["target_provider"]) == (provider, catalog)
            ), None)
        if not selected or not (key := _identity(selected, row["target_provider"])):
            raise ReviewRejected("Choose a catalog recording to link.")
        if blocked := _catalog_choice_block(row, key):
            raise ReviewConflict(blocked)
        if _payload_type(selected) != "catalog":
            raise ReviewConflict(
                "Only streaming catalog recordings can be linked as a new release."
            )
        if row["reason"] in CATALOG_HEAL_REASONS:
            _check_healing_choice(conn, row, selected)
        _check_remote_link(conn, row, source, key)
        catalog_source = (
            (source["source_type"] or "catalog") == "catalog"
            and _copy_origin(source) == "catalog"
            and not _has_origin_conflict(conn, canonical)
        )
        if not manual_release_choice and catalog_source and _release_requirement(
            conn, row, dict(selected, canonical_id=None), source_row=source
        ) != "different":
            raise ReviewConflict("This candidate matches the same release; bind it instead.")

    now = utcnow()
    receipt = _clear_provisional_review_map(
        conn, row, now, manual=False, choices=choices, ignore_review_ids=consumed,
    )
    if selected:
        if _lookup_provider_catalog_rows(conn, *key):
            raise ReviewConflict(OWNED_CATALOG_MESSAGE)
        target, binding_id = _create_release(conn, selected, key, now)
    # With the new binding in place the standard link history captures every
    # overridden exclusion (including sibling aliases) for transactional undo.
    resolution = link_canonical_aliases(
        conn, canonical, target, review_id=review_id, override_exclusions=override_exclusions,
    )
    resolution["provisional_slot"] = receipt
    if selected:
        resolution.update(
            created_canonical_id=target, created_binding_id=binding_id,
            target_provider=key[0], target_catalog_id=key[1],
        )
        for pending in conn.execute(
            "SELECT * FROM review_queue WHERE status='pending' AND review_id!=?", (review_id,)
        ).fetchall():
            candidates = _candidates(pending["candidates_json"])
            matches = [c for c in candidates if _identity(c, pending["target_provider"]) == key]
            if matches:
                for candidate in matches:
                    candidate["canonical_id"] = target
                conn.execute(
                    "UPDATE review_queue SET candidates_json=? WHERE review_id=?",
                    (json.dumps(candidates, sort_keys=True), pending["review_id"]),
                )
    _mark(conn, review_id, canonical, resolution, now)
    return {"review_id": review_id, "status": "resolved", **resolution}


def _split_provider(conn, row, provider):
    old = row["canonical_id"]
    if provider not in _PROVIDER_NAMES:
        raise ReviewRejected("Choose a provider to split.")
    source_type = _track_source_type(conn, old)
    if source_type == "local":
        raise ReviewConflict("Local files cannot be split.")
    # This legacy split copies one owner type to both sides and closes the hold.
    _check_binding_conflict(conn, old)
    _check_pending_writes(conn, old, old)
    if conn.execute(
        """SELECT 1 FROM playlist_items i
           WHERE i.canonical_id=? AND (
               json_extract(i.provider_item_meta_json,'$.ytm_video_swap') IS NOT NULL
               OR EXISTS (SELECT 1 FROM pending_playlist_writes w
                          WHERE w.provider=? AND w.scope='playlist:' || i.playlist_id)
           )""", (old, provider),
    ).fetchone():
        raise ReviewConflict("Wait for the pending playlist changes to be reconciled.")
    primaries = {
        item["provider"]: item for item in _active_maps(conn, old) if item["id"] > 0
    }
    if provider not in primaries or len(primaries) < 2:
        raise ReviewRejected("A split requires two active primary bindings.")
    moved = {key for key in _active_identities(conn, old) if key[0] == provider}
    if any(len(_lookup_provider_catalog_rows(conn, *key)) != 1 for key in moved):
        raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    target, now = str(uuid.uuid4()), utcnow()
    conn.execute(
        "INSERT INTO tracks(canonical_id,source_type) VALUES(?,?)", (target, source_type)
    )
    split_sync_state(conn, old, target, provider, now)
    conn.execute(
        "UPDATE track_provider_map SET canonical_id=?, match_tier='manual', "
        "match_confidence=1.0, status='active', updated_at=? WHERE id=?",
        (target, now, primaries[provider]["id"]),
    )
    conn.execute(
        "UPDATE track_provider_aliases SET canonical_id=?, updated_at=? "
        "WHERE canonical_id=? AND provider=?", (target, now, old, provider),
    )
    reconcile_provider_fallbacks(conn, old, provider, now)
    # A side can lack a provider even before the split. A later lookup
    # must not turn that provider's earlier absence into removal evidence.
    conn.executemany(
        "INSERT OR IGNORE INTO split_guards(provider,canonical_id) VALUES(?,?)",
        [(p, old) for p in PROVIDERS if p == provider or p not in primaries]
        + [(p, target) for p in PROVIDERS if p != provider],
    )
    _refresh_primary_metadata(conn, target, now)
    _refresh_primary_metadata(conn, old, now)
    remaining = _active_identities(conn, old)
    for left in moved:
        for right in remaining:
            pair = insert_exclusion(conn, *left, *right, now)
            link_exclusion_review(conn, exclusion_id(conn, pair), row["review_id"], now)
    resolution = {
        "action": "split_provider", "split_provider": provider, "new_canonical_id": target
    }
    _mark(conn, row["review_id"], old, resolution, now)
    # Preserve other pending choices, including comparisons against the moved alias.
    for pending in conn.execute("SELECT * FROM review_queue WHERE status='pending'").fetchall():
        _retarget_candidates(conn, pending, old, target, moved)
        if pending["canonical_id"] == old and pending["source_provider"] == provider:
            source = _object(pending["source_track_json"])
            if isinstance(source, dict) and _identity(source, provider) in moved:
                source["canonical_id"] = target
                conn.execute(
                    "UPDATE review_queue SET canonical_id=?, source_track_json=? WHERE review_id=?",
                    (target, json.dumps(source), pending["review_id"]),
                )
    return {"review_id": row["review_id"], "status": "resolved", **resolution}


def _resolve_choice(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    target: str | None,
    provider: str | None,
    catalog: str | None,
    research_id: str | None,
    allow_aliases: bool,
    primary_overrides: PrimaryOverrides | None,
    override_exclusions: bool,
    *,
    individual_choice: tuple[str, str] | None = None,
) -> dict[str, Any]:
    options = dict(allow_aliases=allow_aliases, override_exclusions=override_exclusions)
    if (allow_aliases or override_exclusions or row["reason"] in PAIR_AUDIT_REASONS) and (
        not target or target.strip() == row["canonical_id"] or target != target.strip()
    ):
        raise ReviewRejected("Choose a different destination track.")
    originals = _candidates(row["candidates_json"])
    proposed = _research_candidate(row)
    identity = (provider or "").strip(), (catalog or "").strip()
    researched_id = _identity(proposed, "") if proposed else None
    if research_id is not None and (
        any(identity) or not researched_id or researched_id[1] != research_id
    ):
        raise ReviewConflict(RESEARCH_CHANGED)
    if any(identity) and identity != researched_id:
        selected = next(
            (c for c in originals if _identity(c, row["target_provider"]) == identity), None
        )
        if selected is None:
            raise ReviewRejected(UNKNOWN_TARGET_MESSAGE)
        if not target:
            return _bind_catalog(conn, row, selected, individual_choice=individual_choice)
        _require_recording_owner(conn, identity, target)
        return _merge(
            conn, row, target, selected=selected, primary_overrides=primary_overrides, **options
        )
    use_research = proposed is not None and (research_id is not None or identity == researched_id)
    if target and not use_research:
        # Older clients identified a displayed candidate group only by its canonical track.
        group = [c for c in originals if c.get("canonical_id") == target]
        # Recheck both the stored group and every ranked ID it now owns. A
        # newly acquired alias may still name a different owner in the queue.
        recording_ids = _original_ids(row) & _active_identities(conn, target)
        recording_ids.update(
            key for c in group if (key := _identity(c, row["target_provider"]))
        )
        for key in recording_ids:
            _require_recording_owner(
                conn, key, target, allow_empty_slot=bool(group) and not (
                    override_exclusions or allow_aliases or row["reason"] in PAIR_AUDIT_REASONS
                ),
            )
        if row["reason"] in PAIR_AUDIT_REASONS and not recording_ids:
            raise ReviewConflict(UNKNOWN_TARGET_MESSAGE)
        if (proposed or allow_aliases or override_exclusions) and not group and not recording_ids:
            raise ReviewConflict("Refresh the review and select the recording to merge.")
        if len(recording_ids) > 1 and _has_origin_conflict(conn, target, whole=True):
            # A research note cannot pick a public alias on behalf of a group-only client.
            raise ReviewConflict("Select the exact recording to merge.")
        use_research = researched_id is not None and researched_id in recording_ids
    if proposed and use_research:
        if _research_target(conn, row, proposed, **options) != target:
            raise ReviewConflict(RESEARCH_CHANGED)
        if research_id is None:
            # A matching research note can enrich a ranked choice, but must not
            # silently authorize a Bind that the ranked evidence wouldn't allow.
            source_type = _copy_origin(_review_source_map(conn, row))
            for original in originals:
                if _identity(original, row["target_provider"]) != researched_id:
                    continue
                ranked = dict(original, canonical_id=target)
                _describe_candidate(conn, row, ranked, source_type)
                if ranked["requires_alias_link"] or (
                    ranked.get("individual_bind_only") and individual_choice != researched_id
                ):
                    raise ReviewConflict("Choose the ranked or researched recording individually.")
        if target is None:
            return _bind_catalog(conn, row, proposed, individual_choice=individual_choice)
        return _merge(conn, row, target, research=proposed,
                      primary_overrides=primary_overrides, **options)
    return _merge(conn, row, target, primary_overrides=primary_overrides, **options)


def _require_recording_owner(
    conn: sqlite3.Connection,
    identity: tuple[str, str],
    target: str,
    *,
    allow_empty_slot: bool = False,
) -> None:
    owners = _lookup_provider_catalog_rows(conn, *identity)
    if allow_empty_slot and not owners:
        # Legacy reviews can explicitly name a canonical track with no provider slot yet.
        slot = conn.execute(
            "SELECT 1 FROM track_provider_map WHERE canonical_id=? AND provider=?",
            (target, identity[0]),
        ).fetchone()
        if slot is None:
            return
    if len(owners) != 1 or owners[0]["canonical_id"] != target or owners[0]["status"] != "active":
        raise ReviewConflict("This candidate's catalog ownership changed.")


def _check_created_release_unused(conn, review_id, decision):
    cid = decision["created_canonical_id"]
    _check_pending_writes(conn, cid, cid)
    bindings = conn.execute(
        "SELECT * FROM track_provider_bindings WHERE canonical_id=?", (cid,)
    ).fetchall()
    if (len(bindings) != 1 or bindings[0]["id"] != decision["created_binding_id"]
            or bindings[0]["provider"] != decision["target_provider"]
            or bindings[0]["catalog_id"] != decision["target_catalog_id"]
            or bindings[0]["status"] != "active" or bindings[0]["library_item_id"] is not None
            or bindings[0]["match_tier"] != "manual"):
        raise ReviewConflict("Cannot undo because the new release's provider bindings changed.")
    # Retain tombstones, conflict holds, and snapshot/pending playlist receipts too.
    if conn.execute("""
        SELECT 1 FROM likes WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM playlist_items WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM like_fallback_claims
            WHERE logical_canonical_id=:cid OR binding_canonical_id=:cid
        UNION ALL SELECT 1 FROM pending_like_sources WHERE binding_canonical_id=:cid
        UNION ALL SELECT 1 FROM shared_like_resolutions WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM routine_like_conflicts WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM routine_like_absences WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM contradicted_like_receipts WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM recording_events WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM split_guards WHERE canonical_id=:cid
        UNION ALL SELECT 1 FROM sync_snapshots WHERE instr(snapshot_json, :cid)
        UNION ALL SELECT 1 FROM pending_playlist_writes WHERE instr(entries_json, :cid)
    """, {"cid": cid}).fetchone():
        raise ReviewConflict("Cannot undo because Likes or playlists now use the new release.")
    if conn.execute("""
        SELECT 1 FROM review_queue WHERE review_id!=:rid
        AND (canonical_id=:cid OR instr(source_track_json,:cid) OR instr(candidates_json,:cid)
             OR instr(research_json,:cid) OR instr(resolution_json,:cid))
    """, {"cid": cid, "rid": review_id}).fetchone():
        raise ReviewConflict("Cannot undo because another review references the new release.")


def _undo_revision(row: sqlite3.Row) -> str:
    saved = [row[k] for k in ("review_id", "status", "resolved_at", "resolution_json")]
    return hashlib.sha256(json.dumps(saved).encode()).hexdigest()


def _pending_ids(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT review_id FROM review_queue WHERE status='pending'")}


def undo_review(
    db: Database, review_id: str, *, expected_choice_revision: str | None = None,
) -> dict[str, Any]:
    with ExitStack() as stack, db.transaction(immediate=True) as conn:
        row = _lock_review(conn, review_id)
        if expected_choice_revision is not None and expected_choice_revision != _undo_revision(row):
            raise ReviewConflict("The saved decision changed. Refresh before undoing it.")
        before = _pending_ids(conn)
        _claim_undo(conn, review_id)
        resolution = _object(row["resolution_json"])
        action = resolution.get("action") if isinstance(resolution, dict) else None
        if action == "link_alias" and resolution.get("confirmed_existing_link"):
            stack.enter_context(_merge_job_lock(db))
            target = resolution["target_canonical_id"]
            _review_source_map(conn, row)
            _check_pending_writes(conn, row["canonical_id"], target)
            _require_recording_owner(
                conn, (resolution["target_provider"], resolution["target_catalog_id"]), target,
            )
            undo_review_fallback(conn, row["canonical_id"], review_id, resolution)
            _restore_provisional_review_map(conn, row, resolution)
        elif action == "link_alias":
            stack.enter_context(_merge_job_lock(db))
            # Undo may be initiated through a reciprocal review resolved by the same link.
            cleared = conn.execute("""
                SELECT * FROM review_queue WHERE status='resolved' AND json_valid(resolution_json)
                  AND json_extract(resolution_json,'$.action')='link_alias'
                  AND json_extract(resolution_json,'$.history_id')=?
                  AND (json_type(resolution_json,'$.provisional_slot')='object'
                       OR json_type(resolution_json,'$.created_canonical_id')='text')
            """, (resolution.get("history_id"),)).fetchall()
            created = None
            for decision in cleared:
                receipt = _object(decision["resolution_json"])
                if created := receipt.get("created_canonical_id"):
                    _check_created_release_unused(conn, decision["review_id"], receipt)
                    break
            undo_link_alias(conn, review_id, resolution)
            if created:
                conn.execute("DELETE FROM tracks WHERE canonical_id=?", (created,))
            for decision in cleared:
                _restore_provisional_review_map(
                    conn, decision, _object(decision["resolution_json"])
                )
        if action in {"merge", "auto_heal"} and resolution.get("replacement"):
            stack.enter_context(_merge_job_lock(db))
            undo_replacement(conn, resolution["replacement"])
        elif action == "merge":
            raise ReviewRejected(MERGE_UNDO_MESSAGE)
        if action == "split_provider":
            raise ReviewRejected("A split cannot be undone.")
        if action == "apple_origin_correction":
            raise ReviewRejected("The review queue cannot undo an Apple origin correction.")
        if action == "slot_filled":
            raise ReviewRejected(SLOT_FILLED_UNDO_MESSAGE)
        if action == "keep_separate" and isinstance(resolution, dict):
            _unlink_pairs(conn, resolution.get("excluded_pairs"), review_id)
            _restore_provisional_review_map(conn, row, resolution)
        conn.execute(
            """
            UPDATE review_queue
            SET status = 'pending', resolution_json = NULL, resolved_at = NULL
            WHERE review_id = ?
            """,
            (review_id,),
        )
        changed = _pending_ids(conn) - before
    result = {"review_id": review_id, "status": "pending"}
    if len(changed) > 1:
        result["changed_review_ids"] = sorted(changed)
    return result


def _claim_pending(conn: sqlite3.Connection, review_id: str) -> None:
    cursor = conn.execute(
        """
        UPDATE review_queue
        SET created_at = created_at
        WHERE review_id = ? AND status = 'pending'
        """,
        (review_id,),
    )
    if cursor.rowcount != 1:
        raise ReviewConflict(ALREADY_CLAIMED_MESSAGE)


def _claim_undo(conn: sqlite3.Connection, review_id: str) -> None:
    cursor = conn.execute(
        """
        UPDATE review_queue
        SET created_at = created_at
        WHERE review_id = ? AND status IN ('resolved', 'skipped')
        """,
        (review_id,),
    )
    if cursor.rowcount != 1:
        raise ReviewConflict(ALREADY_CLAIMED_MESSAGE)


def _review_source_map(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    source_payload = _object(row["source_track_json"])
    if not isinstance(source_payload, dict):
        raise ReviewRejected(MISSING_SOURCE_MESSAGE)
    source_provider = str(source_payload.get("provider") or row["source_provider"])
    source_catalog = source_payload.get("catalog_id")
    if not isinstance(source_catalog, str) or not source_catalog:
        raise ReviewRejected(MISSING_SOURCE_MESSAGE)
    source_rows = _lookup_provider_catalog_rows(conn, source_provider, source_catalog)
    if not source_rows:
        raise ReviewConflict(MISSING_SOURCE_MESSAGE)
    if len(source_rows) > 1:
        raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    if (source_rows[0]["canonical_id"] != row["canonical_id"]
            or source_provider != row["source_provider"]):
        raise ReviewConflict("The source recording's catalog ownership changed.")
    if source_rows[0]["status"] != "active" and _apple_cloud_status(
        source_provider, _object(source_rows[0]["raw_json"])
    ):
        # A legacy merge may otherwise promote its inactive source to active.
        raise ReviewConflict("An inactive Apple Music upload cannot be used for this choice.")
    return source_rows[0]


def _merge(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    target_canonical_id: str | None,
    *, research: dict[str, Any] | None = None, selected=None, allow_aliases: bool = False,
    primary_overrides: PrimaryOverrides | None = None,
    override_exclusions: bool = False,
    manual_release_choice: bool = False,
) -> dict[str, Any]:
    target = (target_canonical_id or "").strip()
    if not target:
        raise ReviewRejected(MISSING_TARGET_MESSAGE)
    if not _target_allowed(conn, target, _candidates(row["candidates_json"])):
        raise ReviewRejected(UNKNOWN_TARGET_MESSAGE)
    source_row = _review_source_map(conn, row)
    source_provider, source_catalog = source_row["provider"], source_row["catalog_id"]
    old = str(source_row["canonical_id"])
    now = utcnow()
    moved_identities: set[tuple[str, str]] = {(source_provider, source_catalog)}
    old_dropped = False
    overridden = []
    if old != target:
        target_key = _identity(research or selected or {}, row["target_provider"])
        if not research and not selected:
            owned = _active_identities(conn, target)
            # Older clients select a whole group. Never let ordering choose
            # between private and public IDs when the selection is ambiguous.
            matched = owned & _original_ids(row)
            if len(matched) == 1:
                target_key = next(iter(matched))
            selected = next((
                c for c in _candidates(row["candidates_json"])
                if c.get("canonical_id") == target or _identity(c, row["target_provider"]) in owned
            ), None)
        if not manual_release_choice and _release_requirement(
            conn, row, dict(research or selected or {}, canonical_id=target), source_row=source_row
        ) == "different" and not _confirmed_choice(
            conn, row, research or selected, target, source_row=source_row
        ):
            # A linked-release exclusion also precludes the suggested group link.
            _check_sibling_exclusions(conn, target, _source_identities(conn, row))
            raise ReviewConflict(
                "Different releases must be linked as aliases rather than merged into one track."
            )
        moving = _checked_merge_maps(
            conn, row, source_row, target, target_key, allow_aliases=allow_aliases,
            override_exclusions=override_exclusions,
        )
        moved_identities = {(m["provider"], m["catalog_id"]) for m in moving}
        if override_exclusions:
            overridden = _override_exclusions(
                conn, moved_identities, _active_identities(conn, target)
            )
        if allow_aliases or override_exclusions or row["reason"] in PAIR_AUDIT_REASONS:
            for slot in _retiring_slots(conn, row, source_row):
                conn.execute("DELETE FROM track_provider_map WHERE id=?", (slot["id"],))
        old_dropped = _move_bindings(conn, moving, old, target, now, primary_overrides)
    else:
        _check_catalog_bind(conn, source_row)
        _check_sibling_exclusions(conn, target, moved_identities)
        conn.execute(
            """
            UPDATE track_provider_map
            SET match_tier = 'manual', match_confidence = 1.0, status = 'active', updated_at = ?
            WHERE id = ?
            """,
            (now, source_row["id"]),
        )
        reconcile_provider_fallbacks(conn, target, source_provider, now)
    resolution = {
        "action": "merge",
        "target_canonical_id": target,
        "previous_canonical_id": old,
        "source_provider": source_provider,
        "source_catalog_id": source_catalog,
    }
    if primary_overrides is not None:
        resolution["primary_overrides"] = primary_overrides
    if overridden:
        resolution["overridden_exclusions"] = overridden
    exact = research or (selected if manual_release_choice else None)
    if exact:
        resolution.update(
            target_provider=exact["provider"], target_catalog_id=exact["catalog_id"]
        )
    _mark(conn, str(row["review_id"]), target, resolution, now)
    _auto_resolve_pair(
        conn,
        row,
        moved_identities,
        old,
        target,
        now,
        old_dropped=old_dropped,
    )
    if exact and not old_dropped and old != target:
        _retire_researched_lookup_slot(conn, row, target, exact)
    return {
        "review_id": row["review_id"],
        "status": "resolved",
        "action": "merge",
        "canonical_id": target,
    }


def _keep_separate(
    conn: sqlite3.Connection, row: sqlite3.Row, research: dict[str, Any] | None
) -> dict[str, Any]:
    source = _object(row["source_track_json"])
    if not isinstance(source, dict):
        raise ReviewRejected(MISSING_SOURCE_MESSAGE)
    source_provider = str(source.get("provider") or row["source_provider"])
    source_catalog = source.get("catalog_id")
    if not isinstance(source_catalog, str) or not source_catalog:
        raise ReviewRejected(MISSING_SOURCE_MESSAGE)
    now = utcnow()
    pairs: list[dict[str, str]] = []
    choices = _original_ids(row)
    if research:
        choices.add((research["provider"], research["catalog_id"]))
    choices.discard((source_provider, source_catalog))
    sources = {(source_provider, source_catalog)}
    targets = choices.copy()
    if row["reason"] in PAIR_AUDIT_REASONS:
        sources = _active_identities(conn, row["canonical_id"])
        for key in choices:
            owners = _lookup_provider_catalog_rows(conn, *key)
            if len(owners) == 1 and owners[0]["status"] == "active":
                targets.update(_active_identities(conn, owners[0]["canonical_id"]))
        targets -= sources
    members = group_track_ids(conn, row["canonical_id"])
    if len(members) > 1 and any(
        targets & _active_identities(conn, cid) for cid in members
    ):
        raise ReviewConflict("These releases are linked. Unlink them before keeping them separate.")
    for left, right in sorted({canonical_pair(*a, *b) for a in sources for b in targets}):
        pair = insert_exclusion(conn, *left, *right, now)
        found = exclusion_id(conn, pair)
        if found is not None:
            link_exclusion_review(conn, found, str(row["review_id"]), now)
        pairs.append(
            {
                "provider_a": left[0],
                "catalog_id_a": left[1],
                "provider_b": right[0],
                "catalog_id_b": right[1],
            }
        )
    receipt = _clear_provisional_review_map(conn, row, now, manual=True, choices=choices)
    resolution = {"action": "keep_separate", "excluded_pairs": pairs, "provisional_slot": receipt}
    _mark(conn, str(row["review_id"]), row["canonical_id"], resolution, now)
    return {"review_id": row["review_id"], "status": "resolved", "action": "keep_separate"}


def _skip(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    now = utcnow()
    canonical = row["canonical_id"]
    _mark(
        conn,
        str(row["review_id"]),
        canonical if isinstance(canonical, str) else None,
        {"action": "skip"},
        now,
    )
    return {"review_id": row["review_id"], "status": "skipped", "action": "skip"}


def _lookup_provider_catalog_rows(
    conn: sqlite3.Connection, provider: str, catalog_id: str
) -> list[sqlite3.Row]:
    if isinstance(conn, _ReviewPage):
        return list(conn.owners[provider, catalog_id])
    return list(
        conn.execute(
            """
            SELECT m.id, canonical_id, m.provider, m.catalog_id, m.status, m.library_item_id,
                   t.source_type, m.raw_json
            FROM track_provider_bindings m JOIN tracks t USING (canonical_id)
            WHERE provider = ? AND catalog_id = ?
            """,
            (provider, catalog_id),
        )
    )


def _active_maps(conn: sqlite3.Connection, canonical: str) -> list[sqlite3.Row]:
    if isinstance(conn, _ReviewPage):
        return list(conn.active[canonical])
    return list(
        conn.execute(
            """
            SELECT id, canonical_id, provider, catalog_id, library_item_id, raw_json
            FROM track_provider_bindings
            WHERE canonical_id = ?
              AND status = 'active'
              AND catalog_id IS NOT NULL
              AND catalog_id != ''
            """,
            (canonical,),
        )
    )


def _active_identities(conn: sqlite3.Connection, canonical: str) -> set[tuple[str, str]]:
    return {(m["provider"], m["catalog_id"]) for m in _active_maps(conn, canonical)}


def _maps_moving_with_source(
    conn: sqlite3.Connection, old: str, source_row: sqlite3.Row
) -> list[sqlite3.Row]:
    """Active catalog rows on ``old``, always including the review's source row."""
    rows = _active_maps(conn, old)
    if all(int(row["id"]) != int(source_row["id"]) for row in rows):
        rows.append(source_row)
    return rows


def _blocking_exclusions(conn, source, destination):
    blocked = []
    for a in sorted(source):
        for b in sorted(destination):
            pair = canonical_pair(*a, *b)
            found = (conn.exclusions.get(pair, {}).get("id") if isinstance(conn, _ReviewPage)
                     else exclusion_id(conn, pair))
            if found is not None:
                left, right = pair
                blocked.append({
                    "exclusion_id": found,
                    "provider_a": left[0], "catalog_id_a": left[1],
                    "provider_b": right[0], "catalog_id_b": right[1],
                })
    return blocked


def _override_exclusions(conn, source, destination):
    blocked = _blocking_exclusions(conn, source, destination)
    if not blocked:
        raise ReviewConflict("The exclusion changed. Refresh before changing bindings.")
    # manual_exclusion_reviews links cascade with their specific exclusion.
    conn.executemany("DELETE FROM manual_exclusions WHERE id=?",
                     [(item["exclusion_id"],) for item in blocked])
    return blocked


def _check_sibling_exclusions(conn, destination, moving):
    # The merge override applies only to exclusions shown for the two exact tracks.
    # A sibling's provider slots do not collide, but its exclusions still apply.
    if isinstance(conn, _ReviewPage):
        siblings = {key for cid in _review_group_ids(conn, destination) - {destination}
                    for key in _active_identities(conn, cid)}
    else:
        siblings = {(p, key) for _, p, key in sibling_identities(conn, [destination])}
    if _blocking_exclusions(conn, moving, siblings):
        raise ReviewConflict("A Keep separate exclusion covers a linked release. Unlink it first.")


def _check_recording_pairs(
    conn: sqlite3.Connection, source: set[tuple[str, str]], target: set[tuple[str, str]],
    *, allow_aliases: bool = False, override_exclusions: bool = False,
) -> None:
    for provider, catalog in sorted(source):
        for other, other_id in sorted(target):
            if not allow_aliases and provider == other and catalog != other_id:
                raise ReviewConflict(
                    f"This slot already has a different {_PROVIDER_NAMES[provider]} catalog id."
                )
    if not override_exclusions and _blocking_exclusions(conn, source, target):
        raise ReviewConflict("A previous Keep separate decision covers these recordings.")


def _review_slot(conn, canonical, provider):
    if isinstance(conn, _ReviewPage):
        return conn.slots[canonical].get(provider)
    return conn.execute(
        "SELECT * FROM track_provider_map WHERE canonical_id = ? AND provider = ?",
        (canonical, provider),
    ).fetchone()


def _check_destination_slot(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    canonical: str,
    provider: str,
    catalog: str,
    *,
    bind: bool = False,
    allow_aliases: bool = False,
    pending_index=None,
) -> sqlite3.Row | None:
    """Protect every slot that a normal or researched bind/merge would displace."""
    slot = _review_slot(conn, canonical, provider)
    # Only a real active primary can be kept or demoted in an alias collision.
    # An active alias on this service says nothing about its inactive primary.
    if slot is None:
        return slot
    if slot["status"] == "active" and slot["catalog_id"]:
        if allow_aliases:
            kind = _track_source_type(conn, canonical)
            if _binding_origin(provider, _object(slot["raw_json"]), kind) != kind:
                raise ReviewConflict("An alias merge cannot combine uploads and catalog copies.")
            return slot
        if bind and slot["catalog_id"] == catalog:
            return slot
    name = _PROVIDER_NAMES[provider]
    if slot["library_item_id"] is not None:
        raise ReviewConflict(f"This choice would replace a {name} library item.")
    if not bind and row["reason"] in PAIR_AUDIT_REASONS and _empty_manual_slot(slot):
        return slot
    if not _disposable_lookup_slot(conn, slot, row, pending_index=pending_index):
        raise ReviewConflict(
            f"A protected {name} mapping or another pending review uses this slot."
        )
    return slot


def _empty_unavailable_slot(slot):
    return (
        slot["status"] == "unavailable"
        and slot["catalog_id"] is None and slot["library_item_id"] is None
        and _binding_origin(slot["provider"], _object(slot["raw_json"]), "catalog") == "catalog"
    )


def _empty_manual_slot(slot):
    # Keep separate can leave an empty lookup slot. Its exclusion, checked
    # independently against all recordings, carries the actual decision.
    return slot["match_tier"] == "manual" and _empty_unavailable_slot(slot)


def _retiring_slots(conn, row, source, *, pending_index=None):
    slots = [
        m for m in conn.slots[source["canonical_id"]].values()
        if m["id"] != source["id"] and (m["status"] != "active" or not m["catalog_id"])
    ] if isinstance(conn, _ReviewPage) else conn.execute(
        "SELECT * FROM track_provider_map WHERE canonical_id=? AND id!=? "
        "AND (status!='active' OR coalesce(catalog_id,'')='')",
        (source["canonical_id"], source["id"]),
    ).fetchall()
    for slot in slots:
        if _empty_manual_slot(slot):
            continue
        if not _disposable_lookup_slot(
            conn, slot, row, retiring=True, pending_index=pending_index
        ) and not (
            _direct_placeholder(slot) and slot["raw_json"] is None
        ):
            raise ReviewConflict("A protected or provisional recording needs review first.")
    return slots


def _has_origin_conflict(conn, cid, *, selected=None, whole=False):
    """Check the selected physical ID as well as any owner-wide holds.

    Direct library merges and ambiguous legacy selections act on the whole
    release. A different release in the same recording group is never included.
    """
    if isinstance(conn, _ReviewPage) and not selected and not whole:
        return cid in conn.origin_conflicts
    kind = _track_source_type(conn, cid)
    for binding in _active_maps(conn, cid):
        provider, raw = binding["provider"], _object(binding["raw_json"])
        origin = _binding_origin(provider, raw, kind)
        if _owner_conflict(kind, provider, raw, origin) or (
            origin != kind and (whole or selected == (provider, binding["catalog_id"]))
        ):
            return True
    return False


def _check_catalog_tracks(
    conn, old: str, target: str, *, source=None, target_key: tuple[str, str] | None = None,
) -> None:
    kinds = {_track_source_type(conn, cid) for cid in (old, target)}
    if "local" in kinds:
        raise ReviewConflict("Local files cannot be merged.")
    if (len(kinds) > 1
            # Legacy merges also move the named source when it is currently inactive.
            or (source is not None and _copy_origin(source) not in kinds)
            # Every active source binding moves, including aliases. An unrelated
            # private destination binding may stay in place on its existing owner.
            or _has_origin_conflict(conn, old, whole=True)
            or _has_origin_conflict(conn, target, selected=target_key, whole=target_key is None)):
        raise ReviewConflict(
            "Uploads cannot be merged with streaming catalog tracks. Link them as aliases instead."
        )
    if "upload" in kinds:
        left_albums = [a for a in _release_albums(conn, old) if normalize_album(a)]
        right_albums = [a for a in _release_albums(conn, target) if normalize_album(a)]
        # A file without an album has none on either service.
        if bool(left_albums) != bool(right_albums) or any(
            distinct_albums(a, b) for a in left_albums for b in right_albums
        ):
            raise ReviewConflict("Different upload releases must be linked as aliases.")


def _check_catalog_bind(conn, source):
    origin = _copy_origin(source)
    if (source["source_type"] == "upload" or origin == "upload"
            or _has_origin_conflict(conn, source["canonical_id"])):
        raise ReviewConflict(
            "Streaming catalog recordings must be linked as aliases to an upload track "
            "rather than bound directly."
        )
    if source["source_type"] == "local" or origin == "local":
        raise ReviewConflict("Local files cannot be bound to catalog recordings.")


def _checked_merge_maps(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    source: sqlite3.Row,
    target: str,
    target_key: tuple[str, str] | None,
    *,
    allow_aliases: bool = False,
    override_exclusions: bool = False,
    pending_index=None,
) -> list[sqlite3.Row]:
    _check_catalog_tracks(
        conn, source["canonical_id"], target, source=source, target_key=target_key,
    )
    if allow_aliases or override_exclusions or row["reason"] in PAIR_AUDIT_REASONS:
        if _live_running(conn):
            raise ReviewConflict("Refresh this review after the live sync finishes.")
        _check_pending_writes(conn, source["canonical_id"], target)
        if source["status"] != "active":
            raise ReviewConflict("Only active recordings can be merged here.")
        _retiring_slots(conn, row, source, pending_index=pending_index)
    moving = _maps_moving_with_source(conn, source["canonical_id"], source)
    identities = {(m["provider"], m["catalog_id"]) for m in moving}
    destination = _active_identities(conn, target)
    _check_sibling_exclusions(conn, target, identities)
    _check_recording_pairs(conn, identities, destination, allow_aliases=allow_aliases,
                           override_exclusions=override_exclusions)
    for provider, catalog in identities:
        if len(_lookup_provider_catalog_rows(conn, provider, catalog)) != 1:
            raise ReviewConflict(OWNED_CATALOG_MESSAGE)
        _check_destination_slot(
            conn, row, target, provider, catalog, allow_aliases=allow_aliases,
            pending_index=pending_index,
        )
    # Playlist rows move as a unit. A handle for a library-backed recording that
    # stays behind would then be attached to the wrong canonical track.
    retained = next((
        m for m in conn.slots[source["canonical_id"]].values()
        if m["id"] != source["id"] and m["library_item_id"] is not None
        and (m["status"] != "active" or not m["catalog_id"])
        and (source["canonical_id"], m["provider"]) in conn.handles
    ), None) if isinstance(conn, _ReviewPage) else conn.execute(
        """
        SELECT m.provider FROM track_provider_map m
        WHERE m.canonical_id = ? AND m.id != ? AND m.library_item_id IS NOT NULL
          AND (m.status != 'active' OR COALESCE(m.catalog_id, '') = '')
          AND EXISTS (
              SELECT 1 FROM playlist_items i JOIN playlist_item_provider_map h
                ON h.playlist_item_id = i.id AND h.provider = m.provider
              WHERE i.canonical_id = m.canonical_id
          )
        LIMIT 1
        """,
        (source["canonical_id"], source["id"]),
    ).fetchone()
    if retained:
        name = _PROVIDER_NAMES[retained["provider"]]
        raise ReviewConflict(
            f"A {name} playlist item still needs the recording that would stay behind."
        )
    return moving


def _checked_bind_slot(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    source: sqlite3.Row,
    provider: str,
    catalog: str,
    *,
    pending_index=None,
) -> sqlite3.Row | None:
    _check_catalog_bind(conn, source)
    if _live_running(conn):
        raise ReviewConflict("Retry this review after the live sync finishes.")
    if source["status"] != "active":
        raise ReviewConflict("Binding requires an active source recording.")
    canonical = source["canonical_id"]
    if _group_id(conn, canonical):
        # A new exact slot can retire an existing provider fallback.
        _check_pending_writes(conn, canonical, canonical)
    owners = _lookup_provider_catalog_rows(conn, provider, catalog)
    if any(owner["canonical_id"] != canonical for owner in owners):
        raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    if any(_copy_origin(owner) != "catalog" for owner in owners):
        raise ReviewConflict("A private copy cannot be replaced with a catalog recording.")
    _check_sibling_exclusions(conn, canonical, {(provider, catalog)})
    if row["reason"] in CATALOG_HEAL_REASONS:
        _check_recording_pairs(conn, _active_identities(conn, canonical), {(provider, catalog)},
                               allow_aliases=True)
        return source
    _check_recording_pairs(conn, _active_identities(conn, canonical), {(provider, catalog)})
    return _check_destination_slot(
        conn, row, canonical, provider, catalog, bind=True, pending_index=pending_index
    )


def _clear_target_slot(
    conn: sqlite3.Connection,
    source_row: sqlite3.Row,
    target: str,
    source_provider: str,
) -> None:
    slot = conn.execute(
        """
        SELECT id FROM track_provider_map
        WHERE canonical_id = ? AND provider = ? AND id != ?
        """,
        (target, source_provider, source_row["id"]),
    ).fetchone()
    if slot is not None:
        conn.execute("DELETE FROM track_provider_map WHERE id = ?", (slot["id"],))


def _check_pending_writes(conn, old, target):
    if not isinstance(conn, _ReviewPage):
        return check_pending_writes(conn, old, target)
    removals = conn.removals & {old, target}
    writes = conn.writes & {old, target}
    if removals:
        raise ReviewConflict("Wait for pending removals to be reconciled before changing bindings.")
    if writes:
        raise ReviewConflict("Wait for the interrupted Likes write to be verified.")


def _move_bindings(
    conn: sqlite3.Connection, moving: list[sqlite3.Row], old: str, target: str, now: str,
    primary_overrides: PrimaryOverrides | None = None,
) -> bool:
    _check_pending_writes(conn, old, target)
    if conn.execute(
        """
        SELECT 1 FROM recording_group_members WHERE canonical_id=?
    """,
        (old,),
    ).fetchone():
        raise ReviewConflict("Cannot merge away a linked release.")
    if primary_overrides is not None:
        def primaries(cid):
            return {m["provider"]: m["catalog_id"] for m in _active_maps(conn, cid) if m["id"] > 0}

        left, right = primaries(old), primaries(target)
        for provider, catalog in primary_overrides.items():
            if (provider not in left or provider not in right or left[provider] == right[provider]
                    or catalog not in (left[provider], right[provider])):
                raise ReviewRejected("Choose one of the two active primary recordings.")
    promoted = set()
    for item in moving:
        if item["id"] < 0:
            continue  # Existing aliases move together below.
        provider = item["provider"]
        slot = conn.execute(
            "SELECT * FROM track_provider_map WHERE canonical_id=? AND provider=?",
            (target, provider),
        ).fetchone()
        if slot and slot["status"] == "active" and slot["catalog_id"]:
            promote = (primary_overrides or {}).get(provider) == item["catalog_id"]
            primary, alias = (item, slot) if promote else (slot, item)
            conn.execute("DELETE FROM track_provider_map WHERE id=?", (alias["id"],))
            if slot["catalog_id"] == item["catalog_id"]:
                conn.execute(
                    "UPDATE track_provider_map SET library_item_id=coalesce(library_item_id, ?), "
                    "updated_at=? WHERE id=?",
                    (item["library_item_id"], now, slot["id"]),
                )
            else:
                handle = alias["library_item_id"]
                if handle == primary["library_item_id"] and legacy_apple_alias(
                    provider, primary["catalog_id"], alias["catalog_id"], handle
                ):
                    handle = None
                conn.execute(
                    "INSERT INTO track_provider_aliases "
                    "(canonical_id,provider,catalog_id,library_item_id,raw_json) VALUES(?,?,?,?,?)",
                    (
                        target,
                        provider,
                        alias["catalog_id"],
                        handle,
                        alias["raw_json"],
                    ),
                )
            if not promote:
                continue
            promoted.add(provider)
        _clear_target_slot(conn, item, target, provider)
        conn.execute(
            "UPDATE track_provider_map SET canonical_id=?, match_tier='manual', "
            "match_confidence=1.0, status='active', updated_at=? WHERE id=?",
            (target, now, item["id"]),
        )
    conn.execute(
        "UPDATE track_provider_aliases SET canonical_id=?, updated_at=? WHERE canonical_id=?",
        (target, now, old),
    )
    for provider in {m["provider"] for m in moving}:
        reconcile_provider_fallbacks(conn, target, provider, now)
    _merge_likes(conn, old, target, now)
    move_sync_state(conn, old, target, now)
    if promoted:
        _refresh_primary_metadata(conn, target, now, promoted)
    else:
        _backfill_track(conn, old, target, now)
    return _drop_orphan_track(conn, old, target)


def _direct_placeholder(slot: sqlite3.Row) -> bool:
    if (
        slot["match_tier"] != "unmatched"
        or slot["status"] == "active"
        or (slot["catalog_id"] or slot["library_item_id"] is not None)
    ):
        return False
    raw = _object(slot["raw_json"])
    return slot["raw_json"] is None or (
        isinstance(raw, dict)
        and _binding_origin(slot["provider"], raw, "catalog") == "catalog"
        and (raw.get("origin") == "catalog_lookup" or raw in ({}, {"catalog_id": None}))
    )


def _preserve_direct_reviews(conn, old, target, moving, destination, now, decisions):
    """Only the two sides of a confirmed recording pair satisfy a lookup."""
    preserve = set()
    for row in conn.execute(
        "SELECT * FROM review_queue WHERE status='pending' AND canonical_id IN (?,?)",
        (old, target),
    ).fetchall():
        from_source = row["canonical_id"] == old
        own, other = (moving, destination) if from_source else (destination, moving)
        source = _object(row["source_track_json"])
        proposed = _original_ids(row)
        if research := _research_candidate(row):
            proposed.add((research["provider"], research["catalog_id"]))
        if not isinstance(source, dict) or _identity(source, row["source_provider"]) not in own:
            raise ReviewConflict("Resolve the unverified source review before merging.")
        if proposed & other:
            _mark(
                conn, row["review_id"], target,
                {"action": "merge", "auto": True, "previous_canonical_id": old,
                 "target_canonical_id": target, **decisions}, now,
            )
            continue
        provider = row["target_provider"]
        if row["reason"] not in AUDIT_REASONS and any(p == provider for p, _ in other):
            raise ReviewConflict("A pending review needs this provider slot. Resolve it first.")
        if from_source:
            if row["reason"] not in AUDIT_REASONS:
                preserve.add(provider)
            source["canonical_id"] = target
            conn.execute(
                "UPDATE review_queue SET canonical_id=?, source_track_json=? WHERE review_id=?",
                (target, json.dumps(source, sort_keys=True), row["review_id"]),
            )
    return preserve


def merge_tracks(
    db: Database | sqlite3.Connection,
    source_canonical_id: str,
    target_canonical_id: str,
    *,
    allow_aliases: bool = True,
    primary_overrides: PrimaryOverrides | None = None,
    override_exclusions: bool = False,
    expected_bindings: list[tuple[str, str, str, Literal["primary", "alias"]]] | None = None,
) -> dict[str, Any]:
    """Explicit Library merge. Keep destination primaries unless explicitly selected.

    A connection is an already locked, immediate transaction, as in link_canonical_aliases.
    """
    if isinstance(db, Database):
        with _merge_job_lock(db), db.transaction(immediate=True) as conn:
            return merge_tracks(
                conn,
                source_canonical_id,
                target_canonical_id,
                allow_aliases=allow_aliases,
                primary_overrides=primary_overrides,
                override_exclusions=override_exclusions,
                expected_bindings=expected_bindings,
            )
    conn = db
    if type(override_exclusions) is not bool:
        raise ReviewRejected("Use a boolean to override exclusions.")
    if primary_overrides is not None and not allow_aliases:
        raise ReviewRejected("Primary selection requires an alias merge.")
    if (primary_overrides is not None or override_exclusions) and expected_bindings is None:
        raise ReviewConflict("Refresh the library before changing bindings.")
    old, target = source_canonical_id, target_canonical_id
    if old == target:
        raise ReviewRejected("Choose a different destination track.")
    if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
        raise ReviewConflict("A sync or audit is running. Retry after the run.")
    if (
        conn.execute(
            "SELECT count(*) FROM tracks WHERE canonical_id IN (?,?)", (old, target)
        ).fetchone()[0]
        != 2
    ):
        raise ReviewRejected("Both tracks must exist in the library.")
    _check_catalog_tracks(conn, old, target)
    moving = _active_maps(conn, old)
    identities = {(m["provider"], m["catalog_id"]) for m in moving}
    destination = _active_identities(conn, target)
    if expected_bindings is not None and sorted(expected_bindings) != sorted(
        (m["canonical_id"], m["provider"], m["catalog_id"],
         "primary" if m["id"] > 0 else "alias")
        for m in [*moving, *_active_maps(conn, target)]
    ):
        raise ReviewConflict("Provider recordings changed. Refresh the library.")
    _check_sibling_exclusions(conn, target, identities)
    _check_recording_pairs(conn, identities, destination, allow_aliases=allow_aliases,
                       override_exclusions=override_exclusions)
    for key in identities | destination:
        if any(
            r["canonical_id"] not in (old, target) or r["status"] != "active"
            for r in _lookup_provider_catalog_rows(conn, *key)
        ):
            raise ReviewConflict(OWNED_CATALOG_MESSAGE)
    now = utcnow()
    decisions = {}
    if primary_overrides is not None:
        decisions["primary_overrides"] = primary_overrides
    if override_exclusions:
        decisions["overridden_exclusions"] = _override_exclusions(conn, identities, destination)
    preserve = _preserve_direct_reviews(
        conn, old, target, identities, destination, now, decisions
    )
    for slot in conn.execute(
        "SELECT * FROM track_provider_map WHERE canonical_id IN (?,?) "
        "AND (status!='active' OR coalesce(catalog_id,'')='')",
        (old, target),
    ).fetchall():
        if slot["canonical_id"] == target and not any(
            p == slot["provider"] for p, _ in identities
        ):
            continue
        if slot["canonical_id"] == old and slot["provider"] in preserve:
            if slot["status"] != "needs_review" or conn.execute(
                "SELECT 1 FROM track_provider_map WHERE canonical_id=? AND provider=?",
                (target, slot["provider"]),
            ).fetchone():
                raise ReviewConflict("Resolve the conflicting provisional recording first.")
            conn.execute(
                "UPDATE track_provider_map SET canonical_id=? WHERE id=?", (target, slot["id"])
            )
            continue
        # Keep separate leaves an empty manual slot. The actual prohibition
        # is the pair in manual_exclusions, already checked above.
        empty_source = slot["canonical_id"] == old and _empty_unavailable_slot(slot)
        if not empty_source and not _direct_placeholder(slot):
            raise ReviewConflict("A protected or provisional recording needs review first.")
        conn.execute("DELETE FROM track_provider_map WHERE id=?", (slot["id"],))
    _move_bindings(conn, moving, old, target, now, primary_overrides)
    _auto_resolve_pair(conn, None, identities, old, target, now, old_dropped=True)
    return {"canonical_id": target, "previous_canonical_id": old}


def bind_twins(conn: sqlite3.Connection, twin: str, upload: str) -> None:
    """Make an upload and its twin in the Apple library one song, also where they are linked.

    The connection is a locked, immediate transaction. The caller decided that both are
    one file. The upload takes its twin's place among the releases linked to it.
    """
    hand_over_links(conn, twin, upload)
    merge_tracks(conn, twin, upload)


def _merge_likes(conn: sqlite3.Connection, old: str, target: str, now: str) -> None:
    """Fold ``old`` into ``target``. A tombstone wins unless a like is strictly newer."""
    old_like = conn.execute("SELECT * FROM likes WHERE canonical_id = ?", (old,)).fetchone()
    target_like = conn.execute(
        "SELECT * FROM likes WHERE canonical_id = ?", (target,)
    ).fetchone()
    if old_like is None and target_like is None:
        return
    tombs = [
        stamp
        for stamp in (
            _tombstone_at(old_like),
            _tombstone_at(target_like),
        )
        if stamp is not None
    ]
    live = [
        stamp
        for stamp in (_live_stamp(old_like), _live_stamp(target_like))
        if stamp is not None
    ]
    newest_tomb = max(tombs) if tombs else None
    newest_live = max(live) if live else None
    if newest_tomb is not None and (newest_live is None or newest_live <= newest_tomb):
        _write_tombstone(conn, target, newest_tomb, now, target_like is not None)
        if old_like is not None:
            conn.execute("DELETE FROM likes WHERE canonical_id = ?", (old,))
        return
    if old_like is None or _live_stamp(old_like) is None:
        if old_like is not None:
            conn.execute("DELETE FROM likes WHERE canonical_id = ?", (old,))
        return
    liked_at = _earliest(
        old_like["liked_at"] if isinstance(old_like["liked_at"], str) else None,
        target_like["liked_at"]
        if target_like is not None and isinstance(target_like["liked_at"], str)
        else None,
    )
    if target_like is None:
        conn.execute(
            """
            INSERT INTO likes (canonical_id, is_liked, liked_at, updated_at, deleted_at)
            VALUES (?, 1, ?, ?, NULL)
            """,
            (target, liked_at, now),
        )
    else:
        conn.execute(
            """
            UPDATE likes
            SET is_liked = 1, liked_at = ?, updated_at = ?, deleted_at = NULL
            WHERE canonical_id = ?
            """,
            (liked_at, now, target),
        )
    conn.execute("DELETE FROM likes WHERE canonical_id = ?", (old,))


def _tombstone_at(row: sqlite3.Row | None) -> str | None:
    if row is None or row["deleted_at"] is None:
        return None
    deleted = row["deleted_at"]
    return deleted if isinstance(deleted, str) and deleted else None


def _live_stamp(row: sqlite3.Row | None) -> str | None:
    if row is None or row["deleted_at"] is not None or int(row["is_liked"]) != 1:
        return None
    for key in ("updated_at", "liked_at"):
        value = row[key]
        if isinstance(value, str) and value:
            return value
    return ""


def _write_tombstone(
    conn: sqlite3.Connection,
    canonical_id: str,
    deleted_at: str,
    now: str,
    exists: bool,
) -> None:
    if exists:
        conn.execute(
            """
            UPDATE likes
            SET is_liked = 0, deleted_at = ?, updated_at = ?
            WHERE canonical_id = ?
            """,
            (deleted_at, now, canonical_id),
        )
        return
    conn.execute(
        """
        INSERT INTO likes (canonical_id, is_liked, liked_at, updated_at, deleted_at)
        VALUES (?, 0, NULL, ?, ?)
        """,
        (canonical_id, now, deleted_at),
    )


def _refresh_primary_metadata(conn, cid, now, promoted=frozenset()):
    """Prefer promoted metadata, filling gaps only from other active primaries."""
    primaries = [
        row for row in _public_bindings(conn, cid, _storefront(conn)) if not row["is_alias"]
    ]
    primaries.sort(key=lambda row: row["provider"] not in promoted)

    def first(key, default=None):
        return next((row[key] for row in primaries if row[key]), default)

    artist, title, album = (first(key, "") for key in ("artist", "title", "album"))
    features = title_features(artist, title, album)
    codes = {code for row in primaries if (code := normalize_isrc(row["isrc"]))}
    conn.execute(
        """UPDATE tracks SET isrc=?, norm_artist=?, norm_title=?, norm_album=?,
           display_artist=?, display_title=?, display_album=?, duration_ms=?, artwork_url=?,
           updated_at=? WHERE canonical_id=?""",
        (
            codes.pop() if len(codes) == 1 else None,
            normalize_text(features.artist),
            features.norm_title,
            normalize_album(album),
            artist,
            title,
            album,
            first("duration_ms"),
            first("artwork_url"),
            now,
            cid,
        ),
    )


def _backfill_track(conn: sqlite3.Connection, old: str, target: str, now: str) -> None:
    old_track = conn.execute(
        "SELECT isrc, artwork_url FROM tracks WHERE canonical_id = ?", (old,)
    ).fetchone()
    if old_track is None:
        return
    artwork = old_track["artwork_url"] if isinstance(old_track["artwork_url"], str) else None
    conn.execute(
        """
        UPDATE tracks
        SET isrc = COALESCE(NULLIF(tracks.isrc, ''), ?),
            artwork_url = COALESCE(tracks.artwork_url, ?),
            display_artist = COALESCE(NULLIF(tracks.display_artist,''), src.display_artist),
            display_title = COALESCE(NULLIF(tracks.display_title,''), src.display_title),
            display_album = COALESCE(NULLIF(tracks.display_album,''), src.display_album),
            norm_artist = COALESCE(NULLIF(tracks.norm_artist,''), src.norm_artist),
            norm_title = COALESCE(NULLIF(tracks.norm_title,''), src.norm_title),
            norm_album = COALESCE(NULLIF(tracks.norm_album,''), src.norm_album),
            duration_ms = COALESCE(tracks.duration_ms, src.duration_ms),
            updated_at = ?
        FROM tracks src WHERE tracks.canonical_id = ? AND src.canonical_id = ?
        """,
        (old_track["isrc"], sanitize_artwork_url(artwork), now, target, old),
    )


def _drop_orphan_track(conn: sqlite3.Connection, old: str, target: str) -> bool:
    remaining = conn.execute(
        "SELECT 1 FROM track_provider_map WHERE canonical_id = ?", (old,)
    ).fetchone()
    if remaining is not None:
        return False
    conn.execute("DELETE FROM likes WHERE canonical_id = ?", (old,))
    conn.execute(
        """
        UPDATE review_queue
        SET canonical_id = ?
        WHERE canonical_id = ?
        """,
        (target, old),
    )
    conn.execute("DELETE FROM tracks WHERE canonical_id = ?", (old,))
    return True


def _retire_researched_lookup_slot(
    conn: sqlite3.Connection, row: sqlite3.Row, target: str, selected: dict[str, Any]
) -> None:
    """Release only this review's rejected provisional map after normal merge maintenance."""
    old, provider = row["canonical_id"], selected["provider"]
    slot = conn.execute(
        """
        SELECT * FROM track_provider_map
        WHERE canonical_id = ? AND provider = ? AND status = 'needs_review'
          AND match_tier = 'unmatched' AND library_item_id IS NULL
          AND EXISTS (
              SELECT 1 FROM track_provider_map WHERE canonical_id = ? AND provider = ?
                AND catalog_id = ? AND status = 'active'
          )
        """,
        (old, provider, target, provider, selected["catalog_id"]),
    ).fetchone()
    if slot is None or not _disposable_lookup_slot(conn, slot, row, retiring=True):
        return
    if (
        not slot["catalog_id"]
        and _object(row["source_track_json"]).get("origin") != "catalog_lookup"
    ):
        return
    conn.execute("DELETE FROM track_provider_map WHERE id = ?", (slot["id"],))
    _drop_orphan_track(conn, old, target)


class _PendingSlotIndex:
    """Precomputed pending-review references for O(1) slot disposal checks per page."""

    __slots__ = (
        "conflicts",
        "pending_tracks",
        "pending_copies",
        "lookup_slots",
        "candidate_canonicals",
        "candidate_lookup_slots",
        "recording_refs",
    )

    def __init__(self) -> None:
        self.conflicts: set[str] = set()
        self.pending_tracks: set[str] = set()
        self.pending_copies: set[str] = set()
        self.lookup_slots: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.candidate_canonicals: dict[str, set[str]] = defaultdict(set)
        self.candidate_lookup_slots: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.recording_refs: dict[tuple[str, str], set[str]] = defaultdict(set)

    @classmethod
    def from_conn(cls, conn: sqlite3.Connection) -> "_PendingSlotIndex":
        index = cls()
        # A pending receipt can name the selected ID before it has a library owner.
        index.pending_tracks.update(r[0] for r in conn.execute("""
            SELECT binding_canonical_id FROM pending_like_sources UNION ALL
            SELECT canonical_id FROM playlist_items WHERE playlist_id IN (
                SELECT substr(scope,10) FROM pending_playlist_writes WHERE scope LIKE 'playlist:%')
        """))
        index.pending_copies.update(r[0] for r in conn.execute(
            "SELECT catalog_hash FROM pending_like_catalogs"
        ))
        for provider, name, value in conn.execute("""
            SELECT provider, 'catalog_id', catalog_id FROM pending_like_writes UNION ALL
            SELECT provider, 'catalog_id', physical_catalog_id FROM pending_like_sources UNION ALL
            SELECT w.provider,j.key,j.value FROM pending_playlist_writes w,
                json_tree(CASE WHEN json_valid(w.entries_json) THEN w.entries_json END) j
            WHERE j.key IN ('canonical_id','binding_canonical_id','catalog_id')
        """):
            if name == "catalog_id":
                index.pending_copies.add(_catalog_hash(provider, value))
            else:
                index.pending_tracks.add(value)
        for pending in conn.execute(
            """
            SELECT review_id, canonical_id, source_provider, target_provider, reason,
                   source_track_json, candidates_json, research_json
            FROM review_queue WHERE status = 'pending'
            """
        ):
            rid = str(pending["review_id"])
            if pending["reason"] == "binding_conflict" or pending["reason"] in CATALOG_HEAL_REASONS:
                index.conflicts.add(pending["canonical_id"])
            lookup = pending["reason"] not in AUDIT_REASONS
            if lookup and pending["canonical_id"] and pending["target_provider"]:
                index.lookup_slots[(pending["canonical_id"], pending["target_provider"])].add(rid)
            candidates = _candidates(pending["candidates_json"])
            for cand in candidates:
                cid = cand.get("canonical_id")
                if isinstance(cid, str) and cid:
                    index.candidate_canonicals[cid].add(rid)
                    if lookup:
                        prov = cand.get("provider") or pending["target_provider"]
                        if isinstance(prov, str) and prov:
                            index.candidate_lookup_slots[(cid, prov)].add(rid)
                prov = cand.get("provider") or pending["target_provider"]
                cat = cand.get("catalog_id")
                if isinstance(prov, str) and prov and isinstance(cat, str) and cat:
                    index.recording_refs[(prov, cat)].add(rid)
            source = _object(pending["source_track_json"])
            if isinstance(source, dict):
                prov = source.get("provider") or pending["source_provider"]
                cat = source.get("catalog_id")
                if isinstance(prov, str) and prov and isinstance(cat, str) and cat:
                    index.recording_refs[(prov, cat)].add(rid)
            research = _research_candidate(pending)
            if isinstance(research, dict):
                prov = research.get("provider") or pending["target_provider"]
                cat = research.get("catalog_id")
                if isinstance(prov, str) and prov and isinstance(cat, str) and cat:
                    index.recording_refs[(prov, cat)].add(rid)
        return index

    def blocks(
        self,
        canonical: str,
        provider: str,
        catalog: str | None,
        *,
        retiring: bool,
        excluded: set[str],
    ) -> bool:
        if self.lookup_slots.get((canonical, provider), set()) - excluded:
            return True
        if retiring:
            if self.candidate_canonicals.get(canonical, set()) - excluded:
                return True
        elif self.candidate_lookup_slots.get((canonical, provider), set()) - excluded:
            return True
        if catalog and (self.recording_refs.get((provider, catalog), set()) - excluded):
            return True
        return False


def _disposable_lookup_slot(
    conn: sqlite3.Connection, slot: sqlite3.Row, row: sqlite3.Row, *, retiring: bool = False,
    choices: set[tuple[str, str]] | None = None,
    ignore_review_ids: set[str] | None = None,
    pending_index: _PendingSlotIndex | None = None,
) -> bool:
    """Only discard an unclaimed catalog lookup placeholder or this review's rejected ID."""
    if slot["status"] not in {"needs_review", "unavailable"} or (
        slot["library_item_id"] is not None or slot["match_tier"] != "unmatched"
    ):
        return False
    canonical, provider, catalog = slot["canonical_id"], slot["provider"], slot["catalog_id"]
    own_slot = (canonical, provider) == (row["canonical_id"], row["target_provider"])
    choices = _original_ids(row) if choices is None else choices
    if catalog and (not own_slot or (provider, catalog) not in choices):
        return False
    metadata = _object(slot["raw_json"])
    if _binding_origin(provider, metadata, "catalog") != "catalog":
        return False
    tagged = isinstance(metadata, dict) and metadata.get("origin") == "catalog_lookup"
    # Early builds used an empty lookup payload or only the exact provisional catalog ID.
    legacy = own_slot and slot["status"] == "needs_review" and (
        (slot["raw_json"] is None and (provider, catalog) in choices)
        or (catalog is None and metadata == {"catalog_id": None} and bool(choices))
    )
    if not tagged and not legacy:
        return False
    ignored = ignore_review_ids or set()
    if pending_index is not None:
        return not pending_index.blocks(
            canonical,
            provider,
            catalog,
            retiring=retiring,
            excluded={str(row["review_id"]), *ignored},
        )
    for pending in conn.execute(
        "SELECT * FROM review_queue WHERE status = 'pending' AND review_id != ?",
        (row["review_id"],),
    ):
        if pending["review_id"] in ignored:
            continue
        # Audit rows compare releases. They never own a lookup slot, but exact
        # recording references and retirement of a named track still matter.
        lookup = pending["reason"] not in AUDIT_REASONS
        if lookup and (pending["canonical_id"], pending["target_provider"]) == (
            canonical, provider
        ):
            return False
        candidates = _candidates(pending["candidates_json"])
        if any(
            c.get("canonical_id") == canonical
            and (retiring or (
                lookup and (c.get("provider") or pending["target_provider"]) == provider
            ))
            for c in candidates
        ):
            return False
        source = _object(pending["source_track_json"])
        if (
            isinstance(source, dict)
            and catalog
            and (source.get("provider") or pending["source_provider"], source.get("catalog_id"))
            == (provider, catalog)
        ):
            return False
        recordings = [*candidates, _research_candidate(pending)]
        if catalog and any(
            isinstance(r, dict)
            and (r.get("provider") or pending["target_provider"], r.get("catalog_id"))
            == (provider, catalog)
            for r in recordings
        ):
            return False
    return True


def _auto_resolve_pair(
    conn: sqlite3.Connection,
    current: sqlite3.Row | None,
    moved_identities: set[tuple[str, str]],
    old: str,
    target: str,
    now: str,
    *,
    old_dropped: bool = False,
) -> None:
    merged_review_id = current["review_id"] if current else ""
    target_catalogs = {
        (str(item["provider"]), str(item["catalog_id"]))
        for item in conn.execute(
            """
            SELECT provider, catalog_id FROM track_provider_bindings
            WHERE canonical_id = ? AND catalog_id IS NOT NULL
            """,
            (target,),
        )
        if item["catalog_id"]
    }
    target_active = {
        str(item["provider"]): str(item["catalog_id"])
        for item in conn.execute(
            """
            SELECT provider, catalog_id FROM track_provider_map
            WHERE canonical_id = ? AND status = 'active'
              AND catalog_id IS NOT NULL AND catalog_id != ''
            """,
            (target,),
        )
        if item["catalog_id"]
    }
    rows = conn.execute(
        """
        SELECT review_id, canonical_id, source_provider, target_provider, reason, source_track_json,
               candidates_json, research_json
        FROM review_queue
        WHERE status = 'pending' AND review_id != ?
        """,
        (merged_review_id,),
    ).fetchall()
    for pending in rows:
        if old != target and pending["canonical_id"] in (old, target):
            source = _object(pending["source_track_json"])
            if (
                isinstance(source, dict)
                and _identity(source, pending["source_provider"]) in moved_identities
            ):
                if pending["canonical_id"] != target or source.get("canonical_id") == old:
                    source["canonical_id"] = target
                    conn.execute(
                        "UPDATE review_queue SET canonical_id = ?, source_track_json = ? "
                        "WHERE review_id = ?",
                        (target, json.dumps(source, sort_keys=True), pending["review_id"]),
                    )
                    pending = conn.execute(
                        "SELECT * FROM review_queue WHERE review_id = ?", (pending["review_id"],)
                    ).fetchone()
        # Direct merges already checked both sides against exact active recordings.
        if current is None and pending["canonical_id"] == target:
            _retarget_candidates(conn, pending, old, target, moved_identities, old_dropped=True)
            continue
        if _references_merged_pair(
            pending,
            moved_identities,
            old,
            target,
            target_catalogs,
            target_active,
            old_dropped=old_dropped,
        ):
            _mark(
                conn,
                str(pending["review_id"]),
                target,
                {
                    "action": "merge",
                    "auto": True,
                    "target_canonical_id": target,
                    "merged_review_id": merged_review_id,
                },
                now,
            )
            continue
        retargeted = _retarget_candidates(
            conn,
            pending,
            old,
            target,
            moved_identities,
            old_dropped=old_dropped,
        )
        _prune_filled_slot(
            conn,
            pending,
            retargeted,
            target,
            target_active,
            target_catalogs,
            now,
            str(merged_review_id),
        )


def _references_merged_pair(
    row: sqlite3.Row,
    moved_identities: set[tuple[str, str]],
    old: str,
    target: str,
    target_catalogs: set[tuple[str, str]],
    target_active: dict[str, str],
    *,
    old_dropped: bool = False,
) -> bool:
    source = _object(row["source_track_json"])
    own_provider = source.get("provider") if isinstance(source, dict) else None
    own_catalog = source.get("catalog_id") if isinstance(source, dict) else None
    own_identity = (
        (own_provider, own_catalog)
        if isinstance(own_provider, str) and isinstance(own_catalog, str) and own_catalog
        else None
    )
    source_canonical = source.get("canonical_id") if isinstance(source, dict) else None
    row_canonical = row["canonical_id"] if isinstance(row["canonical_id"], str) else None
    research = _research_candidate(row)
    if research and own_identity and target_active.get(own_identity[0]) == own_identity[1]:
        proposed = research["provider"], research["catalog_id"]
        if target_active.get(proposed[0]) == proposed[1] and (
            own_identity in moved_identities or proposed in moved_identities
        ):
            return True
    candidate_identities: set[tuple[str, str]] = set()
    candidate_canonicals: set[str] = set()
    for candidate in _candidates(row["candidates_json"]):
        _collect_identity(candidate, candidate_identities, candidate_canonicals)
    if not candidate_identities and not candidate_canonicals:
        return False

    # Forward direction: the pending review's source was merged from ``old`` into
    # ``target`` and one of its actual candidates points at ``target``. When
    # ``old`` survives (a partial merge), match only identities that actually moved.
    if old != target:
        own_is_merged_source = own_identity is not None and own_identity in moved_identities
        if old_dropped and not own_is_merged_source:
            own_is_merged_source = (
                (isinstance(source_canonical, str) and source_canonical == old)
                or row_canonical == old
            )
        if own_is_merged_source and (
            target in candidate_canonicals or bool(candidate_identities & target_catalogs)
        ):
            return True

    # Reverse / bind direction: the pending review belongs to ``target`` and one
    # of its actual candidates is the recording that was just merged or bound.
    own_is_target = row_canonical == target or (
        own_identity is not None and own_identity in target_catalogs
    )
    if own_is_target:
        if old_dropped and old != target and old in candidate_canonicals:
            return True
        if bool(candidate_identities & moved_identities):
            return True
    return False


def _retarget_candidates(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    old: str,
    target: str,
    moved_identities: set[tuple[str, str]],
    *,
    old_dropped: bool = False,
) -> list[dict[str, Any]]:
    """Point leftover candidates at the surviving canonical id without resolving them."""
    candidates = _candidates(row["candidates_json"])
    changed = False
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.get("canonical_id") == old:
            cand_provider = candidate.get("provider")
            cand_catalog = candidate.get("catalog_id")
            cand_moved = (
                isinstance(cand_provider, str)
                and isinstance(cand_catalog, str)
                and (cand_provider, cand_catalog) in moved_identities
            )
            if old_dropped or cand_moved:
                candidate = dict(candidate)
                candidate["canonical_id"] = target
                changed = True
        canonical = candidate.get("canonical_id")
        if isinstance(canonical, str) and canonical == target:
            if canonical in seen:
                changed = True
                continue
            seen.add(canonical)
        kept.append(candidate)
    if changed:
        conn.execute(
            "UPDATE review_queue SET candidates_json = ? WHERE review_id = ?",
            (json.dumps(kept, sort_keys=True), row["review_id"]),
        )
    return kept


def _prune_filled_slot(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    candidates: list[dict[str, Any]],
    target: str,
    target_active: dict[str, str],
    target_catalogs: set[tuple[str, str]],
    now: str,
    merged_review_id: str,
) -> None:
    """Keep collisions that can be resolved by explicit alias approval."""
    if row["reason"] in AUDIT_REASONS:
        return
    identities = _source_identities(conn, row)
    row_canonical = row["canonical_id"] if isinstance(row["canonical_id"], str) else None

    def aliasable(candidate):
        # A remote-only choice may have acquired an owner since it was ranked.
        if row_canonical == target or not any(
            target_active.get(p) not in {None, catalog} for p, catalog in identities
        ):
            return False
        key = _identity(candidate, row["target_provider"])
        if not key:
            return False
        owners = _lookup_provider_catalog_rows(conn, *key)
        if (
            len(owners) != 1 or owners[0]["canonical_id"] != target
            or owners[0]["status"] != "active"
        ):
            return False
        try:
            _checked_merge_maps(
                conn, row, _review_source_map(conn, row), target, key, allow_aliases=True
            )
        except (ReviewConflict, ReviewRejected):
            return False
        return True

    kept = [
        candidate
        for candidate in candidates
        if not _candidate_slot_conflict(
            candidate, row_canonical, target, identities, target_active, target_catalogs
        ) or aliasable(candidate)
    ]
    if kept != candidates:
        conn.execute(
            "UPDATE review_queue SET candidates_json = ? WHERE review_id = ?",
            (json.dumps(kept, sort_keys=True), row["review_id"]),
        )
    source_slot_filled = any(p == row["target_provider"] for p, _ in identities)
    if not kept and (candidates or (row["research_json"] and row_canonical == target)):
        if row["research_json"] and not source_slot_filled:
            # Someone else claimed the last ranked candidate. The source still
            # needs a recording on this provider and its research remains relevant.
            return
        _mark(
            conn,
            str(row["review_id"]),
            row_canonical or target,
            {
                "action": "slot_filled",
                "auto": True,
                "target_canonical_id": target,
                "merged_review_id": merged_review_id,
            },
            now,
        )
        _clear_provisional_review_map(conn, row, now, manual=False)


def _source_identities(conn: sqlite3.Connection, row: sqlite3.Row) -> set[tuple[str, str]]:
    source = _object(row["source_track_json"])
    provider = source.get("provider") if isinstance(source, dict) else None
    catalog = source.get("catalog_id") if isinstance(source, dict) else None
    if not isinstance(provider, str) or not provider:
        fallback = row["source_provider"] if "source_provider" in row.keys() else None
        provider = fallback if isinstance(fallback, str) else None
    identities: set[tuple[str, str]] = set()
    if not isinstance(provider, str) or not isinstance(catalog, str) or not catalog:
        return identities
    identities.add((provider, catalog))
    # Mirror _merge's owner and moving-row rules, including an inactive reviewed row.
    owners = _lookup_provider_catalog_rows(conn, provider, catalog)
    if len(owners) != 1:
        return identities
    owner = owners[0]
    for item in _maps_moving_with_source(conn, str(owner["canonical_id"]), owner):
        item_catalog = item["catalog_id"]
        if isinstance(item_catalog, str) and item_catalog:
            identities.add((str(item["provider"]), item_catalog))
    return identities


def _candidate_slot_conflict(
    candidate: dict[str, Any],
    row_canonical: str | None,
    target: str,
    identities: set[tuple[str, str]],
    target_active: dict[str, str],
    target_catalogs: set[tuple[str, str]],
) -> bool:
    cand_canonical = candidate.get("canonical_id")
    if cand_canonical == target:
        return any(
            target_active.get(provider) not in {None, catalog}
            for provider, catalog in identities
        )
    if cand_canonical is None:
        cand_provider = candidate.get("provider")
        cand_catalog = candidate.get("catalog_id")
        if (
            isinstance(cand_provider, str)
            and cand_provider
            and isinstance(cand_catalog, str)
            and cand_catalog
        ):
            if row_canonical == target:
                active = target_active.get(cand_provider)
                return active not in {None, cand_catalog}
            # Binding checks catalog ownership across all row statuses, not just active.
            return (cand_provider, cand_catalog) in target_catalogs
    return False


def _collect_identity(
    payload: dict[str, Any],
    identities: set[tuple[str, str]],
    canonicals: set[str],
) -> None:
    provider = payload.get("provider")
    catalog_id = payload.get("catalog_id")
    if isinstance(provider, str) and isinstance(catalog_id, str) and catalog_id:
        identities.add((provider, catalog_id))
    canonical_id = payload.get("canonical_id")
    if isinstance(canonical_id, str) and canonical_id:
        canonicals.add(canonical_id)


def _target_allowed(
    conn: sqlite3.Connection, target: str, candidates: list[dict[str, Any]]
) -> bool:
    for candidate in candidates:
        if candidate.get("canonical_id") == target:
            return True
    row = conn.execute(
        """
        SELECT 1
        FROM tracks AS t
        WHERE t.canonical_id = ?
          AND EXISTS (
              SELECT 1 FROM track_provider_map AS m
              WHERE m.canonical_id = t.canonical_id AND m.status = 'active'
          )
        """,
        (target,),
    ).fetchone()
    return row is not None


def _mark(
    conn: sqlite3.Connection,
    review_id: str,
    canonical_id: str | None,
    resolution: dict[str, Any],
    now: str,
) -> None:
    status = "skipped" if resolution.get("action") == "skip" else "resolved"
    conn.execute(
        """
        UPDATE review_queue
        SET status = ?, canonical_id = ?, resolution_json = ?, resolved_at = ?
        WHERE review_id = ?
        """,
        (status, canonical_id, json.dumps(resolution, sort_keys=True), now, review_id),
    )


def close_answered(conn: sqlite3.Connection) -> list[str]:
    """Close new questions about a service where a linked release already has the song.

    An older one that is open was put back by hand, so it stays.
    """
    from music_brain.sync.known_ids import _catalog_holds, linked_copy

    closed = []
    gone = None
    for row in new_questions(conn, "-2 days"):
        if gone is None:
            gone = _catalog_holds(conn)
        owner = linked_copy(conn, row["canonical_id"], row["target_provider"], gone)
        if owner is None:
            continue
        close_filled(conn, row, owner)
        closed.append(row["review_id"])
    return closed


def new_questions(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Open questions of a lookup that are no older than this, the first one first."""
    return [
        row for row in conn.execute(
            "SELECT * FROM review_queue WHERE status='pending' "
            "AND julianday(created_at) > julianday('now', ?) ORDER BY created_at, review_id",
            (since,),
        ).fetchall() if row["reason"] not in AUDIT_REASONS | CATALOG_HEAL_REASONS
    ]


def close_filled(conn: sqlite3.Connection, row: sqlite3.Row, owner: str) -> None:
    """Close a question because the service has the song now, from this release."""
    now = utcnow()
    _mark(
        conn, row["review_id"], row["canonical_id"],
        {"action": "slot_filled", "auto": True, "target_canonical_id": owner}, now,
    )
    _clear_provisional_review_map(conn, row, now, manual=False)


def _unlink_pairs(conn: sqlite3.Connection, pairs: object, review_id: str) -> None:
    if not isinstance(pairs, list):
        return
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        provider_a = pair.get("provider_a")
        catalog_a = pair.get("catalog_id_a")
        provider_b = pair.get("provider_b")
        catalog_b = pair.get("catalog_id_b")
        values = (provider_a, catalog_a, provider_b, catalog_b)
        if not all(isinstance(value, str) and value for value in values):
            continue
        left, right = canonical_pair(provider_a, catalog_a, provider_b, catalog_b)
        unlink_exclusion_review(conn, (left, right), review_id)


def _clear_provisional_review_map(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    now: str,
    *,
    manual: bool,
    choices: set[tuple[str, str]] | None = None,
    ignore_review_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Return a receipt only if this decision actually cleared its own lookup slot."""
    slot = conn.execute(
        "SELECT * FROM track_provider_map WHERE canonical_id = ? AND provider = ? "
        "AND status = 'needs_review'",
        (row["canonical_id"], row["target_provider"]),
    ).fetchone()
    if slot is None or not _disposable_lookup_slot(
        conn, slot, row, choices=choices, ignore_review_ids=ignore_review_ids
    ):
        return None
    try:
        _review_source_map(conn, row)
    except (ReviewConflict, ReviewRejected):
        return None
    tier = "manual" if manual else "unmatched"
    conn.execute(
        "UPDATE track_provider_map SET catalog_id = NULL, status = 'unavailable', "
        "match_tier = ?, updated_at = ? WHERE id = ?",
        (tier, now, slot["id"]),
    )
    metadata = _object(slot["raw_json"])
    # Legacy untagged placeholders reopened with a null ID, ready for a fresh lookup.
    catalog = (
        slot["catalog_id"]
        if isinstance(metadata, dict) and metadata.get("origin") == "catalog_lookup"
        else None
    )
    return {"id": slot["id"], "catalog_id": catalog, "match_tier": tier}


def _restore_provisional_review_map(
    conn: sqlite3.Connection, row: sqlite3.Row, resolution: dict[str, Any]
) -> None:
    receipt = resolution.get("provisional_slot")
    if "provisional_slot" in resolution and not isinstance(receipt, dict):
        return
    expected_tier = (
        receipt.get("match_tier", "manual") if isinstance(receipt, dict) else "manual"
    )
    slot = conn.execute(
        "SELECT * FROM track_provider_map WHERE canonical_id = ? AND provider = ? "
        "AND status = 'unavailable' AND match_tier = ? AND catalog_id IS NULL "
        "AND library_item_id IS NULL AND updated_at = ?",
        (row["canonical_id"], row["target_provider"], expected_tier, row["resolved_at"]),
    ).fetchone()
    if slot is None:
        return
    try:
        source = _review_source_map(conn, row)
    except (ReviewConflict, ReviewRejected):
        return
    catalog = None
    if receipt is not None:
        if receipt.get("id") != slot["id"]:
            return
        catalog = receipt.get("catalog_id")
    else:
        # Older decisions have no receipt. Their matching timestamp and tagged
        # lookup metadata must corroborate the original slot before reopening it.
        metadata = _object(slot["raw_json"])
        if not isinstance(metadata, dict) or metadata.get("origin") != "catalog_lookup":
            return
        prior = metadata.get("catalog_id")
        if prior and (row["target_provider"], prior) not in _original_ids(row):
            return
    if catalog:
        identity = (row["target_provider"], catalog)
        pair = canonical_pair(source["provider"], source["catalog_id"], *identity)
        # Undoing a release creation may have just reinstated the very exclusion
        # this provisional ID had before the link. Restore that original claim.
        if _lookup_provider_catalog_rows(conn, *identity) or (
            not resolution.get("created_canonical_id") and exclusion_id(conn, pair) is not None
        ):
            catalog = None
    conn.execute(
        "UPDATE track_provider_map SET catalog_id = ?, status = 'needs_review', "
        "match_tier = 'unmatched', updated_at = ? WHERE id = ?",
        (catalog, utcnow(), slot["id"]),
    )


def _confirmed_choice(conn, row, selected, target=None, *, source_row=None):
    if not selected:
        return False
    if target and _identity(selected, row["target_provider"]) not in _active_identities(
        conn, target
    ):
        return False
    candidate = dict(selected, canonical_id=target)
    releases = _ReleaseIndex.for_review(conn, row, {row["canonical_id"], target}, [candidate])
    overlap = _providers_overlap(row["canonical_id"], candidate, row["target_provider"], releases)
    replacing = row["reason"] in CATALOG_HEAL_REASONS and target is None
    return (replacing or not overlap) and releases.compare(row, candidate, source_row=source_row)[2]


def _bind_catalog(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    selected: dict[str, Any],
    *,
    individual_choice: tuple[str, str] | None = None,
    manual_release_choice: bool = False,
) -> dict[str, Any]:
    """Attach a remote-only catalog id to this review's canonical track."""
    identity = _identity(selected, row["target_provider"])
    if identity is None:
        raise ReviewRejected(MISSING_BIND_MESSAGE)
    provider, catalog_id = identity
    source = _review_source_map(conn, row)
    _check_catalog_bind(conn, source)
    canonical = source["canonical_id"]
    if blocked := _catalog_choice_block(row, identity):
        raise ReviewConflict(blocked)
    if _payload_type(selected) != "catalog":
        raise ReviewConflict("Only streaming catalog recordings can be bound.")
    requirement = _release_requirement(
        conn, row, dict(selected, canonical_id=None), source_row=source
    )
    if requirement == "individual" and individual_choice != identity:
        raise ReviewConflict("Bind this exact recording individually from the current review.")
    if requirement == "different" and not manual_release_choice and not _confirmed_choice(
        conn, row, selected, source_row=source
    ):
        raise ReviewConflict(
            "Different releases must be linked as aliases rather than bound onto the same track."
        )
    slot = _checked_bind_slot(conn, row, source, provider, catalog_id)
    now = utcnow()
    if row["reason"] in CATALOG_HEAL_REASONS:
        _check_healing_choice(conn, row, selected)
        receipt = replace_dead_catalog_binding(
            conn, canonical, provider, source["catalog_id"], dict(selected, provider=provider),
            match_tier="manual", now=now, individual_choice=individual_choice,
        )
        resolution = {"action": "merge", "replacement": receipt}
        _mark(conn, row["review_id"], canonical, resolution, now)
        return {
            "review_id": row["review_id"], "status": "resolved",
            "action": "merge", "canonical_id": canonical,
        }
    _write_manual_binding(conn, canonical, selected, identity, now, slot)
    reconcile_provider_fallbacks(conn, canonical, provider, now)
    candidate_isrc = normalize_isrc(selected.get("isrc"))
    candidate_artwork = sanitize_artwork_url(selected.get("artwork_url"))
    if candidate_isrc or candidate_artwork:
        conn.execute(
            """
            UPDATE tracks
            SET isrc = COALESCE(isrc, ?),
                artwork_url = COALESCE(artwork_url, ?),
                updated_at = ?
            WHERE canonical_id = ?
            """,
            (candidate_isrc, candidate_artwork, now, canonical),
        )
    resolution = {
        "action": "merge",
        "target_canonical_id": canonical,
        "target_provider": provider,
        "target_catalog_id": catalog_id,
        "bind": True,
    }
    _mark(conn, str(row["review_id"]), canonical, resolution, now)
    _auto_resolve_pair(
        conn,
        row,
        {(provider, catalog_id)},
        canonical,
        canonical,
        now,
    )
    return {
        "review_id": row["review_id"],
        "status": "resolved",
        "action": "merge",
        "canonical_id": canonical,
    }


def _lock_review(conn: sqlite3.Connection, review_id: str) -> sqlite3.Row:
    if live_job_running(conn):
        raise ReviewConflict("Retry this review after the live sync finishes.")
    row = conn.execute("SELECT * FROM review_queue WHERE review_id = ?", (review_id,)).fetchone()
    if row is None:
        raise ReviewNotFound()
    return row


@dataclass(frozen=True)
class _Recording:
    artist: str
    title: str
    tags: frozenset[str]
    duration: int | None
    provider: str | None

    @classmethod
    def from_track(cls, track: dict[str, Any]) -> "_Recording":
        core, tags = extract_version_tags(track["title"], track["album"])
        return cls(
            normalize_text(track["artist"]),
            normalize_text(core),
            tags,
            track["duration_ms"],
            track["provider"],
        )


@dataclass(frozen=True)
class _CandidateRank:
    track: dict[str, Any]
    delta: int | None
    tight: bool
    plausible: bool
    uncertain: bool


def _rank_candidate(source: _Recording, track: dict[str, Any], reason: str) -> _CandidateRank:
    candidate = _Recording.from_track(track)
    delta = None
    if source.duration and source.duration > 0 and candidate.duration and candidate.duration > 0:
        delta = abs(source.duration - candidate.duration)
    strict = bool(
        source.artist
        and source.title
        and source.artist == candidate.artist
        and source.title == candidate.title
    )
    compatible = reason not in {
        "version_mismatch",
        "artist_mismatch",
        "recording_mismatch",
    } and versions_compatible(source.tags, candidate.tags)
    threshold = 2000 if "ytm" in (source.provider, candidate.provider) else 1500
    tight = compatible and strict and delta is not None and delta <= threshold
    plausible = (
        compatible
        and delta is not None
        and delta <= 3000
        and (strict or reason in {"album_mismatch", "missing_metadata", "multiple_candidates"})
    )
    return _CandidateRank(track, delta, tight, plausible, compatible and delta is None)


def _review_row(row: sqlite3.Row, storefront: str) -> dict[str, Any]:
    data = _object(row["source_track_json"])
    source = _public_track(
        data if isinstance(data, dict) else {}, row["source_provider"], storefront
    )
    recording = _Recording.from_track(source)
    ranked = [
        _rank_candidate(
            recording, _public_track(item, row["target_provider"], storefront), row["reason"]
        )
        for item in _candidates(row["candidates_json"])
    ]
    # Keep stored order for tied candidates; the UI merges the first displayed candidate.
    # Repairs already rank informative matching covers and release identity first.
    if row["reason"] not in CATALOG_HEAL_REASONS:
        ranked.sort(
            key=lambda c: (
                not c.tight,
                not c.plausible,
                c.delta if c.delta is not None else float("inf"),
            )
        )
    top = ranked[0] if ranked else None
    delta = top.delta if top else None
    tier = "low"
    if top and top.tight and not any(c.plausible or c.uncertain for c in ranked[1:]):
        tier = "high"
    elif top and top.plausible:
        tier = "medium"
    if row["reason"] in AUDIT_REASONS and isinstance(data, dict):
        if data.get("confidence_tier") in ("high", "medium", "low"):
            tier = data["confidence_tier"]
    # Non-overlapping 0–100 bands, finer ordering by top candidate duration agreement.
    agreement = max(0, 3000 - delta) / 3000 if delta is not None else 0
    score = round({"high": 80, "medium": 45, "low": 0}[tier] + 20 * agreement, 3)
    resolution = _object(row["resolution_json"])
    resolution_action = (
        resolution.get("action")
        if isinstance(resolution, dict) and isinstance(resolution.get("action"), str)
        else None
    )
    return {
        "review_id": row["review_id"],
        "source_provider": row["source_provider"],
        "target_provider": row["target_provider"],
        "canonical_id": row["canonical_id"],
        "reason": row["reason"],
        "status": row["status"],
        "resolution_action": resolution_action,
        **({"replaced_catalog_id": True} if isinstance(resolution, dict)
           and resolution.get("replacement") else {}),
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
        "source_track": source,
        "candidates": [c.track for c in ranked],
        "confidence_tier": tier,
        "confidence_score": score,
        "best_delta_ms": delta,
    }


def _duration(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _public_track(
    data: dict[str, Any], fallback_provider: str | None, storefront: str
) -> dict[str, Any]:
    duration = data.get("duration_ms")
    provider = data.get("provider")
    if not isinstance(provider, str) or not provider:
        provider = fallback_provider
    catalog_id = data.get("catalog_id") if isinstance(data.get("catalog_id"), str) else None
    artwork = data.get("artwork_url") if isinstance(data.get("artwork_url"), str) else None
    rec = stored_recording(data)
    explicit = rec.explicit
    raw_rating = (rec.content_rating or "").strip().lower()
    if raw_rating == "cleaned":
        raw_rating = "clean"
    content_rating = (
        raw_rating
        if raw_rating in ("explicit", "clean")
        else ("explicit" if explicit is True else None)
    )
    raw_traits = data.get("audio_traits")
    audio_traits = (
        [t for t in raw_traits if isinstance(t, str) and t]
        if isinstance(raw_traits, list)
        else []
    )
    return {
        **album_fields(data),
        "canonical_id": data.get("canonical_id")
        if isinstance(data.get("canonical_id"), str)
        else None,
        "provider": provider,
        "catalog_id": catalog_id,
        **({"source_type": kind} if (kind := rec.raw_metadata.get("source_type")) else {}),
        **({"playable": data["playable"]} if isinstance(data.get("playable"), bool) else {}),
        **(
            {"restriction": data["restriction"]}
            if isinstance(data.get("restriction"), str) and data["restriction"]
            else {}
        ),
        "artist": data.get("artist") if isinstance(data.get("artist"), str) else "",
        "title": data.get("title") if isinstance(data.get("title"), str) else "",
        "album": data.get("album") if isinstance(data.get("album"), str) else "",
        "duration_ms": duration if _duration(duration) else None,
        "isrc": data.get("isrc") if isinstance(data.get("isrc"), str) else None,
        "artwork_url": sanitize_artwork_url(artwork),
        "provider_url": provider_url(provider, catalog_id, storefront=storefront),
        "explicit": explicit,
        "content_rating": content_rating,
        "audio_traits": audio_traits,
    }


def _candidates(raw: object) -> list[dict[str, Any]]:
    payload = _object(raw)
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _storefront(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT storefront FROM provider_accounts WHERE provider = 'apple'"
    ).fetchone()
    if row is None or not isinstance(row["storefront"], str):
        return "us"
    text = row["storefront"].strip()
    if len(text) == 2 and text.isalpha():
        return text.lower()
    return "us"


def _earliest(left: str | None, right: str | None) -> str | None:
    if left and right:
        return left if left <= right else right
    return left or right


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
