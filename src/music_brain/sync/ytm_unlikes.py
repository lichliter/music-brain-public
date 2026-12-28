"""Check that a catalog binding is a public recording with an undisputed owner."""

from __future__ import annotations

from music_brain.matching.normalize import (
    normalize_isrc,
)
from music_brain.sync import catalog_disappearance as catalog
from music_brain.sync.snapshots import load_json


def _ordinary(meta, provider, cid, video, handle):
    return (
        isinstance(meta, dict) and meta.get("provider", provider) == provider
        and meta.get("canonical_id", cid) == cid and meta.get("library_item_id") in (None, handle)
        and meta.get("source_kind") in (None, "catalog")
        and meta.get("catalog_id", video) == video and meta.get("source_type") in (None, "catalog")
        and (provider != "spotify" or meta.get("id", video) == video)
        and meta.get("is_playable", True) is True and meta.get("playable", True) is True
        and meta.get("isAvailable", True) is True and meta.get("isPrivate", False) is False
        and (not meta.get("isrc") or normalize_isrc(meta["isrc"]))
        and not any(meta.get(flag) for flag in (
            "linked_from", "linked_from_id", "restriction", "restrictions", "retained_coverage",
            "removal_unverified", "like_receipt_unverified", "ytm_swap_projected",
            "rating_conflict", "resolved_purchase", "is_local", "local_file_path",
            "spotify_unlike_veto", "spotify_pending_copy", "catalog_hold", "catalog_retry_only",
            "apple_library_only", "rating_only",
            "binding_canonical_id", "logical_canonical_id", "representation", "like_claims",
        ))
    )


def _primary(conn, cid, provider, video):
    """Do not let a primary hide another reservation, even an inactive one."""
    if not isinstance(video, str) or not catalog._trusted_id(provider, video):
        return None
    slot = conn.execute(
        """SELECT * FROM track_provider_map m
           WHERE canonical_id=? AND provider=? AND catalog_id=? AND status='active' AND m.id>0
             AND NOT EXISTS (SELECT 1 FROM track_provider_aliases a
                             WHERE a.canonical_id=m.canonical_id)
             AND NOT EXISTS (SELECT 1 FROM track_provider_bindings b WHERE b.provider=m.provider
                 AND b.id!=m.id AND (b.catalog_id=m.catalog_id
                                     OR b.library_item_id=m.library_item_id))
             AND NOT EXISTS (SELECT 1 FROM manual_exclusions WHERE
                 (provider_a=m.provider AND catalog_id_a=m.catalog_id)
                 OR (provider_b=m.provider AND catalog_id_b=m.catalog_id))
             AND NOT EXISTS (SELECT 1 FROM shared_like_absences
                 WHERE provider=m.provider AND physical_catalog_id=m.catalog_id)""",
        (cid, provider, video),
    ).fetchone()
    if not slot:
        return None
    raw = load_json(slot["raw_json"])
    identity = provider, cid, video, slot["library_item_id"]
    if not _ordinary(raw, *identity) or not _ordinary(raw.get("raw_metadata", {}), *identity):
        return None
    return slot
