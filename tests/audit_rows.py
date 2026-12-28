"""Seed historical audit reviews for tests of the review and sync paths."""

import json
import uuid
from contextlib import nullcontext

from music_brain.db import Database
from music_brain.matching.reviews import _public_bindings, _storefront
from music_brain.models import ReviewResearchIn


def _audit_representative(conn, cid):
    bindings = _public_bindings(conn, cid, _storefront(conn))
    track = bindings[0]
    display = conn.execute("SELECT * FROM tracks WHERE canonical_id=?", (cid,)).fetchone()
    for key in ("artist", "title", "album"):
        track[key] = track[key] or display["display_" + key]
    return track


def enqueue_audit_review(
    db, *, reason, note, source_canonical_id=None, target_canonical_id=None,
    canonical_id=None, confidence_tier=None, sources=None,
):
    cid = canonical_id or source_canonical_id
    target = target_canonical_id
    research = ReviewResearchIn(note=note, sources=sources or [])
    with db.transaction(immediate=True) if isinstance(db, Database) else nullcontext(db) as conn:
        source = _audit_representative(conn, cid)
        candidate = _audit_representative(conn, target) if target else None
        if confidence_tier:
            source["confidence_tier"] = confidence_tier
        review_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO review_queue (
                review_id, source_provider, target_provider, canonical_id, source_track_json,
                candidates_json, reason, research_json
            ) VALUES (?,?,?,?,?,?,?,?)""",
            (review_id, source["provider"], (candidate or source)["provider"], cid,
             json.dumps(source), json.dumps([candidate] if candidate else []), reason,
             research.model_dump_json()),
        )
        return review_id
