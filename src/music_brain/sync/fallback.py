"""Outbound release selection. Historical playlist receipts never consult current pointers."""

import sqlite3
from collections.abc import Iterator

from music_brain.ingest.snapshots import (
    _encode_snapshot,
)
from music_brain.matching.recording_groups import excluded_recording_groups
from music_brain.matching.uploads import (
    disputed_private_videos,
)
from music_brain.sync.snapshots import load_json


def private_like_vetoes(conn: sqlite3.Connection) -> set[str]:
    """Logical owners whose private audit no longer appears in either membership list."""
    row = conn.execute(
        """SELECT v.snapshot_hash,v.snapshot_json,s.id FROM sync_snapshots v
           JOIN sync_snapshots s ON s.provider=v.provider AND s.scope='live:likes'
           WHERE v.provider='ytm' AND v.scope='veto:likes'"""
    ).fetchone()
    if not row:
        return set()
    # Corruption must not silently turn a held Like into a public addition.
    try:
        doc = load_json(row[1])
        valid = (
            isinstance(doc, dict) and doc.keys() == {"checkpoint", "private"}
            and type(doc["checkpoint"]) is int and doc["checkpoint"] > 0
            and isinstance(doc["private"], list) and doc["private"]
            and all(
                isinstance(r, dict) and r.keys() == {"canonical_id"}
                and isinstance(r["canonical_id"], str) and r["canonical_id"].strip()
                for r in doc["private"]
            )
            and _encode_snapshot(doc) == tuple(row[:2])
        )
    except (ValueError, RecursionError):
        valid = False
    if not valid:
        raise ValueError("Could not verify private YouTube Music Likes history.")
    # Upserts preserve the checkpoint id across renames and reconnects.
    # An explicitly rebuilt library has a different id.
    return {r["canonical_id"] for r in doc["private"]} if doc["checkpoint"] == row[2] else set()


def eligible_fallbacks(
    conn: sqlite3.Connection,
    *,
    allow_upload_targets: bool,
    slot: tuple[str, str] | None = None,
) -> Iterator[sqlite3.Row]:
    """Valid single-hop pointers before applying source-slot and pending-review blocks."""
    only_slot = "AND f.provider=? AND f.canonical_id=?" if slot else ""
    upload_filter = (
        """
          AND (
              (
                  COALESCE(dst.source_type,'catalog')='catalog'
                  AND NOT CASE WHEN json_valid(m.raw_json)
                               THEN COALESCE(json_extract(m.raw_json,'$.removal_unverified'),0)
                               ELSE 0 END
              )
              OR (
                  dst.source_type='upload'
                  AND f.provider IN ('apple','ytm')
              )
          )
        """
        if allow_upload_targets
        else """
          AND COALESCE(dst.source_type,'catalog')='catalog'
          AND NOT (m.provider='apple' AND m.catalog_id LIKE 'i.%')
          AND NOT CASE WHEN json_valid(m.raw_json)
                       THEN COALESCE(json_extract(m.raw_json,'$.removal_unverified'),0)
                            OR COALESCE(json_extract(m.raw_json,'$.source_type'),'')='upload'
                       ELSE 0 END
        """
    )
    pointers = conn.execute(f"""
        SELECT f.provider, f.canonical_id, f.via_canonical_id, g.group_id, g.revision, m.raw_json,
               m.catalog_id
        FROM track_provider_fallbacks f
        JOIN recording_group_members a ON a.canonical_id=f.canonical_id
        JOIN recording_group_members b ON b.canonical_id=f.via_canonical_id
                                     AND b.group_id=a.group_id
        JOIN recording_groups g ON g.group_id=a.group_id
        JOIN tracks src ON src.canonical_id=f.canonical_id
        JOIN tracks dst ON dst.canonical_id=f.via_canonical_id
        JOIN track_provider_map m ON m.provider=f.provider AND m.canonical_id=f.via_canonical_id
        LEFT JOIN provider_accounts acct ON acct.provider=f.provider
        WHERE COALESCE(src.source_type,'catalog') IN ('catalog','upload')
          {only_slot}
          {upload_filter}
          AND m.status='active' AND trim(m.catalog_id)!=''
          AND COALESCE(acct.auth_status,'') NOT IN ('expired','error')
          AND (acct.catalog_cooldown_until IS NULL
               OR julianday(acct.catalog_cooldown_until)<=julianday('now'))
          AND NOT EXISTS (
              SELECT 1 FROM track_provider_bindings x WHERE x.provider=f.provider
              AND x.catalog_id=m.catalog_id AND x.canonical_id!=f.via_canonical_id
          )
    """, slot or ()).fetchall()
    if pointers:
        excluded = excluded_recording_groups(conn)
        disputed = disputed_private_videos(conn)
        yield from (
            edge for edge in pointers if edge["group_id"] not in excluded
            and not (edge["provider"] == "ytm" and edge["catalog_id"] in disputed)
        )
