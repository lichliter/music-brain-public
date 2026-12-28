"""Evidence retained with imported likes."""

import hashlib
import json
import time
from dataclasses import dataclass, field

_PUBLIC_VIDEO_TYPES = (
    "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV", "MUSIC_VIDEO_TYPE_UGC",
    "MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC",
)
_DEFAULT_DISPLAY = "MUSIC_ITEM_RENDERER_DISPLAY_POLICY_DEFAULT"
_AVAILABILITY = ("isAvailable", "isPlayable", "is_playable", "likesAllowed", "allowRatings")


def like_rating_veto(part) -> bool:
    """A snapshot may contain likeStatus=None when the optional button is absent."""
    return (
        part.get("likeStatus") not in (None, "LIKE")
        or any(part.get(key, True) is not True for key in _AVAILABILITY)
        or part.get("isDisabled", False) is not False
        or part.get("isPrivate", False) is not False
        or part.get("musicItemRendererDisplayPolicy", _DEFAULT_DISPLAY) != _DEFAULT_DISPLAY
    )


def declared_count(payload, default: int) -> int | None:
    """Reject malformed totals."""
    count = payload.get("trackCount") if isinstance(payload, dict) else None
    if count is None:
        return default
    if isinstance(count, str) and count.isascii() and count.isdecimal() and len(count) <= 20:
        count = int(count)
    return count if type(count) is int and count >= 0 else None


def _like_occurrence(video: str | None, handle: str | None) -> str:
    return hashlib.sha256(json.dumps(("LM", video, handle)).encode()).hexdigest()


def like_handle_digest(handle: str | None) -> str:
    """A handle collision can only veto a removal, never identify a positive."""
    return hashlib.sha256(json.dumps(("LM-handle", handle)).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class LikesRead:
    """Counts before projection, including reads held out of the planner."""

    declared: int | None
    received: int
    traversal_verified: bool
    missing_video_ids: int
    rating_digest: str | None = field(default=None, kw_only=True)
    handles: frozenset[tuple[str, str | None]] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    # Process-local order survives cloning or replacement. Counts alone
    # cannot distinguish a second physical read from a replay.
    _read_id: int = field(
        default_factory=time.monotonic_ns, compare=False, repr=False, kw_only=True
    )

    def acquired(self, track) -> bool:
        """Even an unrated row must belong to the traversal claiming an absence."""
        stamp = getattr(track, "_ytm_like_read_id", None)
        return type(stamp) is int and stamp == self._read_id

    def verified(self, track) -> bool:
        return self.acquired(track) and track.raw_metadata.get("ytm_like_verified") is True
