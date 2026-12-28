"""Choose an outbound catalog copy without changing any binding or receipt."""

import sqlite3
from collections.abc import Iterable
from dataclasses import KW_ONLY, dataclass

from music_brain.constants import PROVIDERS
from music_brain.ingest.album_context import positive, valid_album_id
from music_brain.ingest.playback import apple_playback, spotify_playback, ytm_playback
from music_brain.matching.normalize import (
    extract_version_tags,
    normalize_isrc,
    normalize_text,
)
from music_brain.matching.uploads import (
    YTM_UPLOAD_INVENTORY_ORIGIN,
    disputed_private_videos,
)


@dataclass(frozen=True, slots=True)
class KnownId:
    """Verified means this public copy independently passed identity and release checks."""

    catalog_id: str
    _: KW_ONLY
    media: str
    playable: bool | None
    verified: bool
    quality: int = 0


def _public_id(provider: str, catalog: object) -> bool:
    # Catalog lookup itself uses the add resolver.
    from music_brain.sync.catalog_disappearance import _trusted_id

    return isinstance(catalog, str) and _trusted_id(provider, catalog)


def choose_addition(provider: str, candidates: Iterable[KnownId]) -> str | None:
    """A better format can break a tie only between eligible copies of the same release."""
    if provider not in PROVIDERS:
        return None
    scores: dict[str, int] = {}
    rejected = set()
    for item in candidates:
        catalog = item.catalog_id
        if not _public_id(provider, catalog):
            continue
        if (
            item.verified is not True
            or item.playable is not True
            or item.media != "audio"
            or type(item.quality) is not int
            or scores.get(catalog, item.quality) != item.quality
        ):
            rejected.add(catalog)
        else:
            scores[catalog] = item.quality
    return min(scores.keys() - rejected, key=lambda key: (-scores[key], key), default=None)


_HOLDS = (
    "restriction",
    "restrictions",
    "linked_from",
    "linked_from_id",
    "catalog_hold",
    "removal_unverified",
    "like_receipt_unverified",
    "rating_conflict",
    "retained_coverage",
    "apple_library_only",
    "is_local",
    "local_file_path",
    "isPrivate",
    "unavailable",
    "catalog_retry_only",
    "ytm_swap_projected",
    "ytm_video_swap",
    "ytm_parse_failure",
    "ytm_private_disputed",
    "resolved_purchase",
    "rating_only",
    "isDisabled",
    "binding_canonical_id",
    "representation",
    "copy_conflict",
    "playback_restricted",
)
_LABELS = ("artist", "title", "album")
_SLOTS = ("track_number", "disc_number", "total_tracks")
_RELEASE_FIELDS = (*_SLOTS, "album_type")
_PLAYABLE = ("is_playable", "playable", "isAvailable")


def _native(part, provider, catalog):
    if provider == "ytm":
        return ytm_playback(part)
    if provider == "apple":
        return apple_playback(part, catalog)
    return spotify_playback(part)


def _facts(raw: dict, provider: str, catalog: str, market: str | None) -> dict | None:
    """Read provider and normalized facts together. Neither overrides a contrary observation."""
    from music_brain.sync.catalog_lookup import _ytm_private

    if not isinstance(raw, dict) or _ytm_private(raw):
        return None
    facts = {}
    labels = set()
    playable = set()
    media = set()
    for part in (raw, raw.get("raw_metadata", {}), raw.get("attributes", {})):
        if not isinstance(part, dict) or any(part.get(key) for key in _HOLDS):
            return None
        if (
            part.get("provider", provider) != provider
            or part.get("source_type") not in (None, "catalog")
            or part.get("source_kind") not in (None, "catalog")
            or part.get("origin") == YTM_UPLOAD_INVENTORY_ORIGIN
            or part.get("verified", True) is not True
            or part.get("isPlayable", True) is not True
            or part.get("isPrivate", False) is not False
            or part.get("isDisabled", False) is not False
            or part.get("linked_from") is not None
        ):
            return None
        id_fields = (
            ("catalog_id", "videoId", "video_id") if provider == "ytm" else ("catalog_id", "id")
        )
        for key in id_fields:
            if key in part:
                if part[key] != catalog:
                    return None
                facts["catalog_id"] = catalog
        if "available_markets" in part:
            markets = part["available_markets"]
            if (
                not isinstance(markets, list)
                or not isinstance(market, str)
                or market.upper() not in markets
            ):
                return None
        native = _native(part, provider, catalog)
        for evidence in (part, native):
            if "media" in evidence:
                if evidence["media"] not in ("audio", "video"):
                    return None
                media.add(evidence["media"])
        if "is_playable" in native:
            playable.add(native["is_playable"])
        if provider == "ytm" and (
            part.get("resultType") not in (None, "song")
            or part.get("musicVideoType") not in (None, "MUSIC_VIDEO_TYPE_ATV")
        ):
            media.add("video")
        if provider == "spotify" and part.get("type") not in (None, "track"):
            return None
        for key in _PLAYABLE:
            if part.get(key) is not None:
                if type(part[key]) is not bool:
                    return None
                playable.add(part[key])
        for key in ("explicit", "isExplicit"):
            if part.get(key) is not None:
                if type(part[key]) is not bool:
                    return None
                labels.add(part[key])
        for key in ("content_rating", "contentRating"):
            if part.get(key):
                rating = str(part[key]).strip().lower()
                if rating not in ("explicit", "clean", "cleaned"):
                    return None
                labels.add(rating == "explicit")
        for key in (
            *_LABELS,
            *_SLOTS,
            "canonical_id",
            "duration_ms",
            "isrc",
            "album_id",
            "album_type",
            "audio_traits",
        ):
            value = part.get(key)
            if value in (None, ""):
                continue
            if key in (*_SLOTS, "duration_ms"):
                if not positive(value):
                    return None
            elif key == "audio_traits":
                if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
                    return None
                value = frozenset(value)
            elif not isinstance(value, str):
                return None
            elif key == "isrc":
                value = normalize_isrc(value)
                if not value:
                    return None
            elif key == "album_id" and not valid_album_id(provider, value):
                return None
            if facts.setdefault(key, value) != value:
                return None
    if len(media) > 1 or len(labels) > 1 or len(playable) > 1:
        return None
    facts["media"] = next(iter(media), None)
    facts["playable"] = next(iter(playable), None)
    facts["explicit"] = next(iter(labels), None)
    facts["provider"] = provider
    return facts


def _same_release(left: dict, right: dict) -> bool:
    """Keep full edition text. Even a shared ISRC cannot override a conflicting release."""
    for key in _LABELS:
        if right.get(key) and (
            not isinstance(right[key], str)
            or normalize_text(left[key]) != normalize_text(right[key])
        ):
            return False
    if (
        right.get("title")
        and right.get("album")
        and (
            extract_version_tags(left["title"], left["album"])[1]
            != extract_version_tags(right["title"], right["album"])[1]
        )
    ):
        return False
    if right.get("duration_ms") is not None and (
        not positive(right["duration_ms"]) or abs(left["duration_ms"] - right["duration_ms"]) > 3000
    ):
        return False
    keys = ("isrc", "explicit", *_RELEASE_FIELDS)
    if left["provider"] == right.get("provider"):
        keys += ("album_id",)
    return not any(
        left.get(key) is not None and right.get(key) is not None and left[key] != right[key]
        for key in keys
    )


def _catalog_holds(conn) -> set[tuple[str, str]]:
    """An existing blocking observation can veto a copy. It can never qualify one."""
    from music_brain.sync.catalog_disappearance import _BLOCKING_KINDS, HOLD_MEMORY_SCOPE
    from music_brain.sync.ytm_like_evidence import _document

    held = {("ytm", video) for video in disputed_private_videos(conn)}
    for provider, scope, raw in conn.execute(
        """SELECT provider, scope, snapshot_json FROM sync_snapshots
           WHERE scope=? OR (scope IN ('likes','live:likes','apple_library','live:apple_library')
           AND instr(snapshot_json, '"catalog_hold"') > 0)""",
        (HOLD_MEMORY_SCOPE,),
    ):
        doc = _document(raw)
        if scope != HOLD_MEMORY_SCOPE and isinstance(doc, list):
            # Manual confirmation can save a held receipt before the routine
            # has seen it. Keep this exact ID out of playlist-only fills.
            for row in doc:
                if (
                    isinstance(row, dict)
                    and isinstance(row.get("catalog_id"), str)
                    and isinstance(row.get("catalog_hold"), str)
                    and row["catalog_hold"] in _BLOCKING_KINDS
                ):
                    held.add((provider, row["catalog_id"]))
        elif isinstance(doc, dict) and isinstance(doc.get("entries"), dict):
            for catalog, entry in doc["entries"].items():
                if isinstance(entry, dict) and entry.get("blocking") is True:
                    held.add((provider, catalog))
    return held


def linked_copy(
    conn: sqlite3.Connection, canonical_id: str | None, provider: str,
    gone: set[tuple[str, str]] | None = None,
) -> str | None:
    """Another release of this recording that the service has. Then nobody needs to pick one."""
    for (member,) in conn.execute(
        "SELECT other.canonical_id FROM recording_group_members mine "
        "JOIN recording_group_members other USING (group_id) "
        "WHERE mine.canonical_id=? AND other.canonical_id!=mine.canonical_id "
        "ORDER BY other.fallback_rank, other.canonical_id", (canonical_id,),
    ).fetchall():
        for (catalog,) in conn.execute(
            "SELECT catalog_id FROM track_provider_bindings "
            "WHERE canonical_id=? AND provider=? AND status='active' "
            "AND trim(coalesce(catalog_id,''))!='' AND CASE WHEN json_valid(raw_json) "
            "THEN json_extract(raw_json,'$.is_playable') END IS NOT 0 ORDER BY id DESC",
            (member, provider),
        ).fetchall():
            if gone is None:
                gone = _catalog_holds(conn)
            if (provider, catalog) not in gone:
                return member
    return None
