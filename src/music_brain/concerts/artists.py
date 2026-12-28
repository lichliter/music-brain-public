"""Build a fresh artist index without multiplying playlist occurrences."""

import re
from functools import lru_cache

from music_brain.matching.normalize import normalize_text, split_credits
from music_brain.playlist_ownership import playlist_songs_sql

_SKIP_ARTISTS = frozenset({"", "unknown", "various artists", "unknown artist"})

# Single artists / bands whose official names contain commas or ampersands and
# must not be split into unrelated words (e.g. "Blood, Sweat & Tears" -> "Sweat").
_ATOMIC_BANDS: tuple[str, ...] = (
    "Blood, Sweat & Tears",
    "Blood, Sweat and Tears",
    "Earth, Wind & Fire",
    "Earth, Wind and Fire",
    "Crosby, Stills, Nash & Young",
    "Crosby, Stills & Nash",
    "Emerson, Lake & Palmer",
    "Emerson, Lake & Powell",
    "Peter, Paul & Mary",
    "Peter, Paul and Mary",
    "Tyler, The Creator",
    "Simon & Garfunkel",
    "Hall & Oates",
    "Daryl Hall & John Oates",
    "Mumford & Sons",
    "Belle & Sebastian",
    "Iron & Wine",
    "She & Him",
    "Tegan & Sara",
    "Brooks & Dunn",
    "Sam & Dave",
    "Sonny & Cher",
    "Ashford & Simpson",
    "Coheed & Cambria",
    "Of Mice & Men",
    "The Mamas & The Papas",
    "Kool & The Gang",
    "Sly & The Family Stone",
    "Bob Marley & The Wailers",
    "Tom Petty & The Heartbreakers",
    "Huey Lewis & The News",
    "Gladys Knight & The Pips",
    "Echo & The Bunnymen",
    "Hootie & The Blowfish",
    "Fitz & The Tantrums",
    "Edward Sharpe & The Magnetic Zeros",
    "Nathaniel Rateliff & The Night Sweats",
    "Nick Cave & The Bad Seeds",
    "Bruce Springsteen & The E Street Band",
    "Prince & The Revolution",
)
_ATOMIC_PATTERN = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(name) for name in sorted(_ATOMIC_BANDS, key=len, reverse=True))
    + r")(?!\w)",
    re.I,
)
_BACKING_BAND = re.compile(r"^(.+?)\s+(?:&|and)\s+(the\s+.+)$", re.I)


@lru_cache(maxsize=20_000)
def _performer_keys(artist: str, title: str) -> tuple[set[str], dict[str, str]]:
    preserved: dict[str, str] = {}

    def mask(match: re.Match[str]) -> str:
        raw = match.group(0).strip()
        key = normalize_text(raw)
        if key:
            preserved[key] = raw
        return ""

    masked_artist = _ATOMIC_PATTERN.sub(mask, artist)
    masked_title = _ATOMIC_PATTERN.sub(mask, title)
    # Keep "Leader & The Backing Band" as a single act (plus the named leader),
    # rather than splitting out an orphaned "The Gang" / "The News" / "The Jazz Messengers".
    backing = _BACKING_BAND.fullmatch(masked_artist.strip())
    if backing and "," not in backing.group(1):
        full = masked_artist.strip()
        leader = backing.group(1).strip()
        if fk := normalize_text(full):
            preserved[fk] = full
        if lk := normalize_text(leader):
            preserved[lk] = leader
        masked_artist = ""

    cleaned = re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+", ", ", masked_artist, flags=re.I)
    _, credits = split_credits(cleaned, masked_title)
    names = {
        normalize_text(n): n.strip()
        for n in re.split(
            r",|\s+&\s+|[()\[\]]|\b(?:feat|ft|featuring)\.?\s+",
            cleaned + "," + masked_title,
            flags=re.I,
        )
    }
    names.update(preserved)
    keys = ({k for group in credits.performers for k in group} | set(preserved)) - _SKIP_ARTISTS
    return keys, names


def library_artists(db, scope):
    with db.connect() as conn:
        rows = conn.execute(f"""
        WITH members AS (
            SELECT DISTINCT i.canonical_id FROM {playlist_songs_sql()} i
            JOIN playlists p USING(playlist_id)
            WHERE p.deleted_at IS NULL
        )
        SELECT display_artist,display_title,l.canonical_id IS NOT NULL,
               m.canonical_id IS NOT NULL
        FROM tracks t LEFT JOIN likes l ON t.canonical_id=l.canonical_id
          AND l.is_liked=1 AND l.deleted_at IS NULL
        LEFT JOIN members m ON t.canonical_id=m.canonical_id
        WHERE (l.canonical_id IS NOT NULL OR m.canonical_id IS NOT NULL)
          AND coalesce(t.source_type,'catalog')='catalog'
        ORDER BY display_artist,display_title
        """).fetchall()
    artists = {}
    for artist, title, liked, playlist in rows:
        if scope == "liked_only" and not liked:
            continue
        keys, names = _performer_keys(artist, title)
        for key in keys:
            a = artists.setdefault(
                key,
                dict(
                    norm_artist=key,
                    display_name=names.get(key, key),
                    active_track_count=0,
                    liked_track_count=0,
                    playlist_track_count=0,
                    sample_tracks=[],
                ),
            )
            a["active_track_count"] += 1
            a["liked_track_count"] += liked
            a["playlist_track_count"] += playlist
            if len(a["sample_tracks"]) < 3:
                a["sample_tracks"].append(title)
    return artists


def artist_tracks(db, norm_artist: str, scope: str) -> list[dict]:
    target = normalize_text(norm_artist)
    if not target or target in _SKIP_ARTISTS:
        return []
    with db.connect() as conn:
        rows = conn.execute(f"""
        WITH members AS (
            SELECT DISTINCT i.canonical_id FROM {playlist_songs_sql()} i
            JOIN playlists p USING(playlist_id)
            WHERE p.deleted_at IS NULL
        )
        SELECT t.canonical_id, t.display_artist, t.display_title, t.display_album,
               t.artwork_url, l.canonical_id IS NOT NULL AS is_liked
        FROM tracks t LEFT JOIN likes l ON t.canonical_id=l.canonical_id
          AND l.is_liked=1 AND l.deleted_at IS NULL
        LEFT JOIN members m ON t.canonical_id=m.canonical_id
        WHERE (l.canonical_id IS NOT NULL OR m.canonical_id IS NOT NULL)
          AND coalesce(t.source_type,'catalog')='catalog'
        ORDER BY is_liked DESC, t.display_title COLLATE NOCASE, t.display_album COLLATE NOCASE
        """).fetchall()
        matched = []
        for row in rows:
            if scope == "liked_only" and not row["is_liked"]:
                continue
            keys, _ = _performer_keys(row["display_artist"], row["display_title"])
            if target in keys:
                matched.append(dict(row))
        if not matched:
            return []
        ids = [r["canonical_id"] for r in matched]
        placeholders = ",".join("?" for _ in ids)
        pl_rows = conn.execute(
            f"""
            SELECT DISTINCT i.canonical_id, p.name
            FROM {playlist_songs_sql()} i
            JOIN playlists p USING(playlist_id)
            WHERE p.deleted_at IS NULL
              AND i.canonical_id IN ({placeholders})
            ORDER BY p.name COLLATE NOCASE
            """,
            ids,
        ).fetchall()
    by_track: dict[str, list[str]] = {}
    for pl in pl_rows:
        by_track.setdefault(pl["canonical_id"], []).append(pl["name"])
    return [
        {
            "canonical_id": r["canonical_id"],
            "display_artist": r["display_artist"],
            "display_title": r["display_title"],
            "display_album": r["display_album"],
            "artwork_url": r["artwork_url"],
            "is_liked": bool(r["is_liked"]),
            "playlists": by_track.get(r["canonical_id"], []),
        }
        for r in matched
    ]
