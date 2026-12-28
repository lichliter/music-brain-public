"""Rules that pick a service's release for a song a playlist still lacks there.

Pure decisions, with no requests and no database. Uploads and classical albums
are labelled differently everywhere, so the strongest evidence is a whole album
whose track lengths line up. A single song needs its title, artist and length.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache

from music_brain.matching.normalize import (
    extract_version_tags,
    normalize_album,
    normalize_isrc,
    normalize_text,
    versions_compatible,
)
from music_brain.matching.tracklist_similarity import (
    _NON_LATIN,
    AlbumTrackEntry,
    _slot_version_tags,
    _titles_match,
)

EQUAL_MS = 250  # the same audio
CLOSE_MS = 1500  # the same audio, cut slightly differently
NEAR_MS = 3000  # lengths that can still line up on one album
FAR_MS = 8000  # the same song on the same album, from another master or rip
# Two lengths this close to each other cannot tell two tracks apart.
MARGIN_MS = 600
# How much closer in length a track with none of the right words would have to be.
TITLE_MS = 2500
# One in a million that unrelated songs line up this well.
LOCKED = 6.0

_COMMON = frozenset(
    "a an and at by de del der die el et feat featuring ft la las le les los of on the und with y "
    "band big chamber choir chorus ensemble group octet orch orchestra orchester orchestre "
    "philharmonic philharmoniker philharmonia quartet quintet sextet singers sinfonia string "
    "symphony symphonic trio jazz music various artists dj mc original cast soundtrack".split()
)
_ROMAN = {
    "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8",
    "ix": "9", "x": "10", "xi": "11", "xii": "12",
}
# Labels of another version that the app's own version rules do not know.
_VERSION = frozenset("ver version mix mr".split())
# One title may name the key, the catalogue or the composer where the other does not.
_KEY = frozenset("no nr in op major minor flat sharp".split())
_COMPOSER = re.compile(r"^\s*(\w+):\s")
_LEAD_NUMBER = re.compile(r"^\s*\d{1,3}\s*[-.)]?\s+(?=\D)")


@dataclass(frozen=True)
class Song:
    """What one release, file or search result says about itself."""

    id: str
    title: str
    artist: str
    album: str
    ms: int | None
    isrc: str | None = None
    release: str = ""  # the album's id, where a service gives one


@dataclass(frozen=True)
class Pair:
    song: Song
    track: Song
    gap: int
    title: int  # 2 the same title, 1 mostly the same words, 0 neither
    clear: bool  # no other track fits this song as well


@dataclass
class Fit:
    """One album's tracks lined up with the songs that should be on it."""

    pairs: list[Pair] = field(default_factory=list)
    evidence: float = 0.0
    locked: bool = False


def _split(text: str) -> list[str]:
    return [_ROMAN.get(w, w) for w in normalize_text(text).split()]


@lru_cache(maxsize=30_000)
def words(text: str) -> frozenset[str]:
    return frozenset(_split(text))


@lru_cache(maxsize=30_000)
def _numbers(text: str) -> Counter[str]:
    return Counter(w for w in _split(text) if w.isdigit())


def names(artist: str) -> frozenset[str]:
    return frozenset(w for w in normalize_text(artist).split() if w not in _COMMON and len(w) > 1)


def same_people(left: str, right: str) -> bool:
    """Most of the shorter credit's distinctive names are on the other one.

    One shared word out of two is not enough: that would make two Johns the same artist.
    Where only one credit also gives a name in another script, leave that part out.
    """
    a, b = names(left), names(right)
    if not a or not b:
        return bool(normalize_text(left)) and normalize_text(left) == normalize_text(right)
    scripts = _scripts(a) & _scripts(b)
    size = min(sum(_latin(w) in scripts for w in side) for side in (a, b))
    return 2 * len(a & b) > size


def _latin(word: str) -> bool:
    return not _NON_LATIN.search(word)


def _scripts(words: frozenset[str]) -> set[bool]:
    """Whether there are words in Latin letters (True), in another script (False), or both."""
    return {_latin(w) for w in words}


def _entry(title: str) -> AlbumTrackEntry:
    return AlbumTrackEntry(None, None, title, normalize_text(title), None)


def _extra(title: str, only: frozenset[str]) -> frozenset[str]:
    """Words that only this title has, without a leading composer."""
    composer = _COMPOSER.match(title)
    return only - _COMMON - (words(composer[1]) if composer else frozenset())


def title_rank(left: str, right: str) -> int:
    if _titles_match(_entry(left), _entry(right)):
        return 2
    short_left, short_right = _LEAD_NUMBER.sub("", left), _LEAD_NUMBER.sub("", right)
    if (short_left, short_right) != (left, right) and _titles_match(
        _entry(short_left), _entry(short_right)
    ):
        return 2
    a, b = words(left), words(right)
    numbers, others = _numbers(left), _numbers(right)
    if not a or not b or not (numbers <= others or others <= numbers):
        return 0  # another movement or opus
    mine, theirs = _extra(left, a - b), _extra(right, b - a)
    if (
        (mine - _KEY and theirs - _KEY) or (mine & _KEY and theirs & _KEY)
        or (mine | theirs) & _VERSION
    ):
        return 0  # another piece of the same work, or another version of the song
    return int(3 * len(a & b) >= 2 * min(len(a), len(b)) and len(a & b) > 1)


def same_version(song: Song, track: Song) -> bool:
    """A live take, remix or instrumental never stands in for the plain song."""
    return _slot_version_tags(song.title) == _slot_version_tags(track.title)


def _same_live_take(song: Song, track: Song) -> bool:
    """Only one title says that this take is live, or where. All the rest is the same.

    An instrumental is as long as its song, so no other kind of version will do.
    """
    code = normalize_isrc(song.isrc)
    return bool(
        code and code == normalize_isrc(track.isrc)
        and song.ms and track.ms and abs(song.ms - track.ms) <= EQUAL_MS
        and like_album(song.album, track.album)
        and all(
            tag == "live" or tag.startswith("qualifier:live ")
            for tag in _slot_version_tags(song.title) ^ _slot_version_tags(track.title)
        )
    )


def same_edition_kind(song: Song, track: Song) -> bool:
    """Also compare what the album names say, such as a live or karaoke album."""
    return versions_compatible(
        extract_version_tags(song.title, song.album)[1] - {"classical_movement"},
        extract_version_tags(track.title, track.album)[1] - {"classical_movement"},
    )


def same_album(left: str, right: str) -> bool:
    a, b = normalize_album(left), normalize_album(right)
    return bool(a) and a == b


def like_album(left: str, right: str) -> bool:
    """The same album name apart from credits, brackets or a subtitle."""
    if same_album(left, right):
        return True
    a, b = words(left) - _COMMON, words(right) - _COMMON
    return bool(a and b) and 3 * len(a & b) >= 2 * min(len(a), len(b))


def _chance(gap: int, lengths: Sequence[int]) -> float:
    """How likely an unrelated song's length lands this close to one of these tracks."""
    reach = max(gap, 250)
    low, high = min(lengths) - 30_000, max(lengths) + 30_000
    covered, end = 0, low
    for ms in sorted(lengths):
        start = max(ms - reach, end)
        end = max(end, ms + reach)
        covered += max(0, end - start)
    return min(1.0, covered / max(high - low, 1))


def line_up(songs: Sequence[Song], tracks: Sequence[Song]) -> Fit:
    """Give each song one track. The best titles and closest lengths choose first."""
    left, right = [words(s.title) for s in songs], [words(t.title) for t in tracks]
    # A word every title has, such as the name of the work, tells tracks apart no better
    # than none at all.
    seen = Counter(w for group in right for w in group)
    worth = {w: math.log((len(tracks) + 1) / n) for w, n in seen.items()}
    options = []
    for i, song in enumerate(songs):
        for j, track in enumerate(tracks):
            if not song.ms or not track.ms:
                continue
            gap = abs(song.ms - track.ms)
            if gap > NEAR_MS or not same_version(song, track):
                continue
            rank = title_rank(song.title, track.title)
            known = sum(worth[w] for w in left[i] if w in worth)
            shared = sum(worth[w] for w in left[i] & right[j])
            alike = 1.0 if rank == 2 else shared / known if known > 0 else 0.0
            options.append((gap - TITLE_MS * alike, gap, rank, i, j))
    options.sort()
    chosen: dict[int, tuple[float, int, int, int]] = {}
    taken: set[int] = set()
    for cost, gap, rank, i, j in options:
        if i not in chosen and j not in taken:
            chosen[i] = (cost, gap, rank, j)
            taken.add(j)
    fit = Fit()
    lengths = [t.ms for t in tracks if t.ms]
    for i, (cost, gap, rank, j) in sorted(chosen.items()):
        # Another track with nearly the same length and as good a title could be
        # the right one instead. An equal title only competes with equal titles.
        clear = not any(
            o[3] == i and o[4] != j and o[0] - cost < MARGIN_MS and (o[2] == 2 or rank < 2)
            for o in options
        )
        fit.pairs.append(Pair(songs[i], tracks[j], gap, rank, clear))
        if gap <= CLOSE_MS:
            fit.evidence -= math.log10(_chance(gap, lengths))
            fit.evidence += rank  # an equal title is worth a hundred to one
    close = sum(p.gap <= CLOSE_MS for p in fit.pairs)
    fit.locked = fit.evidence >= LOCKED and close >= 3 and 5 * close >= 4 * len(songs)
    if 2 * sum(p.gap <= CLOSE_MS and p.title > 0 for p in fit.pairs) > close:
        # Where most titles agree, one that does not is another song of the same length,
        # because the album lacks the right one. An album in another language is kept.
        fit.pairs = [p for p in fit.pairs if p.title]
    return fit


def best_single(song: Song, tracks: Sequence[Song]) -> Song | None:
    """The one track that is certainly this song, whatever album it is on."""
    pairs = [
        Pair(song, track, abs(song.ms - track.ms), title_rank(song.title, track.title), True)
        for track in tracks
        if song.ms and track.ms and abs(song.ms - track.ms) <= FAR_MS
    ]
    good = [pair for pair in pairs if sure(pair, locked=False)]
    if not good:
        return None
    best = min(good, key=lambda p: (
        not same_album(song.album, p.track.album), p.gap // EQUAL_MS,
        normalize_text(song.album) != normalize_text(p.track.album), p.gap,
    ))
    # Two tracks of one album can share a title, and then the length must decide.
    rivals = [
        p for p in pairs
        if p.track.id != best.track.id and p.title >= best.title
        and p.track.release and p.track.release == best.track.release
    ]
    if rivals and (best.gap > NEAR_MS or any(p.gap - best.gap < MARGIN_MS for p in rivals)):
        return None
    return best.track


def sure(pair: Pair, *, locked: bool) -> bool:
    """Whether this is the same recording beyond reasonable doubt."""
    song, track = pair.song, pair.track
    if not pair.clear or not (same_version(song, track) or _same_live_take(song, track)):
        return False
    people = same_people(song.artist, track.artist)
    left, right = normalize_isrc(song.isrc), normalize_isrc(track.isrc)
    if left and left == right and (pair.title or people):
        return pair.gap <= NEAR_MS
    if locked and pair.gap <= CLOSE_MS:
        return True
    if not pair.title or not people:
        return False
    if pair.title == 2 and same_album(song.album, track.album):
        return pair.gap <= FAR_MS
    return pair.gap <= CLOSE_MS and same_edition_kind(song, track) and (
        pair.title == 2 or like_album(song.album, track.album)
    )


def same_song(left: Song, right: Song) -> bool:
    """For two songs that one playlist has on different services, where neither has both.

    That speaks for one song already. So an artist whose name the two write in different
    scripts does not count against it.
    """
    if not left.ms or not right.ms:
        return False
    gap = abs(left.ms - right.ms)
    if gap > FAR_MS:
        return False
    pair = Pair(left, right, gap, title_rank(left.title, right.title), True)
    a, b = names(left.artist), names(right.artist)
    return sure(pair, locked=False) or (
        pair.title == 2 and gap <= CLOSE_MS and same_edition_kind(left, right)
        and same_version(left, right) and bool(a and b) and not _scripts(a) & _scripts(b)
    )


def worth_asking(pair: Pair) -> bool:
    song, track = pair.song, pair.track
    people = same_people(song.artist, track.artist)
    if not same_version(song, track):
        return False
    if pair.title == 2:
        return pair.gap <= FAR_MS and (people or like_album(song.album, track.album))
    return pair.title == 1 and pair.gap <= CLOSE_MS and people
