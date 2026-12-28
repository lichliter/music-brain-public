"""Read-only catalog discovery and local, reversible primary-ID repairs."""

import json
import sqlite3
import uuid
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Literal

import httpx

from music_brain import spotify_budget
from music_brain.auth.guard import CredentialsChanged, generation_of, update_account_if_current
from music_brain.auth.ytm import YtmRedirectError
from music_brain.db import Database, cooldown_deadline, set_catalog_cooldown, utcnow
from music_brain.ingest.http import ProviderAuthExpired, ProviderRequestError, UnsafeUrlError
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.artwork_similarity import (
    COVER_RANK,
    compare_artwork_urls,
    load_cached_fingerprints,
    warm_artwork_fingerprints,
)
from music_brain.matching.exclusions import load_exclusions, pair_excluded
from music_brain.matching.guards import ReviewConflict, check_pending_writes
from music_brain.matching.matcher import _APPLE_ORIGIN_SPLIT_VETO
from music_brain.matching.normalize import (
    album_variant_compatible,
    album_versions_compatible,
    catalog_search_terms,
    distinct_albums,
    extract_version_tags,
    normalize_isrc,
    versions_compatible,
)
from music_brain.matching.recording import recording_conflict, stored_recording
from music_brain.matching.recording_groups import reconcile_provider_fallbacks, sibling_identities
from music_brain.secrets_store import SecretsStore
from music_brain.spotify_jobs import spotify_job
from music_brain.sync import catalog_disappearance as disappearance
from music_brain.sync.catalog_lookup import (
    BudgetExhausted,
    CatalogQueries,
    _catalog_hold,
    _public_remote,
)

KINDS = {"delisted", "regional", "relinked", "replacement_candidate"}


def replacement_compatible(
    candidate: dict, evidence: list[dict], *, require_playable: bool = False
) -> bool:
    """Veto contradictory editions even when the label reused the ISRC."""
    right = stored_recording(candidate)
    # YTM search and saved bindings can include public release IDs. Only
    # private/local recordings carry a source_type in stored_recording.
    def blocked(track):
        if candidate.get("provider") == "ytm":
            return bool(track.raw_metadata.get("source_type"))
        return bool(track.raw_metadata)

    if (
        blocked(right)
        or candidate.get("playable") is False
        or candidate.get("restriction")
        or (require_playable and candidate.get("playable") is not True)
    ):
        return False
    tags = extract_version_tags(right.title, right.album)[1]
    for item in evidence:
        left = stored_recording(item)
        if blocked(left) or recording_conflict(left, right, same_isrc=True):
            return False
        if left.title and not versions_compatible(
            extract_version_tags(left.title, left.album)[1], tags
        ):
            return False
        if left.album and right.album and not album_versions_compatible(left.album, right.album):
            return False
    return True


def _owners(conn, provider, catalog):
    return conn.execute(
        """SELECT canonical_id FROM track_provider_bindings
        WHERE provider=? AND catalog_id=?""",
        (provider, catalog),
    ).fetchall()


def _binding(conn, cid, provider):
    row = conn.execute(
        """SELECT * FROM track_provider_map WHERE canonical_id=? AND provider=?
        AND status='active'""",
        (cid, provider),
    ).fetchone()
    return dict(row) if row else {}


def _track(conn, cid):
    row = conn.execute(
        """SELECT isrc, artwork_url, updated_at FROM tracks WHERE canonical_id=?
        AND coalesce(source_type,'catalog')='catalog'""",
        (cid,),
    ).fetchone()
    return dict(row) if row else {}


def replacement_requires_individual_bind(raw: dict) -> bool:
    return raw.get("catalog_hold") == _APPLE_ORIGIN_SPLIT_VETO


def replace_dead_catalog_binding(
    conn: sqlite3.Connection,
    canonical_id: str,
    provider: str,
    old_catalog_id: str,
    new_track: dict,
    *,
    match_tier: Literal["isrc", "manual"],
    now: str,
    individual_choice: tuple[str, str] | None = None,
) -> dict:
    """Called inside the writer's immediate transaction after release eligibility checks."""
    cid = canonical_id
    check_pending_writes(conn, cid, cid)
    old = _binding(conn, cid, provider)
    old_raw = disappearance._object(old.get("raw_json"))
    before = _track(conn, cid)
    new = new_track["catalog_id"]
    if (
        not before
        or not new
        or old.get("catalog_id") != old_catalog_id
        or new_track.get("provider") != provider
        or _owners(conn, provider, new)
        or len(_owners(conn, provider, old_catalog_id)) != 1
        or not replacement_compatible(new_track, [old_raw], require_playable=True)
    ):
        raise ReviewConflict("The catalog binding changed. Refresh this review.")
    # Batch approvals also use the manual tier. Only the revision-checked
    # single-review endpoint supplies an explicit recording choice.
    if replacement_requires_individual_bind(old_raw) and (
        match_tier != "manual" or individual_choice != (provider, new)
    ):
        raise ReviewConflict("Bind this exact recording individually from the current review.")
    clean = _public_remote(RemoteTrack.model_validate(new_track), cid)
    conn.execute(
        """UPDATE track_provider_map SET catalog_id=?,raw_json=?,library_item_id=NULL,
        match_tier=?,match_confidence=1.0,updated_at=? WHERE id=?""",
        (new, json.dumps(clean, sort_keys=True), match_tier, now, old["id"]),
    )
    conn.execute(
        """UPDATE tracks SET isrc=coalesce(isrc,?), artwork_url=coalesce(artwork_url,?),
        updated_at=? WHERE canonical_id=?""",
        (clean["isrc"], clean["artwork_url"], now, cid),
    )
    memory = disappearance._hold_memory(conn, provider) or {}
    entries = memory.get("entries", {})
    if not isinstance(entries, dict):
        raise ReviewConflict("Catalog holds could not be verified.")
    removed = entries.pop(old_catalog_id, None)
    if removed is not None:
        _write_snapshot(conn, provider, disappearance.HOLD_MEMORY_SCOPE, memory, now)
    reconcile_provider_fallbacks(conn, cid, provider, now)
    return dict(
        previous=old,
        replacement=_binding(conn, cid, provider),
        before=before,
        after=_track(conn, cid),
        hold=removed,
        market=memory.get("market"),
        generation=memory.get("generation"),
    )


def undo_replacement(conn: sqlite3.Connection, receipt: dict) -> None:
    old = receipt["previous"]
    cid, provider, catalog = old["canonical_id"], old["provider"], old["catalog_id"]
    check_pending_writes(conn, cid, cid)
    if (
        _binding(conn, cid, provider) != receipt["replacement"]
        or _owners(conn, provider, catalog)
        or _track(conn, cid) != receipt["after"]
    ):
        raise ReviewConflict("This recording changed after replacement.")
    if receipt["hold"] is not None:
        memory = disappearance._hold_memory(conn, provider)
        if (
            not memory
            or catalog in memory.get("entries", {})
            or any(memory.get(k) != receipt[k] for k in ("generation", "market"))
        ):
            raise ReviewConflict("Catalog holds changed after replacement.")
        memory["entries"][catalog] = receipt["hold"]
        _write_snapshot(conn, provider, disappearance.HOLD_MEMORY_SCOPE, memory, utcnow())
    conn.execute(
        """UPDATE track_provider_map SET catalog_id=:catalog_id,raw_json=:raw_json,
        library_item_id=:library_item_id, match_tier=:match_tier,match_confidence=:match_confidence,
        updated_at=:updated_at WHERE id=:id""",
        old,
    )
    conn.execute(
        """UPDATE tracks SET isrc=:isrc,artwork_url=:artwork_url,updated_at=:updated_at
        WHERE canonical_id=:canonical_id""",
        dict(receipt["before"], canonical_id=cid),
    )
    reconcile_provider_fallbacks(conn, cid, provider, utcnow())


async def _probe(conn, queries, ids, *, dry_run: bool = False):
    provider = queries.provider
    results = await disappearance.probe_disappeared_recordings(
        queries, ids, conn=conn, market=disappearance.account_market(conn, provider)
    )
    # A Spotify probe spends real quota even during a preview. Keep its
    # Retry-After before converting the response to a generic probe error.
    if conn.in_transaction:
        spotify_limit = provider == "spotify" and any(
            sighting.error == "rate_limit" for sighting in results.values()
        )
        if dry_run and not spotify_limit:
            conn.rollback()
        else:
            if spotify_limit:
                # The probe stages its hold on this connection. A failed guard
                # unwinds the connection without committing it to the new account.
                queries.guard()
            conn.commit()
    if any((provider, catalog) not in results for catalog in ids):
        raise ProviderRequestError("Catalog probe incomplete.")
    errors = {sighting.error for sighting in results.values() if sighting.error}
    if "auth" in errors:
        raise ProviderAuthExpired(generation=None)
    if "rate_limit" in errors:
        raise ProviderRequestError("Catalog probe rate limited.", status=429)
    if "budget" in errors:
        raise BudgetExhausted()
    if errors - {"unplayable"}:
        raise ProviderRequestError("Catalog probe incomplete.")
    return results


def _merge_candidate_metadata(
    search_track: RemoteTrack | None, observed: RemoteTrack
) -> RemoteTrack | None:
    """Merge authoritative exact-ID probe metadata over search metadata, vetoing conflicts."""
    if search_track is None:
        return observed
    s_isrc = normalize_isrc(search_track.isrc)
    o_isrc = normalize_isrc(observed.isrc)
    if s_isrc and o_isrc and s_isrc != o_isrc:
        return None
    same_isrc = bool(s_isrc and o_isrc)
    if recording_conflict(search_track, observed, same_isrc=same_isrc):
        return None
    if (
        search_track.title
        and observed.title
        and not versions_compatible(
            extract_version_tags(search_track.title, search_track.album)[1],
            extract_version_tags(observed.title, observed.album)[1],
        )
    ):
        return None
    if search_track.album and observed.album and (
        distinct_albums(search_track.album, observed.album)
        or not album_versions_compatible(search_track.album, observed.album)
    ):
        return None
    if (
        isinstance(search_track.duration_ms, int)
        and search_track.duration_ms > 0
        and isinstance(observed.duration_ms, int)
        and observed.duration_ms > 0
        and abs(search_track.duration_ms - observed.duration_ms) > 1000
    ):
        return None
    return search_track.model_copy(
        update={
            "artist": observed.artist or search_track.artist,
            "title": observed.title or search_track.title,
            "album": observed.album or search_track.album,
            "duration_ms": observed.duration_ms
            if isinstance(observed.duration_ms, int) and observed.duration_ms > 0
            else search_track.duration_ms,
            "isrc": o_isrc or s_isrc,
            "explicit": observed.explicit
            if observed.explicit is not None
            else search_track.explicit,
            "content_rating": observed.content_rating or search_track.content_rating,
        }
    )


async def _discover(conn, queries, stored, hold, *, dry_run: bool = False):
    provider, old = stored.provider, stored.catalog_id
    if provider == "apple":
        market = disappearance.account_market(conn, "apple")
        if (
            not getattr(queries, "storefront_proven", False)
            or not market
            or getattr(queries, "storefront", None) != market
        ):
            return [], None, None
    # Even a remembered block can become stale if the release comes back.
    seen = (await _probe(conn, queries, [old], dry_run=dry_run))[provider, old]
    verdict = disappearance.classify(stored, seen)
    if not seen.fresh:
        return [], None, verdict
    if verdict.kind == "playable" or not verdict.suppress_removal:
        return [], None, verdict
    if verdict.kind not in KINDS:
        return [], None, verdict
    hits = []
    if stored.isrc and provider != "ytm":
        await queries.fetch_isrcs([{"isrc": stored.isrc}])
        hits = queries.isrc_cache.get(stored.isrc, [])
    if not any(t.catalog_id != old for t in hits):
        terms = catalog_search_terms(stored.artist, stored.title)
        hits = await queries.search(terms[0]) if terms else []
    tracks = {
        t.catalog_id: t
        for t in hits
        if t.provider == provider
        and t.catalog_id != old
        and t.raw_metadata.get("source_type") not in ("upload", "local")
        and t.raw_metadata.get("playable") is not False
    }
    for hint in (verdict.candidate_catalog_id, hold.get("candidate_catalog_id")):
        if isinstance(hint, str) and hint != old and disappearance._trusted_id(provider, hint):
            tracks.setdefault(hint, None)
    live = []
    for (_, catalog), answer in (
        await _probe(conn, queries, list(tracks), dry_run=dry_run)
    ).items():
        if (
            not answer.fresh
            or answer.outcome != "present"
            or answer.catalog_id != catalog
            or disappearance._playable_here(answer) is not True
            or answer.restriction
        ):
            continue
        observed = disappearance._track_from_sighting(provider, answer)
        merged = _merge_candidate_metadata(tracks[catalog], observed)
        if merged is None:
            continue
        public = _public_remote(merged, None)
        public["playable"] = True
        check_evidence = [observed.model_dump()]
        if tracks[catalog] is not None:
            check_evidence.append(_public_remote(tracks[catalog], None))
        if not replacement_compatible(public, check_evidence, require_playable=True):
            continue
        conflict = disappearance._identity_conflict(stored, merged)
        if (
            conflict == "isrc"
            and stored.album
            and merged.album
            and not distinct_albums(stored.album, merged.album)
        ):
            # A changed code needs strict metadata and can only enter human review.
            conflict = disappearance._identity_conflict(replace(stored, isrc=None), merged)
        if not conflict:
            live.append(public)
    reason = (
        "catalog_relink"
        if "relinked" in (verdict.kind, hold.get("kind"))
        else "catalog_replacement"
    )
    return live, reason, verdict


def _rank(conn, stored, candidates):
    cid, provider = stored.canonical_id, stored.provider
    track = _track(conn, cid)
    bindings = conn.execute(
        """SELECT provider,catalog_id,raw_json FROM track_provider_bindings
        WHERE canonical_id=? AND status='active'""",
        (cid,),
    ).fetchall()
    evidence = [disappearance._object(b["raw_json"]) for b in bindings]
    identities = {(b["provider"], b["catalog_id"]) for b in bindings}
    identities.update((p, c) for _, p, c in sibling_identities(conn, [cid]))
    exclusions = load_exclusions(conn)
    code = normalize_isrc(track["isrc"])
    art = track["artwork_url"]
    urls = [e.get("artwork_url") for e in evidence]
    cache = load_cached_fingerprints(conn, [art, *urls, *(c["artwork_url"] for c in candidates)])
    ranked = []
    for candidate in candidates:
        key = (provider, candidate["catalog_id"])
        if key in identities or any(
            pair_excluded(exclusions, *identity, *key) for identity in identities
        ):
            continue
        if not replacement_compatible(candidate, evidence, require_playable=True):
            continue
        owners = _owners(conn, *key)
        if any(row[0] == cid for row in owners):
            continue
        duration = candidate["duration_ms"]
        has_durations = (
            isinstance(duration, int)
            and duration > 0
            and isinstance(stored.duration_ms, int)
            and stored.duration_ms > 0
        )
        gaps = [
            abs(duration - d)
            for d in [stored.duration_ms, *(e.get("duration_ms") for e in evidence)]
            if isinstance(duration, int) and duration > 0 and isinstance(d, int) and d > 0
        ]
        if max(gaps, default=0) > 3000:
            continue
        album = candidate["album"]
        active_albums = [
            a
            for a in (stored.album, *(e.get("album") for e in evidence))
            if isinstance(a, str) and a.strip()
        ]
        same = bool(
            album
            and active_albums
            and all(
                album_versions_compatible(a, album)
                and (not distinct_albums(a, album) or album_variant_compatible(a, album))
                for a in active_albums
            )
        )
        cover = [candidate["artwork_url"]]
        verdict = compare_artwork_urls([art], cover, cache)[0]
        safe = bool(
            code
            and candidate["isrc"] == code
            and candidate.get("playable") is True
            and not owners
            and same
            and verdict == "same"
            and has_durations
            and bool(gaps)
            and max(gaps) <= 1000
            and all(normalize_isrc(e.get("isrc")) in (None, code) for e in evidence)
            and all(compare_artwork_urls([url], cover, cache)[0] != "different" for url in urls)
        )
        ranked.append(((COVER_RANK[verdict], not same, max(gaps, default=0)), candidate, safe))
    ranked.sort(key=lambda item: item[0])
    return [r[1] for r in ranked], len(ranked) == 1 and ranked[0][2]


def _pending(conn, cid, p):
    return (
        conn.execute(
            """SELECT 1 FROM review_queue WHERE canonical_id=? AND source_provider=?
        AND reason IN ('catalog_relink','catalog_replacement') AND status='pending'""",
            (cid, p),
        ).fetchone()
        is not None
    )


def _skipped_same_evidence(conn, cid, p, old, candidate_ids: list[str]) -> bool:
    expected = sorted(candidate_ids)
    for row in conn.execute(
        """SELECT source_track_json, candidates_json FROM review_queue
        WHERE canonical_id=? AND source_provider=?
          AND reason IN ('catalog_relink','catalog_replacement') AND status='skipped'""",
        (cid, p),
    ):
        src = disappearance._object(row["source_track_json"])
        if not isinstance(src, dict) or src.get("catalog_id") != old:
            continue
        try:
            cands = json.loads(row["candidates_json"] or "[]")
        except json.JSONDecodeError:
            continue
        if isinstance(cands, list):
            seen = sorted(
                c["catalog_id"] for c in cands if isinstance(c, dict) and c.get("catalog_id")
            )
            if seen == expected:
                return True
    return False


def _persist_probed_hold(conn, provider, catalog, verdict, market, generation, now):
    memory = disappearance._reusable_memory(conn, provider, market, generation)
    if memory is None:
        memory = {"generation": generation, "market": market, "entries": {}}
    entry = {
        "kind": verdict.kind,
        "blocking": True,
        "explanation": verdict.explanation,
    }
    if verdict.candidate_catalog_id:
        entry["candidate_catalog_id"] = verdict.candidate_catalog_id
    memory["entries"][catalog] = entry
    _write_snapshot(conn, provider, disappearance.HOLD_MEMORY_SCOPE, memory, now)
    return entry


def _clear_recovered(conn, cid, provider, catalog, market, generation, now):
    memory = disappearance._reusable_memory(conn, provider, market, generation)
    if memory is not None and catalog in memory["entries"]:
        memory["entries"].pop(catalog, None)
        _write_snapshot(conn, provider, disappearance.HOLD_MEMORY_SCOPE, memory, now)
    conn.execute(
        """UPDATE review_queue
        SET status='resolved', resolution_json=?, resolved_at=?
        WHERE canonical_id=? AND source_provider=?
          AND reason IN ('catalog_relink','catalog_replacement') AND status='pending'""",
        (json.dumps({"action": "original_recovered", "catalog_id": catalog}), now, cid, provider),
    )


def _decide(
    conn, stored, hold, hits, reason, dry_run, *, verdict=None, market=None, generation=None,
    review_only=False,
):
    cid, p, old = stored.canonical_id, stored.provider, stored.catalog_id
    binding = _binding(conn, cid, p)
    if (
        binding.get("catalog_id") != old
        or disappearance._load_stored(conn, p, cid, old) != stored
        or _hold(conn, p, old, market=market, generation=generation) != hold
    ):
        return "unresolved", []
    candidates, auto = _rank(conn, stored, hits)
    # A relink cannot verify the Apple peer removed by a split. Read the current
    # primary under the writer lock because StoredRecording omits this veto.
    raw = disappearance._object(binding["raw_json"])
    if review_only or replacement_requires_individual_bind(raw):
        auto = False
    if not candidates:
        return "unresolved", []
    if _pending(conn, cid, p):
        return "pending", candidates
    if _skipped_same_evidence(
        conn, cid, p, old, [c["catalog_id"] for c in candidates]
    ):
        return "skipped", candidates
    if auto and dry_run:
        check_pending_writes(conn, cid, cid)
    if not dry_run:
        now = utcnow()
        effective_hold = hold
        if not auto and not effective_hold and verdict is not None and verdict.kind in KINDS:
            effective_hold = _persist_probed_hold(
                conn, p, old, verdict, market, generation, now
            )
        source = disappearance._public_recording(
            stored, effective_hold.get("explanation", verdict.explanation if verdict else "")
        )
        source["artwork_url"] = _track(conn, cid)["artwork_url"]
        if effective_hold:
            source["catalog_hold"] = effective_hold
        resolution = None
        if auto:
            receipt = replace_dead_catalog_binding(
                conn, cid, p, old, candidates[0], match_tier="isrc", now=now
            )
            resolution = json.dumps(dict(action="auto_heal", replacement=receipt))
        conn.execute(
            """INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
          reason,source_track_json,candidates_json,status,resolution_json,created_at,resolved_at)
          VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "rev_" + uuid.uuid4().hex,
                cid,
                p,
                p,
                reason,
                json.dumps(source),
                json.dumps(candidates),
                "resolved" if auto else "pending",
                resolution,
                now,
                now if auto else None,
            ),
        )
    return "auto_heal" if auto else "review", candidates


def _account_generation(store: SecretsStore | None, provider: str) -> str | None:
    if store is None:
        return None
    current = store.read(provider)
    return generation_of(current) if current is not None else None


def _auth_expired(conn, provider: str) -> bool:
    row = conn.execute(
        "SELECT auth_status FROM provider_accounts WHERE provider=?", (provider,)
    ).fetchone()
    return bool(row and row[0] == "expired")


def _hold(conn, provider, catalog, *, market=None, generation=None):
    memory = disappearance._reusable_memory(conn, provider, market, generation)
    if memory is None:
        return {}
    entry = memory["entries"].get(catalog)
    return (
        entry
        if isinstance(entry, dict) and entry.get("blocking") is True and entry.get("kind") in KINDS
        else {}
    )


@spotify_job("review")
async def heal_disappeared(
    db: Database,
    store: SecretsStore,
    *,
    dry_run: bool = True,
    providers: list[str] | None = None,
    canonical_ids: list[str] | None = None,
    max_tracks: int = 20,
    warm_covers: bool = True,
    probe_targets: bool = False,
    http_client: httpx.AsyncClient | None = None,
    delay_seconds: float = 0.25,
) -> dict:
    """Plan or commit local repairs. The caller holds the global job lock."""
    items = []
    clients = {}
    rate_limited_providers = set()
    checked = 0
    budget = min(100, max_tracks)
    # Restrict the scan to held IDs in SQLite before loading provider payloads.
    with db.connect() as conn:
        targets = list(
            conn.execute(
                """
            WITH held AS (
                SELECT s.provider, entry.key AS catalog_id
                FROM sync_snapshots s, json_each(
                    CASE WHEN json_valid(s.snapshot_json) THEN s.snapshot_json END, '$.entries'
                ) entry
                WHERE s.scope=:scope AND entry.type='object'
            )
            SELECT m.canonical_id,m.provider,m.catalog_id,m.raw_json
            FROM track_provider_map m JOIN tracks t USING(canonical_id)
            WHERE m.status='active' AND m.catalog_id!=''
              AND coalesce(t.source_type,'catalog')='catalog'
              AND (:probe OR (m.provider,m.catalog_id) IN (SELECT * FROM held))
              AND (:providers IS NULL OR m.provider IN (SELECT value FROM json_each(:providers)))
              AND (:ids IS NULL OR m.canonical_id IN (SELECT value FROM json_each(:ids)))
            ORDER BY m.id""",
                dict(
                    scope=disappearance.HOLD_MEMORY_SCOPE,
                    probe=bool(probe_targets and canonical_ids),
                    providers=None if providers is None else json.dumps(providers),
                    ids=None if canonical_ids is None else json.dumps(canonical_ids),
                ),
            )
        )
    async with AsyncExitStack() as stack:
        for cid, p, old, raw in targets:
            if budget <= 0 or checked >= budget:
                break
            generation = _account_generation(store, p)
            with db.connect() as conn:
                market = disappearance.account_market(conn, p)
                hold = _hold(conn, p, old, market=market, generation=generation)
                if not hold and not (canonical_ids and probe_targets):
                    continue
                if stored_recording(disappearance._object(raw)).raw_metadata:
                    continue
                stored = disappearance._load_stored(conn, p, cid, old)
                if not stored:
                    continue
                has_pending = _pending(conn, cid, p)
                item = dict(canonical_id=cid, provider=p, old_catalog_id=old, action="unresolved")
                items.append(item)
                if p in rate_limited_providers or disappearance._cooling_down(conn, p):
                    item["action"] = "skipped_cooldown"
                    continue
                if p == "spotify" and not spotify_budget.remaining(db, "review"):
                    item["action"] = "skipped_budget"
                    continue
                if _auth_expired(conn, p):
                    err = ProviderAuthExpired(generation=generation)
                    err.provider = p
                    raise err
            checked += 1
            try:
                if p not in clients:
                    clients[p] = await CatalogQueries.open(p, stack, db, store, delay_seconds)
                    if p == "spotify":
                        clients[p].spotify_budget_job = "review"
                        clients[p].stop_on_limit_or_auth = True
                if has_pending:
                    # Re-probe original ID to invalidate stale pending review if track returned.
                    if p == "apple" and (
                        not getattr(clients[p], "storefront_proven", False)
                        or not market
                        or getattr(clients[p], "storefront", None) != market
                    ):
                        item["action"] = "pending"
                        continue
                    with db.connect() as conn:
                        seen = (await _probe(conn, clients[p], [old], dry_run=dry_run))[p, old]
                    verdict = disappearance.classify(stored, seen)
                    if seen.fresh and (verdict.kind == "playable" or not verdict.suppress_removal):
                        if not dry_run:
                            with db.transaction(immediate=True) as conn:
                                _clear_recovered(
                                    conn, cid, p, old, market, generation, utcnow()
                                )
                        item["action"] = "recovered"
                    else:
                        item["action"] = "pending"
                    continue
                with db.connect() as conn:
                    hits, reason, verdict = await _discover(
                        conn, clients[p], stored, hold, dry_run=dry_run
                    )
                if verdict is not None and (
                    verdict.kind == "playable" or not verdict.suppress_removal
                ):
                    if hold:
                        if not dry_run:
                            with db.transaction(immediate=True) as conn:
                                _clear_recovered(
                                    conn, cid, p, old, market, generation, utcnow()
                                )
                        item["action"] = "recovered"
                    continue
                if not hits:
                    continue
                if warm_covers:
                    await warm_artwork_fingerprints(
                        db, [c["artwork_url"] for c in hits], client=http_client
                    )
                clients[p].guard()
                with db.transaction(immediate=not dry_run) as conn:
                    item["action"], choices = _decide(
                        conn,
                        stored,
                        hold,
                        hits,
                        reason,
                        dry_run,
                        verdict=verdict,
                        market=market,
                        generation=generation,
                    )
                    item["candidate_catalog_ids"] = [c["catalog_id"] for c in choices]
            except BudgetExhausted:
                item["action"] = "skipped_budget"
            except ProviderAuthExpired as exc:
                exc.provider = p
                if not dry_run:
                    await update_account_if_current(
                        provider=p,
                        store=store,
                        db=db,
                        expected_generation=exc.generation or generation,
                        auth_status="expired",
                        last_error="Authentication expired during catalog healing.",
                    )
                raise
            except (
                ProviderRequestError,
                CredentialsChanged,
                YtmRedirectError,
                UnsafeUrlError,
            ) as exc:
                if isinstance(exc, ProviderRequestError) and exc.status == 429:
                    rate_limited_providers.add(p)
                    if p == "spotify":
                        # Probe holds were already handled with their original Retry-After.
                        # Search and token errors carry the generation that made the request.
                        if exc.request_generation:
                            _catalog_hold(db, p, exc, store)
                    elif not dry_run:
                        with db.transaction() as conn:
                            if exc.retry_after or not disappearance._cooling_down(conn, p):
                                set_catalog_cooldown(conn, p, cooldown_deadline(exc.retry_after))
                    item["error"] = "lookup_failed"
                elif isinstance(exc, CredentialsChanged) or (
                    isinstance(exc, ProviderRequestError)
                    and (exc.auth or exc.status in (401, 403))
                ):
                    if not dry_run and not isinstance(exc, CredentialsChanged):
                        await update_account_if_current(
                            provider=p,
                            store=store,
                            db=db,
                            expected_generation=generation,
                            auth_status="expired",
                            last_error="Authentication expired during catalog healing.",
                        )
                    err = ProviderAuthExpired(generation=generation)
                    err.provider = p
                    raise err from exc
                else:
                    item["error"] = "lookup_failed"
            except ReviewConflict:
                item["error"] = "binding_conflict"

    def count(action):
        return sum(i["action"] == action for i in items)

    return dict(
        dry_run=dry_run,
        checked=checked,
        auto_healed=count("auto_heal"),
        queued_reviews=count("review"),
        unresolved=count("unresolved"),
        skipped_cooldown=count("skipped_cooldown"),
        skipped_budget=count("skipped_budget"),
        items=items,
    )
