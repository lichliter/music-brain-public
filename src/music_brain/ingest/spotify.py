"""Read-only Spotify library pull. Never writes or deletes on the remote."""

from typing import Any

import httpx

from music_brain.auth import spotify as spotify_auth
from music_brain.auth.guard import CredentialsChanged
from music_brain.auth.spotify import SpotifyAuthError, SpotifyAuthExpired, SpotifyAuthRateLimited
from music_brain.db import Database
from music_brain.ingest.album_context import spotify_album_fields
from music_brain.ingest.artwork import spotify_artwork_url
from music_brain.ingest.http import (
    MAX_PAGES,
    ProgressCb,
    ProviderAuthExpired,
    ProviderIngestionError,
    ProviderRequestError,
    get_response,
    is_transient_provider_error,
    raise_for_status,
    rate_limited,
    report,
    require_origin,
    resolve_next,
)
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.ingest.playback import spotify_playback
from music_brain.secrets_store import SecretsStore, generation_of
from music_brain.spotify_telemetry import TrackedClient

HOST = "api.spotify.com"
ORIGIN = "https://api.spotify.com"
_ME = f"{ORIGIN}/v1/me"
_TRACKS = f"{ORIGIN}/v1/me/tracks?limit=50"
_PLAYLISTS = f"{ORIGIN}/v1/me/playlists?limit=50"


async def fetch_spotify_dump(
    store: SecretsStore,
    db: Database,
    progress_cb: ProgressCb = None,
) -> ProviderDump:
    await report(progress_cb, "spotify", "Checking Spotify credentials")
    stored = store.read("spotify") or {}
    expected = generation_of(stored)
    try:
        access_token = await spotify_auth.ensure_access_token(store, db)
    except SpotifyAuthRateLimited as exc:
        raise rate_limited(exc.retry_after) from exc
    except SpotifyAuthExpired as exc:
        raise ProviderAuthExpired(generation=expected) from exc
    except SpotifyAuthError as exc:
        raise ProviderRequestError("Spotify read-only pull failed.") from exc
    token = {"access_token": access_token}
    skipped = {"null_tracks": 0, "local_uploads": 0, "non_tracks": 0, "unavailable": 0}
    warnings: list[str] = []
    async with spotify_auth.client_factory() as client:
        me = await _get_json(client, _ME, token, store, db, expected)
        user_id = me.get("id")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ProviderRequestError("Spotify profile did not include an id.")
        await report(progress_cb, "spotify", "Fetching liked songs")
        liked_items = await _paginate(client, _TRACKS, token, store, db, expected)
        await report(progress_cb, "spotify", "Fetching playlists")
        playlist_items = await _paginate(client, _PLAYLISTS, token, store, db, expected)
        liked: list[RemoteTrack] = []
        for item in liked_items:
            track = _track_from_saved(item, skipped)
            if track is not None:
                liked.append(track)
        playlists: list[RemotePlaylist] = []
        playlist_raw_tracks: list[dict[str, Any]] = []
        for item in playlist_items:
            if not isinstance(item, dict):
                continue
            playlist_id = item.get("id")
            if not isinstance(playlist_id, str) or not playlist_id:
                continue
            await report(progress_cb, "spotify", f"Fetching playlist {_safe_name(item)}")
            remote, raw_tracks = await _load_playlist(
                client,
                item,
                user_id=user_id,
                token=token,
                store=store,
                db=db,
                expected=expected,
                skipped=skipped,
            )
            playlists.append(remote)
            if remote.warning:
                warnings.append(f"{remote.name}: {remote.warning}")
            playlist_raw_tracks.append({"id": playlist_id, "items": raw_tracks})
    _ensure_generation(store, expected)
    return ProviderDump(
        provider="spotify",
        liked_tracks=liked,
        playlists=playlists,
        skipped_counts=skipped,
        warnings=warnings,
        raw_backup={
            "profile": me,
            "liked_tracks": liked_items,
            "playlists": playlist_items,
            "playlist_tracks": playlist_raw_tracks,
        },
    )


async def _load_playlist(
    client: httpx.AsyncClient,
    item: dict[str, Any],
    *,
    user_id: str,
    token: dict[str, str],
    store: SecretsStore,
    db: Database,
    expected: str | None,
    skipped: dict[str, int],
) -> tuple[RemotePlaylist, list[Any]]:
    playlist_id = str(item["id"])
    owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
    owner_id = owner.get("id") if isinstance(owner, dict) else None
    remote = RemotePlaylist(
        provider="spotify",
        provider_playlist_id=playlist_id,
        name=_safe_name(item) or "Untitled playlist",
        description=_text(item.get("description")),
        is_owner=isinstance(owner_id, str) and owner_id == user_id,
        is_collaborative=bool(item.get("collaborative")),
        snapshot_id=_text(item.get("snapshot_id")) or None,
    )
    url = f"{ORIGIN}/v1/playlists/{playlist_id}/items?limit=100"
    try:
        items = await _paginate(client, url, token, store, db, expected)
    except ProviderIngestionError:
        raise
    except ProviderAuthExpired as exc:
        if exc.status == 403:
            remote.tracks_complete = False
            remote.warning = "Playlist tracks are not available (HTTP 403)."
            return remote, []
        raise
    except ProviderRequestError as exc:
        if exc.status == 404 or is_transient_provider_error(exc):
            remote.tracks_complete = False
            status = exc.status if exc.status is not None else "error"
            remote.warning = f"Playlist tracks are not available (HTTP {status})."
            return remote, []
        raise
    tracks: list[RemoteTrack] = []
    for saved in items:
        track = _track_from_saved(saved, skipped)
        if track is not None:
            tracks.append(track)
    remote.tracks = tracks
    return remote, items


async def _paginate(
    client: httpx.AsyncClient,
    url: str,
    token: dict[str, str],
    store: SecretsStore,
    db: Database,
    expected: str | None,
) -> list[Any]:
    items: list[Any] = []
    seen: set[str] = set()
    pages = 0
    total: int | None = None
    current: str | None = require_origin(url, HOST)
    while current:
        if current in seen:
            raise ProviderIngestionError("Provider pagination repeated a next URL.")
        seen.add(current)
        body = await _get_json(client, current, token, store, db, expected)
        page_items = body.get("items")
        if not isinstance(page_items, list):
            raise ProviderIngestionError("Provider page did not include a list of items.")
        items.extend(page_items)
        pages += 1
        count = body.get("total")
        if type(count) is int:
            if total not in (None, count):
                raise ProviderIngestionError("Spotify's list changed while it was being read.")
            total = count
        nxt = resolve_next(current, body.get("next"), HOST)
        if nxt is not None and pages >= MAX_PAGES:
            raise ProviderIngestionError(
                "Provider pagination exceeded the page limit before the catalog ended."
            )
        current = nxt
    # A scan would record the songs that are missing here as removed.
    if total is not None and len(items) < total:
        raise ProviderIngestionError("Spotify returned fewer items than it announced.")
    return items


async def refresh_after_401(store: SecretsStore, db: Database, expected: str | None) -> str:
    """Refresh the same credential and preserve an unrecovered 401 on failure."""
    _ensure_generation(store, expected)
    try:
        return await spotify_auth.ensure_access_token(store, db, force=True)
    except SpotifyAuthRateLimited as exc:
        raise ProviderAuthExpired.after_401(expected, rate_limited(exc.retry_after)) from exc
    except SpotifyAuthExpired as exc:
        raise ProviderAuthExpired(generation=expected) from exc
    except (SpotifyAuthError, httpx.HTTPError) as exc:
        raise ProviderAuthExpired(generation=None) from exc


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    token: dict[str, str],
    store: SecretsStore,
    db: Database,
    expected: str | None,
) -> dict[str, Any]:
    response = await _authorized_get(client, url, token["access_token"], store, expected)
    if response.status_code == 401:
        try:
            token["access_token"] = await refresh_after_401(store, db, expected)
        except ProviderAuthExpired as exc:
            if exc.generation is None and exc.status != 429:
                # An audit cannot apply writes. A transient refresh error stops
                # this read without requiring a reconnect.
                raise ProviderIngestionError("Spotify could not refresh the token.") from exc
            raise
        response = await _authorized_get(client, url, token["access_token"], store, expected)
    if response.status_code in (401, 403):
        raise ProviderAuthExpired(generation=expected, status=response.status_code)
    return raise_for_status(response)


async def _authorized_get(
    client: httpx.AsyncClient,
    url: str,
    token: str,
    store: SecretsStore,
    expected: str | None,
) -> httpx.Response:
    return await get_response(
        TrackedClient(client, store),
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        host=HOST,
        before_request=lambda: _ensure_generation(store, expected),
    )


def _ensure_generation(store: SecretsStore, expected: str | None) -> None:
    current = generation_of(store.read("spotify"))
    if not expected or current != expected:
        raise CredentialsChanged()


def _track_from_saved(item: Any, skipped: dict[str, int]) -> RemoteTrack | None:
    if not isinstance(item, dict):
        skipped["null_tracks"] += 1
        return None
    if item.get("is_local") is True:
        skipped["local_uploads"] += 1
        return None
    track = item.get("item") if "item" in item else item.get("track")
    added_at = item.get("added_at") if isinstance(item.get("added_at"), str) else None
    if track is None:
        skipped["null_tracks"] += 1
        return None
    if not isinstance(track, dict):
        skipped["unavailable"] += 1
        return None
    if track.get("is_local") is True:
        skipped["local_uploads"] += 1
        return None
    kind = track.get("type")
    if kind != "track":
        skipped["non_tracks"] += 1
        return None
    catalog_id = track.get("id")
    if not isinstance(catalog_id, str) or not catalog_id:
        skipped["unavailable"] += 1
        return None
    external = track.get("external_ids") if isinstance(track.get("external_ids"), dict) else {}
    isrc = external.get("isrc") if isinstance(external.get("isrc"), str) else None
    album = track.get("album") if isinstance(track.get("album"), dict) else {}
    duration = track.get("duration_ms")
    explicit = track.get("explicit") if isinstance(track.get("explicit"), bool) else None
    linked = track.get("linked_from") if isinstance(track.get("linked_from"), dict) else None
    playable = track.get("is_playable") if isinstance(track.get("is_playable"), bool) else None
    local = track.get("is_local") if isinstance(track.get("is_local"), bool) else None
    raw = {
        **spotify_album_fields(track, album),
        **spotify_playback(track),
        "id": catalog_id,
        "name": _text(track.get("name")),
        "explicit": bool(track.get("explicit")),
        "duration_ms": duration
        if isinstance(duration, int) and not isinstance(duration, bool)
        else None,
        "isrc": isrc,
    }
    if local is not None:
        raw["is_local"] = local
    if playable is not None:
        # A relink can play even though it cannot prove the original copy.
        # Keep the provider's answer for disappearance and recovery checks.
        if playable and raw.get("is_playable") is False:
            raw["playback_restricted"] = True
        raw["is_playable"] = playable
    if linked is not None:
        raw["linked_from"] = True
    other_ids = {
        key: value
        for key, value in external.items()
        if isinstance(key, str) and key != "isrc" and value not in (None, "")
    }
    if other_ids:
        raw["other_external_id"] = True
    # A blank unplayable save is still that library row. It is not a rating,
    # a relink, or metadata we may write over the recording we already stored.
    opaque = _opaque_response(
        local=local,
        playable=playable,
        linked=linked is not None,
        isrc=isrc,
        artist=_artists(track.get("artists")),
        title=_text(track.get("name")),
        album=_text(album.get("name") if isinstance(album, dict) else None),
        duration=raw["duration_ms"],
        external=other_ids,
    )
    linked_from = _linked_from_id(track)
    if linked_from and linked_from != catalog_id:
        raw["linked_from_id"] = linked_from
    restriction = _restriction_reason(track)
    if restriction:
        raw["restriction"] = restriction
    return RemoteTrack(
        provider="spotify",
        catalog_id=catalog_id,
        isrc=isrc,
        artist=_artists(track.get("artists")),
        title=_text(track.get("name")),
        album=_text(album.get("name") if isinstance(album, dict) else None),
        duration_ms=raw["duration_ms"],
        added_at=added_at,
        artwork_url=spotify_artwork_url(album),
        explicit=None if opaque else explicit,
        content_rating=None if opaque else ("explicit" if explicit is True else None),
        raw_metadata=raw,
    )


def _opaque_response(
    *,
    local: bool | None,
    playable: bool | None,
    linked: bool,
    isrc: str | None,
    artist: str,
    title: str,
    album: str,
    duration: int | None,
    external: dict,
) -> bool:
    """True for one nonlocal unplayable save with no title, credit, album, clock, or relink."""
    return (
        local is False
        and playable is False
        and not linked
        and not isrc
        and not artist.strip()
        and not title.strip()
        and not album.strip()
        and duration == 0
        and not any(external.values())
    )


def opaque_saved_track(track: RemoteTrack) -> bool:
    """The decoded shape of a blank unplayable Spotify save. Not proof of membership."""
    raw = track.raw_metadata or {}
    return track.provider == "spotify" and _opaque_response(
        local=raw.get("is_local") if isinstance(raw.get("is_local"), bool) else None,
        playable=raw.get("is_playable") if isinstance(raw.get("is_playable"), bool) else None,
        linked=bool(raw.get("linked_from")),
        isrc=track.isrc or (raw.get("isrc") if isinstance(raw.get("isrc"), str) else None),
        artist=track.artist or "",
        title=track.title or "",
        album=track.album or "",
        duration=track.duration_ms,
        external={"other": True} if raw.get("other_external_id") else {},
    )


def _linked_from_id(track: dict[str, Any]) -> str | None:
    """The saved catalog id when Spotify serves a different track object."""
    linked = track.get("linked_from")
    if not isinstance(linked, dict):
        return None
    raw = linked.get("id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip()


def _restriction_reason(track: dict[str, Any]) -> str | None:
    restrictions = track.get("restrictions")
    if not isinstance(restrictions, dict):
        return None
    reason = restrictions.get("reason")
    if not isinstance(reason, str):
        return None
    token = reason.strip().lower()
    if token in {"market", "product", "explicit", "unavailable"}:
        return token
    return None


def _artists(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    names = []
    for artist in value:
        if isinstance(artist, dict) and isinstance(artist.get("name"), str):
            text = artist["name"].strip()
            if text:
                names.append(text)
    return ", ".join(names)


def _safe_name(item: dict[str, Any]) -> str:
    return _text(item.get("name"))


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()
