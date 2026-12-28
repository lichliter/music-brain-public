"""Strict alignment of complete cached tracklists for split inspection and manual review."""

import re
from itertools import product

from music_brain.ingest.album_context import positive
from music_brain.matching.artwork_similarity import compare_artwork_urls
from music_brain.matching.normalize import (
    extract_version_tags,
    movement_number,
    normalize_isrc,
    normalize_text,
)
from music_brain.matching.recording import recording_conflict, stored_recording
from music_brain.matching.tracklist_similarity import (
    _ordered,
    _rerecord_signature,
    _resolve,
    _slot_parts,
    _slot_version_tags,
    album_recording_version_conflict,
    compare_track_album_context,
    compatible_tracks,
    private,
)

# Remove packaging inside compound labels before comparing named takes, mixes, etc.
_PACKAGING = re.compile(
    r"\b(?:(?:the )?rudy van gelder|rvg)(?: edition)?\b|"
    r"\b(?:digital )?re-?master(?:ed)?(?: \d{4})?\b|"
    r"\bvocal ver(?:sion)?\b",
    re.I,
)
_NUMBERED_TAKE = re.compile(
    r"\b(?:(?:alternate|alternative|alt\.?)\s+)?take\s*(?:no\.?\s*|#\s*)?(\d+)\b", re.I
)
_RATING = re.compile(r"\b(clean|explicit|edited)\b", re.I)
_GENERIC_TAKE = re.compile(
    r"(?: - | \()(?:Rudy Van Gelder Edition/)?Alternate Take */ *Remastered"
    r"(?:[ /](?:19|20)\d\d)?(?:/Rudy Van Gelder Edition)?\)?$",
    re.I,
)


def _take_label_only(left, right):
    """An unnumbered take in a remaster suffix can describe a neighbouring slot.

    Never apply this to the selected recording or compare two numbered takes.
    Require identical title text after removing only the edition and take labels.
    """
    for generic, other in ((left, right), (right, left)):
        suffix = _GENERIC_TAKE.search(generic)
        if not suffix:
            continue
        base = generic[: suffix.start()].strip()
        alternate = _NUMBERED_TAKE.sub("", other, count=1).rstrip(" -()/")
        if base and base.casefold() == alternate.casefold():
            return True
    return False


def _version(title, provider, number):
    if provider == "ytm":
        title = re.sub(rf"^\s*0?{number}\.\s+", "", title)
    title = _NUMBERED_TAKE.sub(r"Take \1", _PACKAGING.sub("", title))
    return (
        tuple(re.findall(r"\b(?:19|20)\d{2}\b", title)),
        movement_number(title),
        _slot_parts(title),
        _rerecord_signature(title),
        _slot_version_tags(title),
        "mono" in extract_version_tags(title, "")[1],
        tuple(_RATING.findall(title.casefold())),
    )


def _review_title(title):
    # Only strip a pure remaster annotation. Preserve named mixes, take numbers,
    # guest credits and every other qualifier for compatible_tracks.
    base, tags = extract_version_tags(title, "")
    return base if tags == {"remaster"} else title


def _review_album(name):
    # "(Vol. 2 / The Rudy Van Gelder Edition)" otherwise creates a spurious
    # "qualifier:vol 2" recording tag. Keep and compare the volume separately.
    return re.sub(r"\((vol(?:ume)?\.?\s+\d+)\s*/\s*", r"\1 (", name, flags=re.I)


def _review_album_conflict(left, right):
    return bool(left and right) and (
        _slot_parts(left) != _slot_parts(right)
        or album_recording_version_conflict(_review_album(left), _review_album(right))
    )


def _aligned(left, right, ctx, raw, canonical_isrc, *, for_bind=False):
    """Check the ordered clocks, positions and versions, including both catalog IDs."""
    a, x, _ = _resolve(left, ctx)
    b, y, _ = _resolve(right, ctx)
    if not a or not b or not a.complete or not b.complete or a.track_count != b.track_count:
        return False
    if a.provider == b.provider or a.track_count < 3:
        return False
    if b.provider == "ytm":
        a, b, x, y = b, a, y, x
    tracks, other = _ordered(a), _ordered(b)
    anchors = []
    codes = {normalize_isrc(canonical_isrc)}
    for album, entries, item in ((a, tracks, x), (b, other, y)):
        data = item if for_bind else raw[album.provider, item["catalog_id"]]
        if private(data) or item.get("total_tracks", album.track_count) != album.track_count:
            return False
        hits = [i for i, t in enumerate(entries) if t.catalog_id == item["catalog_id"]]
        if len(hits) != 1 or len({t.duration_ms for t in entries if positive(t.duration_ms)}) < 3:
            return False
        i = hits[0]
        t = entries[i]
        number, disc = t.track_number or i + 1, t.disc_number or 1
        recorded = stored_recording(data)
        if for_bind and (
            _review_album_conflict(recorded.album, album.album_name)
            or (
                recorded.title
                and normalize_text(_review_title(recorded.title))
                != normalize_text(_review_title(t.title))
            )
        ):
            return False
        if (
            item.get("track_number", number) != number
            or item.get("disc_number", disc) != disc
            or (
                positive(recorded.duration_ms)
                and positive(t.duration_ms)
                and abs(recorded.duration_ms - t.duration_ms) > 3000
            )
            or (
                recorded.title
                and _version(recorded.title, album.provider, i + 1)
                != _version(t.title, album.provider, i + 1)
            )
        ):
            return False
        anchors.append((i, recorded))
        codes.update((normalize_isrc(recorded.isrc), normalize_isrc(t.isrc)))
    (i, first), (j, second) = anchors
    album_conflict = _review_album_conflict if for_bind else album_recording_version_conflict
    if (
        i != j
        or len(codes - {None}) > 1
        or (
            positive(first.duration_ms)
            and positive(second.duration_ms)
            and abs(first.duration_ms - second.duration_ms) > 3000
        )
        or recording_conflict(first, second)
        or album_conflict(first.album, second.album)
        or album_conflict(a.album_name, b.album_name)
    ):
        return False
    for n, (u, v) in enumerate(zip(tracks, other, strict=True), 1):
        ms, other_ms = positive(u.duration_ms), positive(v.duration_ms)
        if not ms or not other_ms:
            return False
        if a.provider == "ytm":
            if ms != (other_ms + 999) // 1000 * 1000:
                return False
        elif abs(ms - other_ms) > 5:
            return False
        if (
            (u.disc_number or 1, u.track_number or n) != (v.disc_number or 1, v.track_number or n)
            or len({normalize_isrc(u.isrc), normalize_isrc(v.isrc)} - {None}) > 1
            or (
                _version(u.title, a.provider, n) != _version(v.title, b.provider, n)
                and (for_bind or n == i + 1 or not _take_label_only(u.title, v.title))
            )
        ):
            return False
    return True


def aligned_review_recording(left, candidate, ctx, canonical_isrc):
    """Corroborate an unowned choice without relaxing automatic or owned matches."""
    source = left[0]
    for item in (source, candidate):
        recording = stored_recording(item)
        if not (
            item.get("catalog_id")
            and positive(recording.duration_ms)
            and normalize_text(recording.artist)
            and normalize_text(_review_title(recording.title))
        ):
            return False
    # Check the queued source and all current bindings, including aliases. A
    # matching pair alone cannot clear another binding's conflicting evidence.
    if not all(_aligned(t, candidate, ctx, None, canonical_isrc, for_bind=True) for t in left):
        return False

    def clean(item):
        track = stored_recording(item)
        return dict(item, title=_review_title(track.title), album=_review_album(track.album))

    return compatible_tracks([clean(t) for t in left], [clean(candidate)], canonical_isrc)


def split_tracklist_verdict(left, right, *, ctx, covers, raw, canonical_isrc):
    """A title-only disagreement can be inconclusive, never proof of a match."""
    best = "unknown"
    for x, y in product(left, right):
        result = compare_track_album_context(x, y, ctx)
        if result.verdict == "different":
            if (
                result.reason != "low_tracklist_overlap"
                or compare_artwork_urls([x["artwork_url"]], [y["artwork_url"]], covers)[0] != "same"
                or not _aligned(x, y, ctx, raw, canonical_isrc)
            ):
                return "different"
            best = "ambiguous"
        elif result.verdict == "same" and best == "unknown":
            best = "same"
    return best
