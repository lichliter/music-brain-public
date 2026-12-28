"""Ingestion records. These objects are safe to persist; they hold no credentials."""

import re
import time
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, Field

_APPLE_AUDIO_TRAITS = frozenset({"hi-res-lossless", "lossless", "atmos", "spatial"})


def valid_library_song_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"i\.[A-Za-z0-9_-]+", value) is not None


def apple_content_rating(attributes: dict[str, Any]) -> tuple[bool | None, str | None]:
    raw = attributes.get("contentRating")
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "explicit":
            return True, "explicit"
        if lowered == "clean":
            return False, "clean"
    return None, None


def apple_audio_traits(attributes: dict[str, Any]) -> list[str]:
    raw = attributes.get("audioTraits")
    found: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                token = item.strip().lower()
                if token in _APPLE_AUDIO_TRAITS and token not in found:
                    found.append(token)
    if attributes.get("isAppleDigitalMaster") is True and "apple-digital-master" not in found:
        found.append("apple-digital-master")
    return found


class RemoteTrack(BaseModel):
    provider: str
    catalog_id: str
    library_item_id: str | None = None
    isrc: str | None = None
    artist: str = ""
    title: str = ""
    album: str = ""
    duration_ms: int | None = None
    added_at: str | None = None
    artwork_url: str | None = None
    explicit: bool | None = None
    content_rating: str | None = None
    audio_traits: list[str] = Field(default_factory=list)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    def model_post_init(self, context: Any) -> None:
        # A later list can wrap an old decoded row. Keep its original
        # acquisition through copies, outside serialized track metadata.
        if self.provider == "ytm":
            self._ytm_row_read_id = time.monotonic_ns()
        elif self.provider == "apple":
            self._apple_row_read_id = time.monotonic_ns()


class ApplePlaylistEvidence(BaseModel):
    """Identity evidence from an enumerated playlist, including unusable membership."""

    occurrences: list[tuple[str, str | None]] = Field(default_factory=list)
    repeated_handles: dict[str, int] = Field(default_factory=dict)
    ambiguous_catalogs: set[str] = Field(default_factory=set)
    unknown_catalog: bool = False
    membership_complete: bool = True

    def reject(self, catalogs: set[str]) -> None:
        self.membership_complete = False
        self.ambiguous_catalogs.update(catalogs)
        if not catalogs:
            self.unknown_catalog = True

    def check_handle_claims(self, by_handle: dict[str, list[set[str]]]) -> None:
        for handle, rows in by_handle.items():
            if len(rows) > 1:
                self.repeated_handles[handle] = len(rows)
                catalogs = set().union(*rows)
                if len(catalogs) > 1 or (catalogs and not all(rows)):
                    self.reject(catalogs)

    @classmethod
    def from_snapshot(cls, rows: Iterable[dict]) -> "ApplePlaylistEvidence":
        evidence = cls()
        by_handle = defaultdict(list)
        for row in rows:
            if not isinstance(row, dict):
                evidence.reject(set())
                continue
            catalog, handle = row.get("catalog_id"), row.get("library_item_id")
            catalogs = {catalog} if isinstance(catalog, str) and catalog.strip() else set()
            if valid_library_song_id(handle):
                by_handle[handle].append(catalogs)
            if not catalogs:
                evidence.reject(set())
                continue
            if handle is not None and not valid_library_song_id(handle):
                evidence.reject({catalog})
                continue
            evidence.occurrences.append((catalog, handle))
        evidence.check_handle_claims(by_handle)
        return evidence


class RemotePlaylist(BaseModel):
    provider: str
    provider_playlist_id: str
    name: str
    description: str = ""
    is_owner: bool = False
    is_collaborative: bool = False
    snapshot_id: str | None = None
    tracks: list[RemoteTrack] = Field(default_factory=list)
    # False when this pull could not read the playlist's tracks. Callers must
    # keep the last good items, occurrence map, and snapshot.
    tracks_complete: bool = True
    # None means that the raw Apple enumeration never finished or was not supplied.
    apple_evidence: ApplePlaylistEvidence | None = None
    warning: str | None = None


class ProviderDump(BaseModel):
    provider: str
    liked_tracks: list[RemoteTrack] = Field(default_factory=list)
    playlists: list[RemotePlaylist] = Field(default_factory=list)
    extra_library_tracks: list[RemoteTrack] = Field(default_factory=list)
    # Identity evidence only, including rows omitted from incomplete or
    # deduplicated scopes. Never index these as membership or export metadata.
    like_identities: list[tuple[str, str]] = Field(default_factory=list, exclude=True)
    skipped_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    # False when Apple ratings could not be read. Callers must keep prior favorites.
    favorites_complete: bool = True
    library_complete: bool = True
    raw_backup: dict[str, Any] = Field(default_factory=dict)


class AuditProgress(BaseModel):
    run_id: str | None = None
    stage: str
    detail: str = ""
    status: str = "running"
