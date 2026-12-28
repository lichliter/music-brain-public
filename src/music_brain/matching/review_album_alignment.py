"""Conservative album-label evidence for individual catalog review only."""

import re
import unicodedata
from dataclasses import dataclass
from itertools import product

from music_brain.ingest.album_context import positive, valid_album_id
from music_brain.ingest.artwork import provider_url
from music_brain.matching.normalize import (
    _ALBUM_RELEASE_TYPE,
    _LANGUAGE_EDITION,
    album_guests,
    album_versions_compatible,
    extract_version_tags,
    missing_artist,
    normalize_isrc,
    normalize_text,
    session_metadata,
    short_release,
    standard_repertoire,
    title_aliases,
)
from music_brain.matching.split_tracklists import _aligned, aligned_review_recording
from music_brain.matching.tracklist_similarity import (
    AlbumTrackEntry,
    CachedAlbumTracklist,
    TracklistContext,
    _ordered,
    _resolve,
    _strip_slot_credits,
    _titles_match,
    compatible_tracks,
    private,
)


def _literal(value):
    """Keep punctuation, including credit separators and the dash introducing a reading."""
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("’", "'").split())


def _soundtrack_base(apple, video):
    """Require independent, explicit soundtrack credits on BOTH cached releases."""
    base = apple.removesuffix(" original soundtrack")
    before, middle, after = video.partition(" original soundtrack ")
    if (
        base != apple
        and middle
        and before
        and after
        and base == f"{before} {after}"
        and len(base.split()) >= 3
        and not _ALBUM_RELEASE_TYPE.search(base)
    ):
        return base
    return None


def _artist_prefix(apple, video):
    """One extra given name, with the whole longer credit printed on the other album."""
    short = _literal(apple["artist"]).split()
    full = _literal(video["artist"]).split()
    pieces = _literal(apple["album"]).split(maxsplit=3)
    if (
        len(short) != 2
        or len(full) != 3
        or len(pieces) != 4
        or len(short[1]) < 3
        or not all(word.isalpha() and len(word) >= 2 for word in (*short, *full, *pieces[:3]))
    ):
        return False
    names = normalize_text(video["artist"]).split()
    residual = normalize_text(video["album"])
    return (
        names[1:] == normalize_text(apple["artist"]).split()
        and len(set(names)) == 3
        and not set(names) & {"the", "feat", "featuring", "ft", "with", "and", "vs", "duo"}
        and not standard_repertoire(video["artist"])
        and not extract_version_tags(video["artist"], "")[1]
        and _strip_slot_credits(apple["title"]) == apple["title"]
        and not album_guests(video["album"])
        and names == normalize_text(" ".join(pieces[:3])).split()
        and len(residual) >= 4
        and pieces[3] == _literal(video["album"])
        and not _ALBUM_RELEASE_TYPE.search(residual)
    )


# A small vocabulary of corroborated readings, never a guess for unknown kanji.
_KANJI = {"悲": "kana", "星": "hoshi", "風": "kaze", "未来": "mirai", "吹": "fu"}
_KANA = dict(
    zip(
        "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
        "がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽ",
        (
            "a i u e o ka ki ku ke ko sa shi su se so ta chi tsu te to na ni nu ne no "
            "ha hi fu he ho ma mi mu me mo ya yu yo ra ri ru re ro wa wo n "
            "ga gi gu ge go za ji zu ze zo da ji zu de do ba bi bu be bo pa pi pu pe po"
        ).split(),
        strict=True,
    )
)


def _matches_reading(native, latin):
    tokens = re.findall(r"[一-鿿]+|.", native)
    if not tokens or not re.fullmatch(r"[a-z]+(?: [a-z]+){1,4}", latin):
        return False
    parts = [_KANJI.get(token) or _KANA.get(token) for token in tokens]
    return all(parts) and latin.replace(" ", "") == "".join(parts)


def _repeated_title(short, long):
    """The full bilingual title must survive, then a reading and the SAME Latin phrase."""
    short, long = _literal(short), _literal(long)
    parts = re.fullmatch(r"([一-鿿]{1,2})([ぁ-ん]{4,}) ([a-z']+(?: [a-z']+){2,})", short)
    if not parts:
        return False
    kanji, kana, phrase = parts.groups()
    if (
        len(phrase) < 10
        or normalize_text(phrase) not in title_aliases(short)
        or not long.startswith(short + " - ")
        or not long.endswith(" " + phrase)
    ):
        return False
    reading = long.removeprefix(short + " - ").removesuffix(" " + phrase)
    return _matches_reading(kanji + kana, reading)


# A bare performance credit need not be a version tag ("Piano Solo", "Studio Recording").
_PERFORMANCE_WORD = re.compile(
    r"\b(?:take[ivxlcdm]*|outtake|alt(?:ernate|ernative)?|arrangement|performance|recording|"
    r"studio|stereo|solo|duo|duet|vocals?|inst|cut|reprise|tour|show|backing|accompaniment|"
    r"only|minus|karaoke|version|overdub|playback|demo|mix|dub|remake|unplugged|rework)\b"
)


def _neighbor_titles(apple, video):
    """Account for added text even when the general matcher accepts it as an alias."""
    short, long = _literal(apple), _literal(video)
    if normalize_text(short) == normalize_text(long) or long == "a " + short:
        return True
    native, dash, latin = long.partition(" - ")
    if not dash:
        return False
    if latin == short:
        # A repeated title with different punctuation, or a verified Japanese reading.
        return normalize_text(native) == normalize_text(short) or _matches_reading(native, short)
    if native != short or not re.search(r"[ぁ-ヺ一-鿿]", native):
        return False
    # Only a plain Latin translation may follow an unchanged Japanese title.
    return bool(
        re.fullmatch(r"[a-z]+(?:[ '][a-z]+)*", latin)
        and not _PERFORMANCE_WORD.search(latin)
        and not session_metadata(latin, "", "")
        and not _LANGUAGE_EDITION.search(latin)
        and not extract_version_tags(latin, "")[1]
    )


def _localized(apple, video):
    artist = _literal(apple["artist"])
    labels = {_literal(apple["album"]), _literal(video["album"])}
    return (
        re.fullmatch(r"[a-z]{3,}", artist)
        and f"the {artist}" in labels
        and any(
            re.fullmatch(r"ザ・[一-鿿]{2,4}", label)
            and not re.search("[版盤集編録演奏]|再制|再発|別音源|新音源|原曲|新曲", label)
            for label in labels
        )
        and _repeated_title(apple["title"], video["title"])
    )


@dataclass(frozen=True)
class _Release:
    album: CachedAlbumTracklist
    tracks: list[AlbumTrackEntry]
    anchor: AlbumTrackEntry


def _release(item, ctx) -> _Release | None:
    """Reject a stale independent reference even when direct metadata wins in _resolve."""
    provider, key = item.get("provider"), item.get("catalog_id")
    if not provider_url(provider, key):
        return None
    album, fields, _ = _resolve(item, ctx)
    storefront = ctx.storefront if provider == "apple" else ""
    if (
        not album
        or not album.complete
        # These narrow patterns require a substantive, single-disc sequence.
        # Only YTM may omit its disc, assigning the position by album order.
        or album.track_count < 8
        or (album.provider, album.album_id, album.storefront)
        != (provider, fields.get("album_id"), storefront)
        or not valid_album_id(provider, album.album_id)
        or not isinstance(album.album_name, str)
        or not normalize_text(album.album_name)
        or (album.album_type and normalize_text(album.album_type) != "album")
    ):
        return None
    tracks = _ordered(album)
    ids = [t.catalog_id for t in tracks]
    if (
        not all(
            provider_url(provider, k) and "FEmusic_library_privately_owned_" not in k for k in ids
        )
        or len(set(ids)) != len(ids)
        or key not in ids
        or any(
            not isinstance(t.title, str)
            or not normalize_text(t.title)
            or not positive(t.duration_ms)
            or positive(t.track_number) != n
            or ((provider == "apple" or t.disc_number is not None) and positive(t.disc_number) != 1)
            or (t.isrc is not None and not normalize_isrc(t.isrc))
            for n, t in enumerate(tracks, 1)
        )
    ):
        return None
    anchor = tracks[ids.index(key)]
    if any(t is not anchor and _titles_match(t, anchor) for t in tracks):
        return None
    ref = ctx.refs.get((provider, key))
    if ref and (
        (ref.provider, ref.catalog_id, ref.storefront, ref.album_id)
        != (provider, key, storefront, album.album_id)
        or not _position_matches(vars(ref), album, anchor)
    ):
        return None
    return _Release(album, tracks, anchor)


def _position_matches(data, album, anchor):
    return (
        data.get("album_id", album.album_id) == album.album_id
        and (not data.get("album_type") or normalize_text(data["album_type"]) == "album")
        and all(
            data.get(k) is None or positive(data[k]) == number
            for k, number in (
                ("track_number", anchor.track_number),
                ("disc_number", 1),
                ("total_tracks", album.track_count),
                ("trackNumber", anchor.track_number),
                ("discNumber", 1),
                ("trackCount", album.track_count),
            )
        )
    )


def _public(data):
    return not (
        private(data)
        or data.get("source_type") not in (None, "catalog")
        or data.get("_identity_conflict")
        or any(data.get(k) is not None and data[k] is not True for k in ("playable", "isAvailable"))
        or data.get("rating_conflict")
        or data.get("removal_unverified")
        or data.get("isPrivate")
        or data.get("local_file_path")
        or data.get("resultType") not in (None, "song")
        or any(
            data.get(k) not in (None, "MUSIC_VIDEO_TYPE_ATV")
            for k in ("videoType", "musicVideoType")
        )
        or "FEmusic_library_privately_owned_" in str(data.get("artists"))
    )


def _recordings(items, release, extra_label, codes, ratings):
    """Check every observation before reducing an artist or title to a shared spelling."""
    album, anchor = release.album, release.anchor
    expected = items[0]
    labels = {normalize_text(album.album_name)}
    if extra_label:
        labels.add(extra_label)
    for item in items:
        if (
            item.get("provider") != album.provider
            or item.get("catalog_id") != anchor.catalog_id
            or not all(
                isinstance(item.get(k), str) and normalize_text(item[k])
                for k in ("title", "artist", "album")
            )
            or missing_artist(item["artist"])
            or normalize_text(item["artist"]) == "various artists"
            or not positive(item.get("duration_ms"))
        ):
            return False
        for data in (item, item.get("raw_metadata"), item.get("attributes")):
            if data is None:
                continue
            if (
                not isinstance(data, dict)
                or not _public(data)
                or not _position_matches(data, album, anchor)
                or data.get("provider", album.provider) != album.provider
                or data.get("catalog_id", anchor.catalog_id) != anchor.catalog_id
                or data.get("videoId", anchor.catalog_id) != anchor.catalog_id
                or any(
                    _literal(data[k]) != _literal(anchor.title)
                    for k in ("name", "title")
                    if k in data
                )
                or any(
                    _literal(data[k]) != _literal(expected["artist"])
                    for k in ("artist", "artistName")
                    if k in data
                )
                or any(
                    not isinstance(data[k], str)
                    or normalize_text(data[k]) not in labels
                    or not album_versions_compatible(data[k], album.album_name)
                    for k in ("album", "albumName")
                    if k in data
                )
            ):
                return False
            for k in ("duration_ms", "durationInMillis"):
                ms = data.get(k)
                if ms is not None and (
                    not positive(ms) or (ms - 1) // 1000 != (anchor.duration_ms - 1) // 1000
                ):
                    return False
            if data.get("isrc") is not None:
                codes.add(normalize_isrc(data["isrc"]))
            for k in ("explicit", "isExplicit"):
                if data.get(k) is not None:
                    if type(data[k]) is not bool:
                        return False
                    ratings.add(data[k])
            for k in ("content_rating", "contentRating"):
                if data.get(k) is not None:
                    rating = _literal(data[k])
                    if rating not in ("clean", "cleaned", "explicit"):
                        return False
                    ratings.add(rating == "explicit")
    return None not in codes and len(codes) <= 1 and len(ratings) <= 1


def individual_album_alignment(
    left: list[dict],
    right: list[dict],
    ctx: TracklistContext,
    canonical_isrc: str | None,
    *,
    cover_same: bool,
) -> bool:
    """Require one public recording on each of two fully aligned cached releases.

    The review caller has excluded contrary artwork, ownership and active slots.
    A false cover verdict here means unavailable or inconclusive artwork only.
    """
    if (
        not left
        or not right
        or type(cover_same) is not bool
        or not all(isinstance(t, dict) for t in (*left, *right))
    ):
        return False
    if left[0].get("provider") == "ytm":
        left, right = right, left
    apple, video = left[0], right[0]
    if (apple.get("provider"), video.get("provider")) != ("apple", "ytm"):
        return False
    a, b = _release(apple, ctx), _release(video, ctx)
    if not a or not b or a.album.track_count != b.album.track_count:
        return False
    if not album_versions_compatible(a.album.album_name, b.album.album_name):
        return False
    base = _soundtrack_base(normalize_text(a.album.album_name), normalize_text(b.album.album_name))
    codes = {
        normalize_isrc(c) for c in (canonical_isrc, a.anchor.isrc, b.anchor.isrc) if c is not None
    }
    ratings = set()
    if not _recordings(left, a, base, codes, ratings) or not _recordings(
        right, b, None, codes, ratings
    ):
        return False
    # The shared alignment checks every take, movement, slot, code and rounded
    # clock. Also retain packaging and remaster labels that normal Bind can ignore.
    positions = dict.fromkeys(codes, a.anchor.track_number)
    matches = 0
    for u, v in zip(a.tracks, b.tracks, strict=True):
        if (
            (u is not a.anchor and not _neighbor_titles(u.title, v.title))
            or not album_versions_compatible(u.title, v.title)
            or short_release(u.title) != short_release(v.title)
            or _LANGUAGE_EDITION.findall(u.title.casefold())
            != _LANGUAGE_EDITION.findall(v.title.casefold())
        ):
            return False
        # Sparse codes can still contradict one another at different positions.
        for slot in (u, v):
            code = normalize_isrc(slot.isrc)
            if code and positions.setdefault(code, slot.track_number) != slot.track_number:
                return False
        matches += _titles_match(u, v)
    same_artist = _literal(apple["artist"]) == _literal(video["artist"])
    same_title = _literal(apple["title"]) == _literal(video["title"])
    count = a.album.track_count
    if base and same_artist and same_title and count >= 10 and matches >= count - 1:
        return all(aligned_review_recording(left, t, ctx, canonical_isrc) for t in right)
    if not cover_same:
        return False
    if same_title and matches == count and _artist_prefix(apple, video):
        return all(
            aligned_review_recording(left, dict(t, artist=apple["artist"]), ctx, canonical_isrc)
            for t in right
        )
    if same_artist and matches / count >= 0.8 and _localized(apple, video):
        # Check original titles against their own slots before comparing the
        # bilingual title without its verified repetition. Never rewrite the cache.
        return all(
            _aligned(x, y, ctx, None, canonical_isrc, for_bind=True)
            for x, y in product(left, right)
        ) and compatible_tracks(
            left, [dict(t, title=apple["title"]) for t in right], canonical_isrc
        )
    return False
