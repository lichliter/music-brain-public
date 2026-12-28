"""Read saved Like evidence and validate recording identities."""

import hashlib
import json
from typing import NamedTuple

from music_brain.matching import normalize as norm
from music_brain.matching.matcher import title_features
from music_brain.sync.catalog_lookup import _ytm_private
from music_brain.sync.snapshots import pending_review_blocks
from music_brain.sync.ytm_pages import _PUBLIC_VIDEO_TYPES

_SCOPE = "evidence:ytm-like:v1"
_MAX_COPIES = 10_000
# Preserve the 70-byte per-copy budget, including JSON framing. A full SHA-256
# binding fingerprint, two millisecond offsets and a 12-byte veto digest
# take 64 base64 characters. Truncation can never mean "no handle".
_ORDINARY = {"canonical_id", "catalog_id", "library_item_id", "like_receipt_unverified"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _document(raw):
    """Ambiguous owner or summary fields must not be decided by key order."""
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("Duplicate metadata field.")
        return data

    try:
        return json.loads(raw, object_pairs_hook=unique) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        return None


def _snapshot(conn, scope, *, complete=True):
    row = conn.execute(
        """SELECT id,snapshot_hash,captured_at,snapshot_json FROM sync_snapshots
           WHERE provider='ytm' AND scope=? AND latest_read_complete=?""", (scope, complete)
    ).fetchone()
    if not row or not isinstance(row[3], str):
        return None
    if scope == _SCOPE and len(row[3]) > 70 * _MAX_COPIES + 1024:
        return None
    if hashlib.sha256(row[3].encode()).hexdigest() != row[1]:
        return None
    return row


def _public(meta, owner, video, handle):
    return (
        isinstance(meta, dict) and not _ytm_private(meta)
        and meta.get("provider", "ytm") == "ytm" and meta.get("canonical_id", owner) == owner
        and all(meta.get(key, video) == video for key in ("catalog_id", "videoId", "video_id"))
        and meta.get("source_type") in (None, "catalog")
        and meta.get("source_kind") in (None, "catalog")
        and meta.get("isPrivate", False) is False and meta.get("isPlayable", True) is True
        and meta.get("isDisabled", False) is False and meta.get("allowRatings", True) is True
        and all(meta.get(key) in (None, *_PUBLIC_VIDEO_TYPES)
                for key in ("videoType", "musicVideoType"))
        and (meta.get("album_id") is None or (
            isinstance(meta["album_id"], str) and meta["album_id"]
            and meta["album_id"] == meta["album_id"].strip()
        ))
        and meta.get("library_item_id") in (None, handle)
        and meta.get("setVideoId") in (None, handle)
        and meta.get("ytm_like_verified", True) is True
        and meta.get("likeStatus", "LIKE") == "LIKE" and meta.get("isAvailable", True) is True
        and meta.get("is_playable", True) is True and meta.get("playable", True) is True
        and not any(meta.get(flag) for flag in (
            "ytm_like_disputed", "ytm_parse_failure", "ytm_swap_projected", "ytm_video_swap",
            "removal_unverified", "retained_coverage", "like_receipt_unverified",
            "linked_from", "linked_from_id", "restriction", "restrictions", "rating_conflict",
            "resolved_purchase", "is_local", "local_file_path",
            "binding_canonical_id", "logical_canonical_id", "representation", "like_claims",
        ))
    )


class _Label(NamedTuple):
    artist: str
    title: str
    album: str


def _literal(value):
    # Folding punctuation into spaces can turn two artists into a single
    # different artist, or turn an edition suffix into ordinary title text.
    return " ".join(value.lower().split()) if isinstance(value, str) else ""


def _label_agrees(part, label):
    if any(
        key in part and _literal(part[key]) != expected
        for key, expected in (
            ("artist", label.artist), ("artistName", label.artist), ("title", label.title),
            ("name", label.title), ("album", label.album), ("albumName", label.album),
        )
    ):
        return False
    if "artists" in part:
        artists = part["artists"]
        if not isinstance(artists, list):
            return False
        names = [_literal(a.get("name") if isinstance(a, dict) else a) for a in artists]
        if not all(names) or ", ".join(names) != label.artist:
            return False
    if "tags" in part or part.get("norm_title"):
        features = title_features(*label)
        if (
            part.get("norm_title", "") not in ("", features.norm_title)
            or "tags" in part and part["tags"] != sorted(features.tags)
        ):
            return False
    return (
        part.get("norm_artist", "") in ("", norm.normalize_text(label.artist))
        and part.get("norm_album", "") in ("", norm.normalize_album(label.album))
    )


def _blocked(conn, exemptions=frozenset()):
    owners = set().union(*pending_review_blocks(conn).values())
    # Agreement can collect fresh positives for an exact repeated gain.
    # An absence, a different receipt or another dispute still vetoes it.
    owners.update(
        cid for sid, cid, absent, provider, scope in conn.execute(
            """SELECT r.snapshot_id, r.canonical_id, r.observed_absent, s.provider, s.scope
               FROM contradicted_like_receipts r LEFT JOIN sync_snapshots s ON s.id=r.snapshot_id"""
        )
        if absent != 0 or (sid, cid) not in exemptions
        or (provider, scope) not in (
            ("spotify", "live:likes"), ("apple", "live:likes"), ("apple", "live:apple_library"),
            ("ytm", "live:likes"),  # Only when a proven new peer add also returned unverified.
        )
    )
    owners.update(cid for cid, in conn.execute(
        """SELECT canonical_id FROM routine_like_conflicts
           UNION ALL SELECT canonical_id FROM routine_like_absences
           UNION ALL SELECT canonical_id FROM pending_removal_evidence
           UNION ALL SELECT canonical_id FROM split_guards
           UNION ALL SELECT canonical_id FROM recording_group_members
           UNION ALL SELECT canonical_id FROM track_provider_aliases
           UNION ALL SELECT canonical_id FROM track_provider_fallbacks
           UNION ALL SELECT via_canonical_id FROM track_provider_fallbacks
           UNION ALL SELECT logical_canonical_id FROM like_fallback_claims
           UNION ALL SELECT binding_canonical_id FROM like_fallback_claims
           UNION ALL SELECT canonical_id FROM shared_like_resolutions"""
    ))
    videos = {v for v, in conn.execute(
        """SELECT physical_catalog_id FROM shared_like_absences WHERE provider='ytm'
           UNION ALL SELECT physical_catalog_id FROM shared_like_resolutions WHERE provider='ytm'
           UNION ALL SELECT physical_catalog_id FROM like_fallback_claims WHERE provider='ytm'
           UNION ALL SELECT catalog_id_a FROM manual_exclusions WHERE provider_a='ytm'
           UNION ALL SELECT catalog_id_b FROM manual_exclusions WHERE provider_b='ytm'
           UNION ALL SELECT json_extract(prior_json,'$[0].catalog_id')
             FROM pending_removal_evidence WHERE source='ytm' AND source_scope='likes'
           UNION ALL SELECT json_extract(target_key,'$[1]')
             FROM pending_removal_evidence WHERE destination='ytm' AND destination_scope='likes'
           UNION ALL SELECT json_extract(observed_key,'$[1]')
             FROM pending_removal_evidence WHERE destination='ytm' AND destination_scope='likes'"""
    )}
    return owners, videos
