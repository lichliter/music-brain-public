"""Small, whitelisted pieces of release metadata from existing provider responses."""

import re


def positive(value):
    return value if type(value) is int and value > 0 else None


def ytm_album_id(album):
    value = album.get("id") if isinstance(album, dict) else album
    if isinstance(value, str) and re.fullmatch(r"MPREb_[A-Za-z0-9_-]+", value):
        return value
    return None


def apple_album_id(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        return value.strip()
    return None


def valid_album_id(provider, value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value:
        return False
    if provider == "apple":
        return bool(apple_album_id(value))
    if provider == "ytm":
        return bool(ytm_album_id(value))
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", value))


def album_fields(raw):
    result = {}
    if isinstance(raw.get("raw_metadata"), dict):
        raw = {**raw["raw_metadata"], **raw}
    for key in ("disc_number", "track_number", "total_tracks"):
        if n := positive(raw.get(key)):
            result[key] = n
    for key in ("album_id", "album_type"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    return result


def spotify_album_fields(track, album):
    return album_fields(
        dict(
            album_id=album.get("id"),
            album_type=album.get("album_type"),
            total_tracks=album.get("total_tracks"),
            disc_number=track.get("disc_number"),
            track_number=track.get("track_number"),
        )
    )


def apple_album_fields(resource, attributes):
    relationships = resource.get("relationships")
    albums = relationships.get("albums") if isinstance(relationships, dict) else None
    data = albums.get("data") if isinstance(albums, dict) else None
    album = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
    return album_fields(
        dict(
            album_id=apple_album_id(album.get("id")),
            track_number=attributes.get("trackNumber"),
            disc_number=attributes.get("discNumber"),
        )
    )
