"""Decide whether a missing Like is a user removal or a catalog change.

A missing library row, a failed lookup, and metadata already stored on the
recording are not evidence that the user removed the Like, and they are not
evidence of a particular replacement. A user removal requires a fresh catalog
response for the same id that is still playable and still the saved recording.
Anything less holds that copy. Retain the positive row for a new loss. For
an outstanding write, keep the original proof until a fresh check permits
retry or an observation contradicts it.

Spotify can show a relink (``linked_from``) or a market restriction. Apple
Music is checked in one storefront, so a miss there is not called a worldwide
delisting. YouTube Music is classified from a player payload when a caller
supplies one. This module does not search, bind a new catalog id, or change
a review a person has already resolved.

Callers pass fresh sightings into ``prepare``. ``probe_disappeared_recordings``
builds those sightings through an injected client, so tests never open a
network connection. A new absence needs a fresh sighting even when the prior
Like was a cached write acknowledgement. Incomplete public and live snapshots
cannot establish a removal baseline. A song the snapshot still names, and
a fresh read omits, stays on the checkpoint: it is not a user removal, not a
re-add, and not dropped when another checkpoint is saved. A missing or skipped
lookup is not removal evidence, even when the id has a trusted catalog shape.
A complete live checkpoint is authoritative over the public cache. A complete
public snapshot is the baseline only when no live checkpoint exists. An id
that does not match the provider's catalog shape is held on that ordinary loss
and on a pending retry or re-add, even when no other copy is visibly present.
An offline, omitted, or unreadable peer was not observed missing. A missing
catalog id and a missing lookup are not removal evidence. Those holds stay
local: the id is not requested, and the hold does not record a tombstone or
removal that can delete a copy when a peer returns. Apple library song ids
stay on the library-only path. A hold that was already recorded on the
checkpoint stays in force until the recording is seen again or a fresh check
shows it is still playable. A budget miss is its own hold. It is not
remembered as a delisting. YouTube Music accepts a trailing Topic channel
suffix only when the video id, title, duration, and version already match.
Ambiguous player text is not a worldwide delisting. Relink reviews can be
committed without rewriting a contradicted Like checkpoint.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from music_brain.auth.guard import CredentialsChanged
from music_brain.db import cooldown_deadline, read_catalog_cooldowns, set_catalog_cooldown
from music_brain.ingest.http import ConnectorNotIncluded, ProviderAuthExpired, ProviderRequestError
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.spotify import ORIGIN as SPOTIFY_ORIGIN
from music_brain.matching.normalize import (
    extract_version_tags,
    normalize_isrc,
    normalize_text,
    versions_compatible,
)
from music_brain.matching.recording import recording_conflict
from music_brain.sync.catalog_lookup import BudgetExhausted

# Answers that can be remembered without rewriting a Like checkpoint.
# A budget miss is deliberately absent: it is retried ahead of these.
_BLOCKING_KINDS = frozenset(
    {"delisted", "regional", "relinked", "replacement_candidate", "insufficient"}
)
HOLD_MEMORY_SCOPE = "likes-catalog-holds"
_TOPIC_SUFFIX = " topic"
_RESTRICTIONS = frozenset({"market", "product", "explicit", "unavailable"})
_YTM_GONE = frozenset({"VIDEO_UNAVAILABLE", "VIDEO_DOES_NOT_EXIST"})
_MAX_PROBE_IDS = 20
# A transient HTTP failure can recover on the very next pass, just like an
# id left outside the probe budget. Count both only in the safety rehearsal.
_METADATA_DURATION_MS = 3000
_SPOTIFY_ID = re.compile(r"[0-9A-Za-z]{22}\Z")
_APPLE_ID = re.compile(r"[0-9]{4,16}\Z")
_YTM_ID = re.compile(r"[0-9A-Za-z_-]{11}\Z")
_PROVIDER_NAME = {"spotify": "Spotify", "apple": "Apple Music", "ytm": "YouTube Music"}


@dataclass(frozen=True)
class CatalogSighting:
    """One fresh answer for a catalog id that used to be in Likes."""

    provider: str
    requested_id: str
    outcome: str
    fresh: bool = True
    catalog_id: str | None = None
    linked_from_id: str | None = None
    playable: bool | None = None
    restriction: str | None = None
    markets: frozenset[str] | None = None
    market: str | None = None
    artist: str = ""
    title: str = ""
    album: str = ""
    duration_ms: int | None = None
    isrc: str | None = None
    explicit: bool | None = None
    content_rating: str | None = None
    error: str | None = None
    absence: str | None = None


@dataclass(frozen=True)
class StoredRecording:
    """Identity already saved for the Like. Playability in old JSON is ignored."""

    provider: str
    canonical_id: str
    catalog_id: str
    artist: str = ""
    title: str = ""
    album: str = ""
    duration_ms: int | None = None
    isrc: str | None = None
    explicit: bool | None = None
    content_rating: str | None = None


@dataclass(frozen=True)
class DisappearanceVerdict:
    kind: str
    explanation: str
    suppress_removal: bool
    candidate_catalog_id: str | None = None
    review_reason: str | None = None


def classify(stored: StoredRecording, sighting: CatalogSighting | None) -> DisappearanceVerdict:
    """Classify one disappeared Like. Never binds the substitute."""
    name = _PROVIDER_NAME.get(stored.provider, stored.provider)
    if sighting is None:
        return DisappearanceVerdict(
            "unchecked",
            "No fresh catalog evidence. A missing library row is not a catalog finding.",
            True,
        )
    if (
        not sighting.fresh
        or sighting.provider != stored.provider
        or sighting.requested_id != stored.catalog_id
    ):
        return _insufficient(
            f"{name} metadata already on file for {stored.catalog_id} is not a fresh "
            "catalog check. It is not treated as a user removal or a replacement."
        )
    if sighting.outcome == "error" and sighting.error == "budget":
        return DisappearanceVerdict(
            "budget",
            f"{name} did not check {stored.catalog_id} because this cycle's catalog "
            "allowance was reserved for other Likes. The missing Like is not treated "
            "as a user removal.",
            True,
        )
    if sighting.outcome == "error":
        return _insufficient(
            f"Catalog check for {name} {stored.catalog_id} failed "
            f"({sighting.error or 'unusable'}). The missing Like is not treated as a "
            "user removal or a replacement."
        )
    if sighting.outcome == "absent":
        if sighting.absence == "gone" and stored.provider in {"spotify", "ytm"}:
            return DisappearanceVerdict(
                "delisted",
                f"{name} no longer returns {stored.catalog_id}. The missing Like is "
                "not treated as a user removal.",
                True,
            )
        where = f" in storefront {sighting.market}" if sighting.market else ""
        return _insufficient(
            f"{name} did not return {stored.catalog_id}{where}. That does not show "
            "whether it was delisted, hidden in this region, or removed by the user."
        )
    if sighting.outcome != "present":
        return _insufficient(
            f"Catalog check for {name} {stored.catalog_id} was not usable. The missing "
            "Like is not treated as a user removal or a replacement."
        )
    if _is_relink(stored, sighting):
        return _classify_relink(stored, sighting, name)
    if sighting.catalog_id and sighting.catalog_id != stored.catalog_id:
        return _insufficient(
            f"Catalog check for {stored.catalog_id} returned {sighting.catalog_id} "
            "without relink evidence. It is not treated as a user removal or a replacement."
        )
    return _classify_same_recording(stored, sighting, name)


def spotify_probe_url(ids: Sequence[str], market: str | None) -> str:
    params = {"ids": ",".join(ids)}
    if market:
        params["market"] = market
    return f"{SPOTIFY_ORIGIN}/v1/tracks?{urlencode(params)}"


def parse_spotify_tracks(
    body: Any, ids: Sequence[str], *, market: str | None
) -> list[CatalogSighting]:
    """Positional ``/v1/tracks`` body. A null slot is that id gone; a bad body is an error."""
    if not isinstance(body, dict) or not isinstance(body.get("tracks"), list):
        return [_error_sighting("spotify", catalog, "malformed", market=market) for catalog in ids]
    rows = body["tracks"]
    if len(rows) != len(ids):
        return [_error_sighting("spotify", catalog, "malformed", market=market) for catalog in ids]
    found = []
    for catalog, item in zip(ids, rows, strict=True):
        if item is None:
            found.append(
                CatalogSighting(
                    "spotify",
                    catalog,
                    "absent",
                    market=_country(market, lower=False),
                    absence="gone",
                )
            )
        elif isinstance(item, dict):
            found.append(_spotify_item(catalog, item, market))
        else:
            found.append(_error_sighting("spotify", catalog, "malformed", market=market))
    return found


def parse_apple_songs(
    body: Any, ids: Sequence[str], *, storefront: str | None
) -> list[CatalogSighting]:
    """One storefront payload. A 404 is not a worldwide delisting."""
    market = _country(storefront, lower=True)
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return [_error_sighting("apple", catalog, "malformed", market=market) for catalog in ids]
    if "errors" in body and not isinstance(body.get("errors"), list):
        return [_error_sighting("apple", catalog, "malformed", market=market) for catalog in ids]
    found: dict[str, dict] = {}
    disputed = set()
    for row in body["data"]:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in ids:
            disputed.update(ids)
            break
        if key in found:
            disputed.add(key)
        found[key] = row
    absent = set()
    for err in body.get("errors") or []:
        identifier = err.get("id") if isinstance(err, dict) else None
        if not isinstance(identifier, str) or identifier not in ids:
            # An unassigned error could belong to any playable row in the batch.
            disputed.update(ids)
            break
        if str(err.get("status")) == "404":
            absent.add(identifier)
        else:
            disputed.add(identifier)
    sightings = []
    for catalog in ids:
        if catalog in disputed or (catalog in found and catalog in absent):
            sightings.append(_error_sighting("apple", catalog, "malformed", market=market))
        elif catalog in found:
            sightings.append(_apple_item(catalog, found[catalog], market))
        elif catalog in absent:
            sightings.append(
                CatalogSighting("apple", catalog, "absent", market=market, absence="storefront")
            )
        else:
            sightings.append(_error_sighting("apple", catalog, "incomplete", market=market))
    return sightings


def parse_ytm_player(body: Any, video_id: str) -> CatalogSighting:
    """Player payload only. A search result is not accepted."""
    if not isinstance(body, dict):
        return _error_sighting("ytm", video_id, "malformed")
    status_block = body.get("playabilityStatus")
    if isinstance(status_block, dict):
        video = body.get("videoDetails") if isinstance(body.get("videoDetails"), dict) else {}
        return _ytm_status(
            video_id,
            _text(video.get("videoId")) or video_id,
            _text(status_block.get("status")).upper(),
            _text(status_block.get("reason")),
            _text(video.get("title")),
            _text(video.get("author")),
            _seconds(video.get("lengthSeconds")),
        )
    if isinstance(body.get("playability"), str) or isinstance(body.get("videoId"), str):
        return _ytm_status(
            video_id,
            _text(body.get("videoId")) or video_id,
            _text(body.get("playability") or body.get("status")).upper(),
            _text(body.get("reason")),
            _text(body.get("title")),
            _text(body.get("artist")),
            _millis(body.get("duration_ms")),
        )
    return _error_sighting("ytm", video_id, "malformed")


async def probe_disappeared_recordings(
    queries,
    catalog_ids: Sequence[str],
    *,
    conn,
    market: str | None = None,
) -> dict[tuple[str, str], CatalogSighting]:
    """Look up exact ids with the injected client. Never searches or opens its own client.

    At most one Spotify or Apple request is made, for the first 20 trusted ids.
    YouTube Music calls ``ytm_player`` at most 20 times and never ``search``.
    Cooldown, auth failure, and a 429 become error sightings. They do not become
    evidence that the recording was removed or replaced.
    """
    provider = getattr(queries, "provider", None)
    if provider not in _PROVIDER_NAME:
        raise ValueError("Catalog probe provider must be spotify, apple, or ytm.")
    ids = [catalog for catalog in catalog_ids if isinstance(catalog, str) and catalog]
    if not ids:
        return {}
    if _cooling_down(conn, provider):
        return {
            (provider, catalog): _error_sighting(provider, catalog, "cooldown", market=market)
            for catalog in ids
        }
    trusted = [catalog for catalog in ids if _trusted_id(provider, catalog)]
    skipped = [catalog for catalog in ids if catalog not in trusted]
    sightings = {
        (provider, catalog): _error_sighting(provider, catalog, "untrusted_id", market=market)
        for catalog in skipped
    }
    if not trusted:
        return sightings
    chosen = trusted[:_MAX_PROBE_IDS]
    overflow = trusted[_MAX_PROBE_IDS:]
    for catalog in overflow:
        sightings[provider, catalog] = _error_sighting(provider, catalog, "budget", market=market)
    if _over_budget(queries):
        for catalog in chosen:
            sightings[provider, catalog] = _error_sighting(
                provider, catalog, "budget", market=market
            )
        return sightings
    if provider == "ytm":
        parsed = await _probe_ytm(queries, chosen, conn)
    else:
        parsed = await _probe_http(queries, provider, chosen, conn, market)
    for sighting in parsed:
        sightings[provider, sighting.requested_id] = sighting
    return sightings


def _classify_same_recording(
    stored: StoredRecording, sighting: CatalogSighting, name: str
) -> DisappearanceVerdict:
    conflict = _identity_conflict(stored, _track_from_sighting(stored.provider, sighting))
    playable = _playable_here(sighting)
    if conflict not in {None, "incomplete"} or (conflict == "incomplete" and playable is True):
        detail = (
            "did not include enough identity to treat the Like as a user removal"
            if conflict == "incomplete"
            else f"no longer matches the saved recording ({conflict})"
        )
        return _insufficient(
            f"{name} still has a response for {stored.catalog_id}, but it {detail}. "
            "The missing Like is not treated as a user removal."
        )
    if playable is True and conflict is None:
        return DisappearanceVerdict(
            "user_removal",
            f"{name} still offers {stored.catalog_id} and it matches the saved recording. "
            "The missing Like can be treated as a user removal.",
            False,
        )
    if playable is False and _regional_signal(sighting):
        why = f" ({sighting.restriction})" if sighting.restriction else ""
        where = f" for market {sighting.market}" if sighting.market else ""
        return DisappearanceVerdict(
            "regional",
            f"{name} still has {stored.catalog_id}, but it is not playable{where}{why}. "
            "The missing Like is not treated as a user removal.",
            True,
        )
    return _insufficient(
        f"Catalog check for {name} {stored.catalog_id} did not show that the saved "
        "recording is still playable. The missing Like is not treated as a user removal "
        "or a replacement."
    )


def _classify_relink(
    stored: StoredRecording, sighting: CatalogSighting, name: str
) -> DisappearanceVerdict:
    conflict = _identity_conflict(stored, _track_from_sighting(stored.provider, sighting))
    if conflict == "incomplete" or not sighting.catalog_id:
        return _insufficient(
            f"{name} linked {stored.catalog_id} to another catalog id, but the new "
            "recording's identity was incomplete. It was not treated as a replacement "
            "and was not bound."
        )
    if conflict is None:
        return DisappearanceVerdict(
            "relinked",
            f"{name} linked saved id {stored.catalog_id} to {sighting.catalog_id}. "
            "The recording looks compatible, but it was not bound.",
            True,
            candidate_catalog_id=sighting.catalog_id,
            review_reason="catalog_relink",
        )
    return DisappearanceVerdict(
        "replacement_candidate",
        f"{name} linked saved id {stored.catalog_id} to {sighting.catalog_id}, and the "
        f"edition does not match ({conflict}). It was not bound.",
        True,
        candidate_catalog_id=sighting.catalog_id,
        review_reason="catalog_replacement",
    )


def _topic_base(name: str) -> str | None:
    if not name.endswith(_TOPIC_SUFFIX):
        return None
    base = name[: -len(_TOPIC_SUFFIX)].strip()
    return base or None


def _ytm_topic_artist(stored: StoredRecording, other: RemoteTrack) -> bool:
    """YouTube's auto-generated channel appends Topic to the saved artist.

    Only the trailing Topic token counts, and only when the video id, title,
    duration and version tags already agree. A different channel or edition
    still conflicts.
    """
    if stored.provider != "ytm":
        return False
    if not other.catalog_id or other.catalog_id != stored.catalog_id:
        return False
    left = normalize_text(stored.artist)
    right = normalize_text(other.artist)
    base_left = _topic_base(left)
    base_right = _topic_base(right)
    if (base_left is None) == (base_right is None):
        return False
    if (base_left if base_left is not None else left) != (
        base_right if base_right is not None else right
    ):
        return False
    title_left, _ = extract_version_tags(stored.title, "")
    title_right, _ = extract_version_tags(other.title, "")
    if normalize_text(title_left) != normalize_text(title_right):
        return False
    if _duration_gap(stored.duration_ms, other.duration_ms, _METADATA_DURATION_MS):
        return False
    return _positive_duration(stored.duration_ms) and _positive_duration(other.duration_ms)


def _identity_conflict(stored: StoredRecording, other: RemoteTrack) -> str | None:
    if not other.artist.strip() or not other.title.strip():
        return "incomplete"
    if not stored.artist.strip() or not stored.title.strip():
        return "incomplete"
    left_isrc = normalize_isrc(stored.isrc)
    right_isrc = normalize_isrc(other.isrc)
    if left_isrc and right_isrc and left_isrc != right_isrc:
        return "isrc"
    same = bool(left_isrc and right_isrc)
    conflict = recording_conflict(_as_track(stored), other, same_isrc=same)
    if conflict:
        return conflict
    _, tags_left = extract_version_tags(stored.title, stored.album)
    _, tags_right = extract_version_tags(other.title, other.album)
    if not versions_compatible(tags_left, tags_right):
        return "version"
    if same:
        return None
    base_left, _ = extract_version_tags(stored.title, "")
    base_right, _ = extract_version_tags(other.title, "")
    if normalize_text(stored.artist) != normalize_text(other.artist) and not _ytm_topic_artist(
        stored, other
    ):
        return "artist"
    if normalize_text(base_left) != normalize_text(base_right):
        return "title"
    if _duration_gap(stored.duration_ms, other.duration_ms, _METADATA_DURATION_MS):
        return "duration"
    if not _positive_duration(stored.duration_ms) or not _positive_duration(other.duration_ms):
        return "incomplete"
    return None


def _is_relink(stored: StoredRecording, sighting: CatalogSighting) -> bool:
    return bool(
        sighting.linked_from_id
        and sighting.linked_from_id == stored.catalog_id
        and sighting.catalog_id
        and sighting.catalog_id != stored.catalog_id
    )


def _playable_here(sighting: CatalogSighting) -> bool | None:
    if sighting.playable is True:
        return True
    if sighting.playable is False:
        return False
    market = _country(sighting.market, lower=False)
    if sighting.markets is not None and market is not None:
        return market in sighting.markets
    return None


def _regional_signal(sighting: CatalogSighting) -> bool:
    if sighting.restriction in _RESTRICTIONS:
        return True
    market = _country(sighting.market, lower=False)
    return bool(sighting.markets is not None and market and market not in sighting.markets)


def _insufficient(explanation: str) -> DisappearanceVerdict:
    return DisappearanceVerdict("insufficient", explanation, True)


def account_market(conn, provider: str) -> str | None:
    """Validated profile country or Apple storefront. Never a guessed market."""
    if provider not in {"spotify", "apple"}:
        return None
    row = conn.execute(
        "SELECT storefront FROM provider_accounts WHERE provider = ?",
        (provider,),
    ).fetchone()
    if row is None:
        return None
    return _country(row["storefront"], lower=provider == "apple")


def _reusable_memory(
    conn, provider: str, market: str | None, generation: str | None
) -> dict | None:
    payload = _hold_memory(conn, provider)
    if not payload or payload.get("generation") != generation or payload.get("market") != market:
        return None
    if not isinstance(payload.get("entries"), dict):
        return None
    return payload


def _hold_memory(conn, provider: str) -> dict | None:
    row = conn.execute(
        "SELECT snapshot_json FROM sync_snapshots WHERE provider = ? AND scope = ?",
        (provider, HOLD_MEMORY_SCOPE),
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        return None
    try:
        payload = json.loads(row[0])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _public_recording(stored: StoredRecording, explanation: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provider": stored.provider,
        "catalog_id": stored.catalog_id,
        "artist": stored.artist,
        "title": stored.title,
        "album": stored.album,
        "origin": "catalog_disappearance",
        "explanation": explanation,
    }
    if stored.canonical_id:
        payload["canonical_id"] = stored.canonical_id
    if stored.duration_ms is not None:
        payload["duration_ms"] = stored.duration_ms
    if stored.isrc:
        payload["isrc"] = stored.isrc
    if stored.explicit is not None:
        payload["explicit"] = stored.explicit
    if stored.content_rating:
        payload["content_rating"] = stored.content_rating
    return payload


def _load_stored(conn, provider: str, canonical: str, catalog: str) -> StoredRecording | None:
    row = conn.execute(
        """
        SELECT t.display_artist, t.display_title, t.display_album, t.duration_ms, t.isrc,
               t.source_type, m.raw_json, m.id AS binding_id
        FROM tracks AS t
        JOIN track_provider_bindings AS m ON m.canonical_id = t.canonical_id
        WHERE m.provider = ? AND m.canonical_id = ? AND m.catalog_id = ? AND m.status = 'active'
        """,
        (provider, canonical, catalog),
    ).fetchone()
    if row is None or row["source_type"] in {"local", "upload"}:
        return None
    raw = _object(row["raw_json"])
    if raw.get("source_type") == "upload":
        return None
    # Canonical metadata can fill gaps on a primary. It does not identify an
    # alternate edition. Missing alias evidence must leave the removal on hold.
    fallback = dict(row) if row["binding_id"] > 0 else {}
    artist = _text(raw.get("artist")) or _text(fallback.get("display_artist"))
    title = _text(raw.get("title")) or _text(fallback.get("display_title"))
    album = _text(raw.get("album")) or _text(fallback.get("display_album"))
    duration = _millis(raw.get("duration_ms")) or _millis(fallback.get("duration_ms"))
    isrc = normalize_isrc(_text(raw.get("isrc"))) or normalize_isrc(_text(fallback.get("isrc")))
    explicit = raw.get("explicit") if isinstance(raw.get("explicit"), bool) else None
    rating = (
        raw.get("content_rating") if raw.get("content_rating") in {"explicit", "clean"} else None
    )
    return StoredRecording(
        provider=provider,
        canonical_id=canonical,
        catalog_id=catalog,
        artist=artist,
        title=title,
        album=album,
        duration_ms=duration,
        isrc=isrc,
        explicit=explicit,
        content_rating=rating,
    )


def _as_track(stored: StoredRecording) -> RemoteTrack:
    return RemoteTrack(
        provider=stored.provider,
        catalog_id=stored.catalog_id,
        artist=stored.artist,
        title=stored.title,
        album=stored.album,
        duration_ms=stored.duration_ms,
        isrc=stored.isrc,
        explicit=stored.explicit,
        content_rating=stored.content_rating,
    )


def _track_from_sighting(provider: str, sighting: CatalogSighting) -> RemoteTrack:
    return RemoteTrack(
        provider=provider,
        catalog_id=sighting.catalog_id or sighting.requested_id,
        artist=sighting.artist,
        title=sighting.title,
        album=sighting.album,
        duration_ms=sighting.duration_ms,
        isrc=sighting.isrc,
        explicit=sighting.explicit,
        content_rating=sighting.content_rating,
    )


def _spotify_item(catalog: str, item: dict, market: str | None) -> CatalogSighting:
    returned = item.get("id")
    if not isinstance(returned, str) or not returned.strip():
        return _error_sighting("spotify", catalog, "malformed", market=market)
    returned = returned.strip()
    linked = item.get("linked_from")
    linked_id = None
    if isinstance(linked, dict) and isinstance(linked.get("id"), str) and linked["id"].strip():
        linked_id = linked["id"].strip()
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    external = item.get("external_ids") if isinstance(item.get("external_ids"), dict) else {}
    isrc = external.get("isrc") if isinstance(external.get("isrc"), str) else None
    explicit = item.get("explicit") if isinstance(item.get("explicit"), bool) else None
    playable = item.get("is_playable") if isinstance(item.get("is_playable"), bool) else None
    return CatalogSighting(
        provider="spotify",
        requested_id=catalog,
        outcome="present",
        catalog_id=returned,
        linked_from_id=linked_id,
        playable=playable,
        restriction=_restriction(item.get("restrictions")),
        markets=_markets(item),
        market=_country(market, lower=False),
        artist=_names(item.get("artists")),
        title=_text(item.get("name")),
        album=_text(album.get("name")),
        duration_ms=_millis(item.get("duration_ms")),
        isrc=isrc,
        explicit=explicit,
        content_rating="explicit" if explicit is True else None,
    )


def _apple_item(catalog: str, row: dict, market: str | None) -> CatalogSighting:
    attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    play = attributes.get("playParams") if isinstance(attributes.get("playParams"), dict) else None
    # A catalog entry may exist while its playback points to another song.
    # A missing or conflicting play ID cannot confirm a deliberate unfavorite.
    if row.get("type", "songs") != "songs" or (
        play is not None and (
            play.get("id") != catalog
            or play.get("kind", "song") != "song"
            or play.get("catalogId", catalog) != catalog
            or play.get("isLibrary", False) is not False
        )
    ):
        return _error_sighting("apple", catalog, "malformed", market=market)
    explicit, rating = _apple_rating(attributes.get("contentRating"))
    return CatalogSighting(
        provider="apple",
        requested_id=catalog,
        outcome="present",
        catalog_id=catalog,
        playable=play is not None,
        restriction=None,
        market=market,
        artist=_text(attributes.get("artistName")),
        title=_text(attributes.get("name")),
        album=_text(attributes.get("albumName")),
        duration_ms=_millis(attributes.get("durationInMillis")),
        isrc=attributes.get("isrc") if isinstance(attributes.get("isrc"), str) else None,
        explicit=explicit,
        content_rating=rating,
    )


def _ytm_status(
    requested: str,
    returned: str,
    state: str,
    reason: str,
    title: str,
    artist: str,
    duration: int | None,
) -> CatalogSighting:
    regional = "REGION" in reason.upper() or "COUNTRY" in reason.upper()
    if state == "OK":
        return CatalogSighting(
            "ytm",
            requested,
            "present",
            catalog_id=returned or requested,
            playable=True,
            artist=artist,
            title=title,
            duration_ms=duration,
        )
    if regional:
        return CatalogSighting(
            "ytm",
            requested,
            "present",
            catalog_id=returned or requested,
            playable=False,
            restriction="market",
            artist=artist,
            title=title,
            duration_ms=duration,
        )
    if state in {"ERROR", "UNPLAYABLE"} and reason.upper() in _YTM_GONE:
        return CatalogSighting("ytm", requested, "absent", absence="gone")
    # Free text such as "This video is unavailable" is not a worldwide delisting.
    if reason and "unavailable" in reason.casefold():
        return _error_sighting("ytm", requested, "unplayable")
    return _error_sighting("ytm", requested, "unplayable" if state else "malformed")


async def _probe_http(queries, provider: str, ids: list[str], conn, market: str | None):
    if provider == "apple":
        raise ConnectorNotIncluded()
    market_code = _country(market, lower=False)
    url = spotify_probe_url(ids, market_code)
    try:
        body = await _call_guarded(queries, lambda: queries.get(url))
    except (ProviderAuthExpired, CredentialsChanged):
        return [_error_sighting(provider, catalog, "auth", market=market_code) for catalog in ids]
    except BudgetExhausted:
        return [_error_sighting(provider, catalog, "budget", market=market_code) for catalog in ids]
    except ProviderRequestError as exc:
        code = "rate_limit" if exc.status == 429 else "http"
        if exc.status == 429 and conn is not None:
            set_catalog_cooldown(conn, provider, cooldown_deadline(exc.retry_after))
        return [_error_sighting(provider, catalog, code, market=market_code) for catalog in ids]
    return parse_spotify_tracks(body, ids, market=market_code)


async def _probe_ytm(queries, ids: list[str], conn) -> list[CatalogSighting]:
    player = getattr(queries, "ytm_player", None)
    if not callable(player):
        return [_error_sighting("ytm", catalog, "no_lookup") for catalog in ids]
    found: list[CatalogSighting] = []
    stopped: str | None = None
    for catalog in ids:
        if stopped:
            found.append(_error_sighting("ytm", catalog, stopped))
            continue
        try:
            body = await _call_guarded(queries, lambda catalog=catalog: player(catalog))
        except (ProviderAuthExpired, CredentialsChanged):
            stopped = "auth"
            found.append(_error_sighting("ytm", catalog, stopped))
        except BudgetExhausted:
            stopped = "budget"
            found.append(_error_sighting("ytm", catalog, stopped))
        except ProviderRequestError as exc:
            if exc.status == 429:
                if conn is not None:
                    set_catalog_cooldown(conn, "ytm", cooldown_deadline(exc.retry_after))
                stopped = "rate_limit"
                found.append(_error_sighting("ytm", catalog, stopped))
            else:
                found.append(_error_sighting("ytm", catalog, "http"))
        else:
            found.append(parse_ytm_player(body, catalog))
    return found


async def _call_guarded(queries, call):
    guard = getattr(queries, "guard", None)
    if callable(guard):
        guard()
    body = await call()
    if callable(guard):
        guard()
    return body


def _error_sighting(
    provider: str,
    catalog: str,
    error: str,
    *,
    market: str | None = None,
    fresh: bool = True,
) -> CatalogSighting:
    return CatalogSighting(
        provider,
        catalog,
        "error",
        fresh=fresh,
        error=error,
        market=_country(market, lower=provider == "apple") if market else None,
    )


def _trusted_id(provider: str, catalog: str) -> bool:
    if provider == "spotify":
        return _SPOTIFY_ID.fullmatch(catalog) is not None
    if provider == "apple":
        return _APPLE_ID.fullmatch(catalog) is not None
    return _YTM_ID.fullmatch(catalog) is not None


def _cooling_down(conn, provider: str) -> bool:
    if conn is None:
        return False
    raw = read_catalog_cooldowns(conn).get(provider)
    if not isinstance(raw, str) or not raw:
        return False
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed > datetime.now(UTC)


def _over_budget(queries) -> bool:
    budget = getattr(queries, "request_budget", None)
    made = getattr(queries, "requests_made", 0)
    return (
        isinstance(budget, int)
        and not isinstance(budget, bool)
        and isinstance(made, int)
        and made >= budget
    )


def _markets(item: dict) -> frozenset[str] | None:
    if "available_markets" not in item:
        return None
    raw = item.get("available_markets")
    if not isinstance(raw, list):
        return None
    return frozenset(
        code.upper() for code in raw if isinstance(code, str) and len(code) == 2 and code.isalpha()
    )


def _restriction(value: Any) -> str | None:
    if not isinstance(value, dict) or not isinstance(value.get("reason"), str):
        return None
    token = value["reason"].strip().lower()
    if token in _RESTRICTIONS:
        return token
    return None


def _names(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    names = []
    for artist in value:
        if (
            isinstance(artist, dict)
            and isinstance(artist.get("name"), str)
            and artist["name"].strip()
        ):
            names.append(artist["name"].strip())
    return ", ".join(names)


def _apple_rating(value: Any) -> tuple[bool | None, str | None]:
    if not isinstance(value, str):
        return None, None
    lowered = value.strip().lower()
    if lowered == "explicit":
        return True, "explicit"
    if lowered == "clean":
        return False, "clean"
    return None, None


def _country(value: object, *, lower: bool) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 2 or not text.isalpha():
        return None
    return text.lower() if lower else text.upper()


def _object(raw: object) -> dict:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _millis(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _seconds(value: object) -> int | None:
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    millis = _millis(value)
    if millis is None:
        return None
    return millis * 1000


def _positive_duration(value: int | None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _duration_gap(left: int | None, right: int | None, limit: int) -> bool:
    if not _positive_duration(left) or not _positive_duration(right):
        return False
    return abs(left - right) > limit
