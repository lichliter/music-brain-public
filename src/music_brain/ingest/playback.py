"""Small playback facts carried by a particular catalog ID, never a recording."""

from typing import Any


def _market_codes(value: object) -> list[str]:
    """Store only literal country codes. A malformed list cannot authorize playback."""
    if not isinstance(value, list) or not all(
        isinstance(code, str) and len(code) == 2 and code.isascii() and code.isalpha()
        for code in value
    ):
        return []
    return sorted({code.upper() for code in value})


def apple_playback(song: dict, catalog: str) -> dict:
    """Only a catalog song can speak for itself. Library playback is a separate ID."""
    if song.get("type") not in (None, "songs"):
        return {"media": "unknown"}
    if not isinstance(catalog, str) or not catalog.isascii() or not catalog.isdecimal():
        return {}
    if song.get("id") not in (None, catalog):
        return {"media": "unknown"}
    attributes = song.get("attributes")
    play = attributes.get("playParams") if isinstance(attributes, dict) else None
    facts: dict[str, Any] = {}
    if song.get("type") == "songs" and song.get("id") == catalog:
        facts["media"] = "audio"
    for part in (song, attributes):
        if isinstance(part, dict) and (
            part.get("isPrivate", False) is not False
            or part.get("isDisabled", False) is not False
            or part.get("isPlayable", True) is not True
            or part.get("isAvailable", True) is not True
        ):
            return {**facts, "is_playable": False}
    if play is not None:
        if not (
            isinstance(play, dict)
            and play.get("id") == catalog
            and play.get("catalogId", catalog) == catalog
            and play.get("kind", "song") == "song"
            and play.get("isLibrary", False) is False
        ):
            facts["is_playable"] = False
        elif facts:
            facts["is_playable"] = True
    return facts


def spotify_playback(item: dict) -> dict:
    """A playable relink says nothing about the availability of the requested ID."""
    facts: dict[str, Any] = {}
    if item.get("type") == "track":
        facts["media"] = "audio"
    if "available_markets" in item:
        facts["available_markets"] = _market_codes(item["available_markets"])
    if (
        item.get("linked_from") is not None
        or item.get("restrictions")
        or item.get("is_local", False) is not False
        or facts.get("available_markets") == []
    ):
        facts["is_playable"] = False
    elif type(item.get("is_playable")) is bool:
        facts["is_playable"] = item["is_playable"]
    return facts


def ytm_playback(item: dict) -> dict:
    """A Song/Video switch and a rating target do not classify the displayed ID."""
    role = item.get("videoType")
    if role is None:
        # A sparse read can veto a known copy without supplying a new role.
        # Keep the existing raw shape for unlabelled private files.
        if (
            item.get("isPrivate", False) is not False
            or item.get("resultType") not in (None, "song")
            or item.get("musicVideoType") not in (None, "MUSIC_VIDEO_TYPE_ATV")
        ):
            return {"media": "unknown"}
        if (
            item.get("isDisabled", False) is not False
            or item.get("isAvailable") is False
            or item.get("isPlayable") is False
        ):
            return {"is_playable": False}
        return {}
    if role == "MUSIC_VIDEO_TYPE_ATV":
        media = "audio"
    elif role in (
        "MUSIC_VIDEO_TYPE_OMV",
        "MUSIC_VIDEO_TYPE_UGC",
        "MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC",
    ):
        media = "video"
    else:
        media = "unknown"
    if (
        item.get("musicVideoType", role) != role
        or item.get("isPrivate", False) is not False
        or (media == "audio" and item.get("resultType") not in (None, "song"))
    ):
        media = "unknown"
    facts: dict[str, Any] = {"media": media}
    if item.get("isDisabled", False) is not False:
        facts["is_playable"] = False
    elif type(item.get("isAvailable")) is bool:
        facts["is_playable"] = item["isAvailable"] and item.get("isPlayable", True) is True
    elif item.get("isPlayable") is False:
        facts["is_playable"] = False
    return facts


def playback_fields(raw: dict) -> dict:
    """Whitelist the facts that may survive in a public binding or review."""
    if any(raw.get(key) for key in ("retained_coverage", "ytm_swap_projected", "rating_only")):
        return {}
    if raw.get("source_type") in ("local", "upload"):
        return {}
    facts = {}
    if raw.get("copy_conflict"):
        facts["copy_conflict"] = True
    if "available_markets" in raw:
        facts["available_markets"] = _market_codes(raw["available_markets"])
    if "media" in raw:
        media = raw["media"]
        facts["media"] = media if media in ("audio", "video") else "unknown"
    if any(
        raw.get(k)
        for k in ("linked_from", "linked_from_id", "restriction", "is_local", "playback_restricted")
    ):
        facts["is_playable"] = False
    elif type(raw.get("is_playable")) is bool:
        facts["is_playable"] = raw["is_playable"]
    return facts


def complete_audio_observation(observation, raw: dict) -> bool:
    """A conflict can only be cleared by one independently complete observation."""
    facts = playback_fields(raw)
    return bool(
        not raw.get("_partial_copy")
        and not facts.get("copy_conflict")
        and facts.get("media") == "audio"
        and facts.get("is_playable") is True
        and observation.artist.strip()
        and observation.title.strip()
        and observation.album.strip()
        and (observation.duration_ms or 0) > 0
    )


def merge_playback(prior: dict, fresh: dict, *, observation=None) -> dict:
    """A later read may heal availability. Contradictory media never settle by row order."""
    before, after = playback_fields(prior), playback_fields(fresh)
    merged = {**before, **after}
    if "media" in before and "media" in after and before["media"] != after["media"]:
        merged["media"] = "unknown"
    if observation is None and before.get("is_playable") is False:
        merged["is_playable"] = False
    if observation is None and "available_markets" in before and "available_markets" in after:
        merged["available_markets"] = sorted(
            set(before["available_markets"]).intersection(after["available_markets"])
        )
    if (
        observation is not None
        and before.get("copy_conflict")
        and complete_audio_observation(observation, fresh)
    ):
        merged["copy_conflict"] = False
    return merged
