"""Local YouTube Music snapshot decoding."""

from typing import Any

from music_brain.db import Database
from music_brain.ingest.album_context import ytm_album_id
from music_brain.ingest.artwork import ytm_artwork_url
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProgressCb,
    ProviderIngestionError,
)
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.ingest.playback import ytm_playback
from music_brain.ingest.snapshots import _json_items
from music_brain.secrets_store import SecretsStore

_UPLOAD = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"


async def fetch_ytm_dump(
    store: SecretsStore,
    db: Database,
    progress_cb: ProgressCb = None,
) -> ProviderDump:
    raise ConnectorNotIncluded()


def _unmapped_history(conn, remote: str) -> set[str]:
    """An inventory omission can detach the provider map without retiring receipts."""
    from music_brain.matching.matcher import _playlist_digest

    # The item key identifies the remote even after a split or name pairing.
    # Bound the indexed prefix exactly, including literal underscores in IDs.
    history = {
        pid for pid, in conn.execute(
            """SELECT DISTINCT i.playlist_id FROM playlist_item_provider_map m
               JOIN playlist_items i ON i.id=m.playlist_item_id
               WHERE m.provider='ytm' AND m.provider_item_id>=? AND m.provider_item_id<?""",
            (remote + ":", remote + ";"),
        )
    }
    # Without an item map, the matcher can reuse a detached canonical's
    # digest. Consult its snapshots for vetoes only, never ownership.
    pid = _playlist_digest(RemotePlaylist(provider="ytm", provider_playlist_id=remote, name=""))
    if conn.execute(
        """SELECT 1 FROM playlists p WHERE p.playlist_id=? AND p.sync_mode!='from_ytm'
           AND NOT EXISTS (SELECT 1 FROM playlist_provider_map WHERE playlist_id=p.playlist_id)
           AND EXISTS (SELECT 1 FROM sync_snapshots WHERE provider='ytm'
                       AND scope IN ('playlist:'||p.playlist_id,'live:playlist:'||p.playlist_id))
        """,
        (pid,),
    ).fetchone():
        history.add(pid)
    return history


def _loses_handles(conn, playlist_id, remote, tracks):
    """A positional key cannot replace an identified occurrence in this playlist."""
    missing = {t.catalog_id for t in tracks if t.library_item_id is None}
    identified = set()
    scope = "playlist:" + playlist_id
    for payload, in conn.execute(
        """SELECT snapshot_json FROM sync_snapshots
           WHERE provider='ytm' AND scope IN (?,?)""", (scope, "live:" + scope),
    ):
        rows = _json_items(payload)
        if rows is None:
            return True
        seen = set()
        for row in rows:
            video, handle = row.get("catalog_id"), row.get("library_item_id")
            if not isinstance(video, str) or not video:
                return True
            if video in missing and (handle or video in seen):
                return True
            seen.add(video)
            if isinstance(handle, str) and handle:
                # A known, different video can genuinely have been removed.
                identified.add(handle)
    # Legacy receipts can omit a handle still present in the scoped item map.
    # A recording's global library_item_id may belong to a different playlist.
    for key, in conn.execute(
        """SELECT m.provider_item_id FROM playlist_items i
           JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
           WHERE i.playlist_id=? AND i.deleted_at IS NULL AND m.provider='ytm'""",
        (playlist_id,),
    ):
        if not isinstance(key, str) or not key.startswith(remote + ":"):
            return True
        handle = key.removeprefix(remote + ":")
        position, sep, _ = handle.partition(":")
        if not (sep and position.isdecimal()) and handle not in identified:
            return True
    return False


def _tracks_from_container(payload: Any, skipped: dict[str, int]) -> list[RemoteTrack]:
    rows = payload.get("tracks") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ProviderIngestionError("YouTube Music returned an incomplete likes collection.")
    parsed: list[RemoteTrack] = []
    for item in rows:
        track = _ytm_track(item, skipped)
        if track is not None:
            parsed.append(track)
    return parsed


def _is_ytm_upload(item: dict[str, Any]) -> bool:
    artists = item.get("artists")
    return item.get("videoType") == _UPLOAD or any(
        isinstance(ref, dict) and "FEmusic_library_privately_owned_" in str(ref.get("id"))
        for ref in [item.get("album"), *(artists if isinstance(artists, list) else [])]
    )


def _playlist_private_signal(item: dict[str, Any]) -> bool:
    """Additional private markers may veto a playlist read, never prove an upload."""
    return (
        _is_ytm_upload(item) or item.get("musicVideoType") == _UPLOAD
        or item.get("isPrivate") is True or item.get("source_type") in ("upload", "local")
    )


def _ytm_track(
    item: Any, skipped: dict[str, int], *, allow_uploads: bool = False
) -> RemoteTrack | None:
    if not isinstance(item, dict):
        skipped["unavailable_skipped"] += 1
        return None
    library_id = item.get("setVideoId")
    if library_id is not None and (
        not isinstance(library_id, str)
        or not library_id
        or library_id != library_id.strip()
        or library_id.startswith("pos:")
    ):
        # A supplied but invalid occurrence cannot agree with a null checkpoint.
        raise ProviderIngestionError("YouTube Music returned an invalid setVideoId.")
    video_type = item.get("videoType")
    if video_type == _UPLOAD and not allow_uploads:
        skipped["uploads_skipped"] += 1
        return None
    # Legacy Play Music uploads can have a null videoType. These are already
    # visible in Likes and playlists, so retain membership even on Likes reads.
    private = _is_ytm_upload(item)
    video_id = item.get("videoId")
    if video_id is not None and (
        not isinstance(video_id, str) or video_id != video_id.strip()
    ):
        raise ProviderIngestionError("YouTube Music returned an invalid videoId.")
    if private and (not isinstance(video_id, str) or not video_id.strip()):
        video_id = item.get("entityId")
    if not isinstance(video_id, str) or not video_id.strip():
        skipped["uploads_skipped" if video_type == _UPLOAD else "unavailable_skipped"] += 1
        return None
    album = item.get("album")
    album_name = ""
    if isinstance(album, dict):
        album_name = _text(album.get("name"))
    elif isinstance(album, str):
        album_name = album.strip()
    explicit = item.get("isExplicit") if isinstance(item.get("isExplicit"), bool) else None
    return RemoteTrack(
        provider="ytm",
        catalog_id=video_id.strip(),
        library_item_id=library_id,
        artist=_artist_names(item.get("artists")),
        title=_text(item.get("title")),
        album=album_name,
        duration_ms=_duration_ms(item),
        artwork_url=ytm_artwork_url(item),
        explicit=explicit,
        content_rating="explicit" if explicit is True else None,
        raw_metadata={
            **({"album_id": aid} if not private and (aid := ytm_album_id(album)) else {}),
            **({} if private else ytm_playback(item)),
            # An upload entity ID can preserve a row, but it cannot attest
            # that the response actually supplied its video ID.
            "videoId": _text(item.get("videoId")) or None,
            "setVideoId": library_id,
            "title": _text(item.get("title")),
            "videoType": video_type if isinstance(video_type, str) else None,
            **({"musicVideoType": item["musicVideoType"]}
               if isinstance(item.get("musicVideoType"), str) else {}),
            "explicit": explicit,
            **({"source_type": "upload"} if private else {}),
        },
    )


def _artist_names(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, list):
        return ""
    names: list[str] = []
    for artist in value:
        if isinstance(artist, str) and artist.strip():
            names.append(artist.strip())
        elif isinstance(artist, dict) and isinstance(artist.get("name"), str):
            text = artist["name"].strip()
            if text:
                names.append(text)
    return ", ".join(names)


def _duration_ms(item: dict[str, Any]) -> int | None:
    seconds = item.get("duration_seconds")
    if isinstance(seconds, bool):
        seconds = None
    if isinstance(seconds, int | float) and seconds >= 0:
        return int(seconds * 1000)
    text = item.get("duration")
    if isinstance(text, str):
        return _parse_clock(text.strip())
    return None


def _parse_clock(value: str) -> int | None:
    if ":" not in value:
        return None
    parts = value.split(":")
    if len(parts) == 2:
        parts = ["0", *parts]
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        return None
    hours, minutes, seconds = (int(part) for part in parts)
    if minutes > 59 or seconds > 59:
        return None
    return ((hours * 60 + minutes) * 60 + seconds) * 1000


def _playlist_id(entry: dict[str, Any]) -> str | None:
    for key in ("playlistId", "id"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()
