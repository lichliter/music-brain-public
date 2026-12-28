"""Zero-quota local matching for Apple library songs and personal uploads."""

import json
from typing import Any

from music_brain.db import utcnow
from music_brain.ingest.models import valid_library_song_id
from music_brain.ingest.snapshots import _encode_snapshot, _write_snapshot
from music_brain.matching.exclusions import load_exclusions, pair_excluded
from music_brain.matching.normalize import normalize_album
from music_brain.matching.recording_groups import reconcile_provider_fallbacks

YTM_UPLOAD_INVENTORY_ORIGIN = "ytm_upload_inventory"
APPLE_UPLOAD_STATUSES = ("Matched", "Purchased", "Uploaded")

# A non-active mapping can still reserve its saved file. Pairing an
# apparently missing provider must not overwrite or revive that mapping.
_APPLE_FILE_SLOT = f"""(m.provider='apple' AND CASE WHEN json_valid(m.raw_json)
    THEN json_extract(m.raw_json,'$.apple_cloud_status') IN {APPLE_UPLOAD_STATUSES}
    END IS TRUE)"""

# Pairing must preserve a file slot even when a different handle is proposed.
# json_tree visits repeated keys that json_extract would silently skip. These
# claims can veto a replacement without certifying anyone's Cloud Status.
_APPLE_PAIRING_FILE = f"""(m.provider='apple' AND (
    m.catalog_id GLOB 'i.*' OR m.library_item_id GLOB 'i.*'
    OR CASE WHEN m.raw_json IS NULL THEN 0 WHEN NOT json_valid(m.raw_json) THEN 1
    ELSE EXISTS (
        SELECT 1 FROM json_tree(m.raw_json) AS file
        WHERE (file.key='apple_cloud_status' AND file.atom IN {APPLE_UPLOAD_STATUSES})
           OR (file.key IN ('source_type','source_kind') AND file.atom IN ('upload','purchase'))
           OR (file.key='apple_library_only' AND file.atom)
           OR (file.key IN ('library_id','library_item_id','id','catalog_id','catalogId')
               AND file.atom GLOB 'i.*')
    ) END
) IS TRUE)"""

# An Apple library file can have a public song number. Its independently
# verified Cloud Status belongs to the physical binding, even before a split.
# Probe both owner indexes directly when filtering a single tracks row (t).
APPLE_CLOUD_UPLOAD_OWNER = f"""EXISTS (
    SELECT 1 FROM (
        SELECT raw_json FROM track_provider_map
        WHERE canonical_id=t.canonical_id AND provider='apple'
          AND status='active' AND catalog_id!=''
        UNION ALL
        SELECT raw_json FROM track_provider_aliases
        WHERE canonical_id=t.canonical_id AND provider='apple'
    ) apple
    WHERE CASE WHEN json_valid(apple.raw_json)
               THEN json_extract(apple.raw_json,'$.apple_cloud_status')
                    IN {APPLE_UPLOAD_STATUSES} END
)"""

# For a tracks row aliased as t. Shelf discovery identifies a video, but
# authorizes no pairing or publication. An ordinary paired upload can also
# have a manual tier, so the tier alone does not identify the shelf.
STANDALONE_YTM_INVENTORY = f"""(t.source_type IS 'upload' AND EXISTS (
    SELECT 1 FROM track_provider_map shelf
    WHERE shelf.canonical_id=t.canonical_id AND shelf.provider='ytm'
      AND CASE WHEN json_valid(shelf.raw_json)
               THEN json_extract(shelf.raw_json,'$.origin')='{YTM_UPLOAD_INVENTORY_ORIGIN}' END
))"""


def catalog_identity_owners(conn) -> set[str]:
    """Active public peers take precedence over an inherited upload classification."""
    return {
        cid for cid, provider, catalog in conn.execute(
            """SELECT canonical_id,provider,catalog_id FROM track_provider_map
                WHERE status='active' AND catalog_id IS NOT NULL
                  AND provider IN ('spotify','apple')""",
        )
        if provider == "spotify" or not valid_library_song_id(catalog)
    }


def disputed_private_videos(conn) -> set[str]:
    """Video IDs only. A veto can outlive a binding and never supplies an owner."""
    row = conn.execute(
        """SELECT snapshot_hash,snapshot_json FROM sync_snapshots
           WHERE provider='ytm' AND scope='veto:private_videos'"""
    ).fetchone()
    if not row:
        return set()
    doc = json.loads(row[1])
    if not (
        isinstance(doc, dict) and doc.keys() == {"videos"} and isinstance(doc["videos"], list)
        and all(isinstance(v, str) and v for v in doc["videos"])
        and _encode_snapshot(doc) == tuple(row)
    ):
        raise ValueError("Could not verify disputed YouTube Music videos.")
    return set(doc["videos"])


def remember_disputed_videos(conn, videos: set[str]) -> None:
    """Keep disputes separate from both membership checkpoints and private pins."""
    prior = disputed_private_videos(conn)
    if videos - prior:
        _write_snapshot(
            conn, "ytm", "veto:private_videos", {"videos": sorted(prior | videos)},
            utcnow(), fresh=False,
        )


def private_video_owners(conn) -> dict[str, str]:
    """Physical copies, including private videos on pre-upload catalog tracks."""
    return dict(conn.execute("""
        SELECT catalog_id,canonical_id FROM track_provider_bindings
        WHERE provider='ytm' AND status='active' AND catalog_id IS NOT NULL
          AND CASE WHEN json_valid(raw_json)
                   THEN json_extract(raw_json, '$.source_type')='upload' END
    """))


def restricted_video_owners(conn) -> dict[str, str]:
    """Existing active bindings for removal and publication vetoes only."""
    owners = private_video_owners(conn)
    if disputed := disputed_private_videos(conn):
        owners.update(conn.execute(
            """SELECT catalog_id,canonical_id FROM track_provider_bindings
               WHERE provider='ytm' AND status='active'
                 AND catalog_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(disputed)),),
        ))
    return owners


def restricted_video_ids(conn) -> set[str]:
    """Include unbound disputes when checking whether a read can be public."""
    return private_video_owners(conn).keys() | disputed_private_videos(conn)


def remember_private_videos(conn, videos: set[str]) -> None:
    """Protect a private binding even when its legacy canonical owner is catalog."""
    if not videos:
        return
    for table in ("track_provider_map", "track_provider_aliases"):
        conn.execute(
            f"""
            UPDATE {table}
            SET raw_json=json_set(COALESCE(raw_json, '{{}}'), '$.source_type', 'upload')
            WHERE provider='ytm' AND catalog_id IN (SELECT value FROM json_each(?))
              AND CASE WHEN raw_json IS NULL THEN 1 WHEN json_valid(raw_json)
                       THEN json_type(raw_json)='object'
                         AND json_extract(raw_json, '$.source_type') IS NOT 'upload'
                       ELSE 0 END
            """,
            (json.dumps(sorted(videos)),),
        )


def strict_upload_pairs(apple: list[dict], ytm: list[dict]) -> list[tuple[dict, dict]]:
    """Apple/YouTube pairs whose metadata matches in exactly one direction each."""
    return classify_upload_pairs(apple, ytm)["pairs"]


class _SavedFields(tuple):
    """Keep every JSON member so a repeated key cannot hide a file reservation."""


def _physical_ids(record: object, *, apple: bool) -> set[str]:
    """Read file identities only, excluding purchase numbers and playlist handles."""
    if isinstance(record, dict):
        entries = record.items()
    elif isinstance(record, _SavedFields):
        entries = record
    else:
        return set()
    fields = (("id", "library_id", "library_item_id", "catalog_id", "catalogId") if apple
              else ("id", "video_id", "videoId", "catalog_id"))
    ids = set()
    for field, item in entries:
        if field in fields and (value := _text(item)):
            if not apple or valid_library_song_id(value):
                ids.add(value)
        elif field in ("raw_metadata", "attributes", "playParams"):
            ids.update(_physical_ids(item, apple=apple))
    return ids


def _apple_playback_conflict(record: dict, key: str) -> bool:
    """An explicit library playback ID must agree even when it is malformed."""
    if "playParams" in record:
        play = record["playParams"]
        if not isinstance(play, dict) or play.get("id", key) != key:
            return True
    return any(
        isinstance(part, dict) and _apple_playback_conflict(part, key)
        for part in (record.get("raw_metadata"), record.get("attributes"))
    )


def _disputed_ids(records: list[dict], *, apple: bool) -> set[str]:
    """A physical file must have one identity and one input row before matching."""
    seen, disputed = set(), set()
    for record in records:
        if not isinstance(record, dict):
            continue
        key = _record_id(record)
        if (record.get("_identity_conflict") or (key and key in seen)
                or (apple and _apple_playback_conflict(record, key))):
            disputed.add(key)
        seen.add(key)
        ids = _physical_ids(record, apple=apple)
        if ids - {key}:
            disputed.add(key)
            disputed.update(ids)
    return disputed


def classify_upload_pairs(apple: list[dict], ytm: list[dict]) -> dict[str, Any]:
    disputed_apple = _disputed_ids(apple, apple=True)
    disputed_ytm = _disputed_ids(ytm, apple=False)
    apple_counts = [0] * len(apple)
    ytm_counts = [0] * len(ytm)
    hits: list[tuple[int, int]] = []
    by_album = {}
    for j, video in enumerate(ytm):
        if album := normalize_album(video.get("album") or ""):
            by_album.setdefault(album, []).append((j, video))
    for i, song in enumerate(apple):
        for j, video in by_album.get(normalize_album(song.get("album") or ""), ()):
            if _ytm_apple_relation(video, song) == "match":
                apple_counts[i] += 1
                ytm_counts[j] += 1
                hits.append((i, j))
    ambiguous_apple = {
        i for i, row in enumerate(apple) if apple_counts[i] > 1 or _record_id(row) in disputed_apple
    }
    ambiguous_ytm = {
        j for j, row in enumerate(ytm) if ytm_counts[j] > 1 or _record_id(row) in disputed_ytm
    }
    pairs = [
        (apple[i], ytm[j]) for i, j in hits if i not in ambiguous_apple and j not in ambiguous_ytm
    ]
    return {"pairs": pairs, "ambiguous": len(ambiguous_apple) + len(ambiguous_ytm)}


def _upsert_apple_library(conn, canonical_id: str, song: dict, now: str) -> None:
    _upsert_provider(
        conn,
        canonical_id,
        "apple",
        song["id"],
        song["id"],
        {
            "apple_library_only": True,
            "removal_unverified": True,
            "source_kind": song["source_kind"],
            "artist": song["artist"],
            "title": song["title"],
            "album": song["album"],
            "duration_ms": song["duration_ms"],
            "library_id": song["id"],
            "catalog_id": song["id"],
        },
        now,
    )


def bind_library_twin(conn, canonical_id: str, song: dict) -> bool:
    """Give an upload its copy in the Apple library, which no recording has yet.

    The caller decided that both are one file. This only refuses what must never
    be overwritten: a saved file, an answer from Review, and an exclusion.
    """
    if (
        not _unpaired_upload(conn, canonical_id, "apple")
        or not valid_library_song_id(song["id"])
        or song["id"] in _apple_library_handles(conn)
        or conn.execute(
            "SELECT 1 FROM track_provider_map WHERE canonical_id=? AND provider='apple' "
            "AND (match_tier='manual' OR status='needs_review')", (canonical_id,),
        ).fetchone()
    ):
        return False
    exclusions = load_exclusions(conn)
    if any(
        pair_excluded(exclusions, "apple", song["id"], provider, key)
        for provider, key in conn.execute(
            "SELECT provider, catalog_id FROM track_provider_bindings "
            "WHERE canonical_id=? AND status='active' AND catalog_id!=''", (canonical_id,),
        )
    ):
        return False
    _upsert_apple_library(conn, canonical_id, song, utcnow())
    return True


def _upsert_provider(
    conn,
    canonical_id: str,
    provider: str,
    catalog_id: str,
    library_item_id: str | None,
    raw: dict,
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO track_provider_map (
            canonical_id, provider, catalog_id, library_item_id, match_tier,
            match_confidence, status, raw_json, updated_at
        ) VALUES (?, ?, ?, ?, 'strict_meta', 0.9, 'active', ?, ?)
        ON CONFLICT(canonical_id, provider) DO UPDATE SET
            catalog_id=excluded.catalog_id,
            library_item_id=excluded.library_item_id,
            match_tier='strict_meta',
            match_confidence=0.9,
            status='active',
            raw_json=excluded.raw_json,
            updated_at=excluded.updated_at
        WHERE track_provider_map.match_tier != 'manual'
        """,
        (
            canonical_id,
            provider,
            catalog_id,
            library_item_id,
            json.dumps(raw, sort_keys=True),
            now,
        ),
    )
    reconcile_provider_fallbacks(conn, canonical_id, provider, now)


def _apple_library_handles(conn) -> set[str]:
    """Reserve either spelling of a saved file, including aliases and inactive rows."""
    reserved = set()
    for catalog, handle, raw in conn.execute("""
        SELECT catalog_id,library_item_id,raw_json FROM track_provider_bindings
        WHERE provider='apple'
    """):
        handles = {value for value in (catalog, handle) if valid_library_song_id(value)}
        if raw:
            try:
                saved = json.loads(raw, object_pairs_hook=_SavedFields)
                handles.update(_physical_ids(saved, apple=True))
            except (ValueError, RecursionError):
                # Malformed metadata cannot cancel a reservation in either column.
                pass
        reserved.update(handles)
    return reserved


def _unpaired_upload(conn, canonical_id: str, missing_provider: str) -> bool:
    row = conn.execute(
        "SELECT source_type FROM tracks WHERE canonical_id=?", (canonical_id,)
    ).fetchone()
    if row is None or row["source_type"] != "upload":
        return False
    other = conn.execute(
        f"""
        SELECT status, catalog_id, {_APPLE_PAIRING_FILE} AS apple_file FROM track_provider_map m
        WHERE canonical_id=? AND provider=?
        """,
        (canonical_id, missing_provider),
    ).fetchone()
    return other is None or (
        not other["apple_file"] and (other["status"] != "active" or not other["catalog_id"])
    )


def _record_id(record: dict) -> str:
    for key in ("id", "library_id", "catalog_id", "video_id"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _ytm_apple_relation(ytm_side: dict, apple_side: dict) -> str:
    from music_brain.matching.matcher import metadata_relation

    return metadata_relation(
        artist=ytm_side.get("artist") or "",
        title=ytm_side.get("title") or "",
        album=ytm_side.get("album") or "",
        duration_ms=ytm_side.get("duration_ms"),
        provider="ytm",
        other_provider="apple",
        other_artist=apple_side.get("artist") or "",
        other_title=apple_side.get("title") or "",
        other_album=apple_side.get("album") or "",
        other_duration_ms=apple_side.get("duration_ms"),
    )


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()
