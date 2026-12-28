"""Evidence strong enough to veto an otherwise plausible recording match."""

import re

from music_brain.ingest.album_context import album_fields
from music_brain.ingest.models import RemoteTrack
from music_brain.matching.normalize import (
    Credits,
    artist_title,
    extract_version_tags,
    movement_number,
    normalize_text,
    split_credits,
    versions_compatible,
)


def stored_recording(item: dict) -> RemoteTrack:
    """Extract only recording evidence from partial, possibly legacy provider metadata."""
    attrs = item.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    explicit = item.get("explicit", attrs.get("explicit"))
    rating = item.get("content_rating") or item.get("contentRating") or attrs.get("contentRating")
    duration = item.get("duration_ms")
    raw_meta = item.get("raw_metadata")
    raw_dict = raw_meta if isinstance(raw_meta, dict) else {}
    kind = next(
        (
            candidate
            for candidate in (item.get("source_type"), raw_dict.get("source_type"))
            if candidate in ("local", "upload")
        ),
        None,
    )
    if kind is None and (
        item.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or raw_dict.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or "FEmusic_library_privately_owned_" in str(album_fields(item).get("album_id"))
    ):
        kind = "upload"
    return RemoteTrack(
        provider="", catalog_id="",
        **{key: item[key] for key in ("artist", "title", "album", "isrc")
           if isinstance(item.get(key), str)},
        duration_ms=duration if type(duration) is int else None,
        explicit=explicit if isinstance(explicit, bool) else None,
        content_rating=rating if isinstance(rating, str) else None,
        raw_metadata={
            **album_fields(item),
            **({"source_type": kind} if kind in ("local", "upload") else {}),
        },
    )


def _explicit(track: RemoteTrack) -> bool | None:
    rating = (track.content_rating or "").strip().lower()
    if rating == "explicit":
        return True
    if rating in {"clean", "cleaned"}:
        return False
    return track.explicit


def _title(track: RemoteTrack) -> tuple[str, frozenset[str], Credits]:
    artist, title = artist_title(track.artist, track.title)
    core, credits = split_credits(artist, title)
    base, tags = extract_version_tags(core, "")
    return base, tags, credits


_INLINE_BANG = re.compile(r"(?<=[A-Za-z])!(?=[A-Za-z])")
_INLINE_DOLLAR = re.compile(r"(?<=[A-Za-z])\$(?=[A-Za-z])|\$(?=[A-Za-z])|(?<=[A-Za-z])\$")
_INLINE_AT = re.compile(r"(?<=[A-Za-z])@(?=[A-Za-z])")
_CONJUNCTION = re.compile(r"\s+and\s+")
_COMMA = re.compile(r"\s*,\s*")
_BRACKET_CREDIT = re.compile(
    r"[(\[]\s*(?:(?:feat(?:uring)?|ft)(?:\.\s*|\s+)|with\s+)([^()\[\]]+)[)\]]",
    re.I,
)
_BARE_FEATURE = re.compile(
    r"\b(?:feat(?:uring)?|ft)(?:\.\s*|\s+)([^()\[\]–—]+?)(?=\s*(?:[(\[–—]|-\s|$))",
    re.I,
)


def _fold_stylized_performer(text: str) -> str:
    value = _INLINE_BANG.sub("i", text)
    value = _INLINE_DOLLAR.sub("s", value)
    return _INLINE_AT.sub("a", value)


def _credit_chunks(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return ``(whole_compact, conjunction_parts)`` for each comma-separated credit."""
    chunks: list[tuple[str, tuple[str, ...]]] = []
    for raw in _COMMA.split(text):
        norm = normalize_text(raw)
        if not norm:
            continue
        whole = norm.replace(" ", "")
        parts = tuple(
            part.strip().replace(" ", "")
            for part in _CONJUNCTION.split(norm)
            if part.strip()
        )
        chunks.append((whole, parts))
    return chunks


def _extract_credits(
    track: RemoteTrack,
) -> tuple[list[tuple[str, tuple[str, ...]]], list[tuple[str, tuple[str, ...]]]]:
    artist, title = artist_title(
        _fold_stylized_performer(track.artist),
        _fold_stylized_performer(track.title),
    )
    listed = _credit_chunks(artist)
    guests: list[tuple[str, tuple[str, ...]]] = []

    def take(match: re.Match[str]) -> str:
        guests.extend(_credit_chunks(match[1]))
        return " "

    core = _BRACKET_CREDIT.sub(take, title)
    if bare := _BARE_FEATURE.search(core):
        guests.extend(_credit_chunks(bare[1]))
    return listed, guests


def _performer_pool(
    listed: list[tuple[str, tuple[str, ...]]],
    guests: list[tuple[str, tuple[str, ...]]],
    corroborated_by: set[str],
) -> set[str]:
    # Guests expand across "&"/"and". A listed band name expands only when
    # the opposite credits corroborate both halves. A solo guest named
    # "Marlo" cannot account for "Marlo & The Engine".
    pool: set[str] = set()
    for whole, parts in guests:
        pool.add(whole)
        pool.update(parts)
    for whole, parts in listed:
        pool.add(whole)
        if len(parts) > 1 and all(part in corroborated_by for part in parts):
            pool.update(parts)
    return pool


def _missing_guest(
    guests: list[tuple[str, tuple[str, ...]]], other_performers: set[str]
) -> bool:
    for whole, parts in guests:
        if whole in other_performers:
            continue
        if len(parts) > 1 and all(part in other_performers for part in parts):
            continue
        return True
    return False


def _same_live_annotation(
    left: RemoteTrack, right: RemoteTrack, tags_a: frozenset[str], tags_b: frozenset[str]
) -> bool:
    """A trailing performance note need not be part of a named venue.

    Only relax the comparison for an identical recording clock, artist and
    release. Never strip numbers, differing venues, or recognized edition tags.
    """
    if not (
        "live" in tags_a & tags_b
        and left.duration_ms
        and left.duration_ms == right.duration_ms
        and left.album
        and normalize_text(left.album) == normalize_text(right.album)
        and left.artist
        and normalize_text(left.artist) == normalize_text(right.artist)
    ):
        return False
    delta = tags_a ^ tags_b
    if not delta or any(not tag.startswith("qualifier:live ") for tag in delta):
        return False
    for annotated, other in ((left, right), (right, left)):
        title = re.sub(r"\s+\([^\d()\[\]]+\)$", "", annotated.title)
        if title == annotated.title:
            continue
        if _title(annotated.model_copy(update={"title": title})) == _title(other):
            return True
    return False


def disjoint_latin_labels(left: str, right: str) -> bool:
    """Detect unrelated words without treating a translation as a contradiction."""
    # Cross-script releases frequently supply unrelated display strings.
    # No shared title words in the same Latin script is much stronger evidence.
    a, b = normalize_text(left), normalize_text(right)
    if not (a and b and a.isascii() and b.isascii()) or a in b or b in a:
        return False
    words_a = {w for w in a.split() if len(w) >= 2}
    words_b = {w for w in b.split() if len(w) >= 2}
    return bool(words_a and words_b and words_a.isdisjoint(words_b))


def recording_conflict(
    left: RemoteTrack, right: RemoteTrack, *, same_isrc: bool = False
) -> str | None:
    """Return the review reason for a contradiction, never a positive match.

    Missing labels are unknown. A shared ISRC permits translated titles,
    packaging changes and small clock differences, but labels can reuse it
    for incompatible recordings. Metadata-only matches have stricter release
    and duration checks in the matcher.
    """
    a, b = _explicit(left), _explicit(right)
    if a is not None and b is not None and a != b:
        return "explicitness"
    if not same_isrc:
        return None
    if (
        left.duration_ms
        and left.duration_ms > 0
        and right.duration_ms
        and right.duration_ms > 0
        and abs(left.duration_ms - right.duration_ms) > 15_000
    ):
        return "version"
    base_a, tags_a, _ = _title(left)
    base_b, tags_b, _ = _title(right)
    listed_a, guests_a = _extract_credits(left)
    listed_b, guests_b = _extract_credits(right)
    if guests_a or guests_b:
        fields_a = normalize_text(left.artist), normalize_text(left.title)
        fields_b = normalize_text(right.artist), normalize_text(right.title)
        # Missing fields and localized credits are inconclusive in either direction.
        if all(field and field.isascii() for field in (*fields_a, *fields_b)):
            tokens_a = {whole for whole, _ in listed_a} | {
                token for whole, parts in guests_a for token in (whole, *parts)
            }
            tokens_b = {whole for whole, _ in listed_b} | {
                token for whole, parts in guests_b for token in (whole, *parts)
            }
            pool_a = _performer_pool(listed_a, guests_a, tokens_b)
            pool_b = _performer_pool(listed_b, guests_b, tokens_a)
            if _missing_guest(guests_a, pool_b) or _missing_guest(guests_b, pool_a):
                return "version"
    # "Remixes - EP" may contain the studio track. Compare title qualifiers
    # separately so a release label cannot either invent or hide a named remix.
    if not versions_compatible(tags_a - {"classical_movement"}, tags_b - {"classical_movement"}):
        if not _same_live_annotation(left, right, tags_a, tags_b):
            return "version"
        tags_a = tags_b
    if ("mono" in tags_a) != ("mono" in tags_b):
        return "version"
    _, album_a = extract_version_tags("", left.album)
    _, album_b = extract_version_tags("", right.album)
    # Bare "Extended" on an album can refer to a longer track list. An
    # extended mix or an extended version in the song title still conflicts.
    packaging = {"classical_movement", "remix"}
    if not any(
        re.search(r"\bextended (?:mix|version|edit)\b", t.album, re.I) for t in (left, right)
    ):
        packaging.add("extended")
    if not versions_compatible((album_a | tags_a) - packaging, (album_b | tags_b) - packaging):
        return "version"
    movement_a, movement_b = movement_number(base_a), movement_number(base_b)
    if movement_a is not None and movement_b is not None and movement_a != movement_b:
        return "version"
    if disjoint_latin_labels(base_a, base_b):
        return "version"
    return None
