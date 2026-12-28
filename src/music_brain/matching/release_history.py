"""Identify surviving physical recordings from resolved canonical merges."""

import json
from collections import defaultdict


def _load_json(raw: object):
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def merged_sources(conn, *, catalog_ids=None):
    """Index by physical source. Canonical IDs may be rewritten by later merges."""
    history = defaultdict(list)
    # Avoid decoding the entire review history for a single Library page.
    selected = json.dumps(sorted(catalog_ids)) if catalog_ids is not None else None
    for row in conn.execute(
        """
        SELECT canonical_id, source_provider, target_provider, source_track_json,
               candidates_json, resolution_json, reason
        FROM review_queue WHERE status='resolved' AND json_valid(resolution_json)
          AND json_extract(resolution_json,'$.action')='merge'
          AND (reason='duplicate_recording'
               OR resolution_json->>'previous_canonical_id' IS NOT NULL)
          AND (:selected IS NULL OR coalesce(
                resolution_json->>'source_catalog_id',
                CASE WHEN json_valid(source_track_json) THEN source_track_json->>'catalog_id' END
              ) IN (SELECT value FROM json_each(:selected)))
    """,
        {"selected": selected},
    ):
        decision = _load_json(row["resolution_json"])
        target = decision.get("target_canonical_id") or row["canonical_id"]
        previous = decision.get("previous_canonical_id")
        if decision.get("bind") or (previous and previous == target):
            continue
        source = _load_json(row["source_track_json"])
        source = source if isinstance(source, dict) else {}
        provider = (
            decision.get("source_provider") or source.get("provider") or row["source_provider"]
        )
        catalog = decision.get("source_catalog_id") or source.get("catalog_id")
        if not isinstance(catalog, str) or not isinstance(provider, str):
            continue
        candidates = _load_json(row["candidates_json"])
        peers = set()
        for item in candidates if isinstance(candidates, list) else ():
            if not isinstance(item, dict) or item.get("canonical_id") not in (None, target):
                continue
            p = item.get("provider") or row["target_provider"]
            if isinstance(p, str) and isinstance(item.get("catalog_id"), str):
                peers.add((p, item["catalog_id"]))
        if isinstance(decision.get("target_catalog_id"), str) and isinstance(
            decision.get("target_provider") or row["target_provider"], str
        ):
            peers = {
                (
                    decision.get("target_provider") or row["target_provider"],
                    decision["target_catalog_id"],
                )
            }
        history[provider, catalog].append((row["canonical_id"] or target, peers))
    return history


def surviving_merges(history, cid, active):
    """Require both physical sides when the review recorded a destination ID."""
    return {
        key
        for key in active
        if any(
            (peers & (active - {key}) if peers else cid == target and len(active) > 1)
            for target, peers in history.get(key, ())
        )
    }
