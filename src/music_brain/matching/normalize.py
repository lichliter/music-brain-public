"""Strict text, ISRC, and version normalization for catalog matching."""

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

_TAKE_NUMBER = re.compile(r"\btake\s*(?:no\.?\s*|#\s*)?(\d+)\b", re.I)
_TAG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bradio\s*edits?\b", re.I), "radio_edit"),
    (re.compile(r"\bsped[ -]*up\b", re.I), "sped_up"),
    (re.compile(r"\bslowed(?:\s*down)?\b", re.I), "slowed"),
    (re.compile(r"\bre-?masters?(?:ed)?(?:\s+\d{4})?\b", re.I), "remaster"),
    (re.compile(r"\b(?:the )?rudy van gelder edition\b", re.I), "remaster"),
    (re.compile(r"\binstrumentals?\b", re.I), "instrumental"),
    (re.compile(r"\bnew\s+ver(?:sion)?\b", re.I), "new_version"),
    (re.compile(r"\bvocal\s+ver(?:sion)?\b", re.I), "vocal_version"),
    (re.compile(r"\b(?:alternate|alternative|alt\.?)\s+ver(?:sion)?\b", re.I), "alternate_version"),
    (re.compile(r"\bacoustic\b", re.I), "acoustic"),
    (re.compile(r"\bunplugged\b", re.I), "unplugged"),
    (
        re.compile(r"\borchestral(?=\s+(?:version|mix|arrangement|edit|rework)\b)", re.I),
        "orchestral",
    ),
    (re.compile(r"\bkaraoke\b", re.I), "karaoke"),
    (re.compile(r"\bextended(?:\s+(?:mix|version))?\b", re.I), "extended"),
    (re.compile(r"\blive\b(?:\s+(?:at|from|in|version|session))?\b", re.I), "live"),
    (re.compile(r"\b(?:remix(?:ed|es)?|rmx)\b", re.I), "remix"),
    (re.compile(r"\bdemos?\b", re.I), "demo"),
    (re.compile(r"\b(?:en vivo|ao vivo|en direct|in concert)\b|라이브", re.I), "live"),
    (re.compile(r"\ba[ -]?cap{1,2}ella\b", re.I), "a_cappella"),
    (re.compile(r"\breworks?\b", re.I), "rework"),
    (re.compile(r"\bvip mix\b", re.I), "vip_mix"),
    (re.compile(r"\bclub mix\b", re.I), "club_mix"),
    (re.compile(r"\bdub mix\b", re.I), "dub_mix"),
    (re.compile(r"\bcovers?\b", re.I), "cover"),
    (re.compile(r"\btribute\b", re.I), "tribute"),
    (re.compile(r"\bpiano (?:ver\.?|version)\b", re.I), "piano_version"),
    (re.compile(r"\bguitar (?:ver\.?|version)\b", re.I), "guitar_version"),
    (
        re.compile(r"\b(?:alternate|alternative|alt\.?)\s+(?:\d+\s+)?take\b", re.I),
        "alternate_take",
    ),
    (_TAKE_NUMBER, "alternate_take"),
    (re.compile(r"\bmono\b", re.I), "mono"),
)

_STRICT_TAGS = frozenset(tag for _, tag in _TAG_PATTERNS if tag not in {"remaster", "mono"}) | {
    "classical_movement"
}

_CLASSICAL = re.compile(
    r"\b(?:movement|opus|bwv|kv(?=\s*\d)|symphony|sonata|concerto|allegro|adagio|andante)\b"
    r"|\b(?:op|hob|kv?|mov|no)\.\s*(?=\w)"
    r"|\b(?:iv|ix|v?i{1,3}|v|x)\.(?=\s|$)"
    r"|[:–—-]\s*(?:iv|ix|v?i{1,3}|v|x)\b",
    re.I,
)
_ROMAN_NUMERAL = re.compile(r"^(?:x{0,2}(?:ix|iv|v?i{1,3}|v))$", re.I)
_MOVEMENT_PREFIX = re.compile(
    r"^(?P<work>.+?(?:[:–—-]|\s-\s))\s*(?P<roman>x{0,2}(?:ix|iv|v?i{1,3}|v))\.\s+(?P<subtitle>.+)$",
    re.I,
)


def strip_classical_movement_numeral_text(title: str | None) -> str | None:
    """Drop an inline Roman-numeral movement prefix (``Work: III. Name`` -> ``Work: Name``).

    Returns ``None`` unless the title has a work prefix, a Roman numeral with period,
    and a named subtitle containing at least one non-numeral word.
    """
    if not title:
        return None
    match = _MOVEMENT_PREFIX.fullmatch(title.strip())
    if not match:
        return None
    work = match.group("work").strip()
    subtitle = match.group("subtitle").strip()
    if len(normalize_text(work)) < 2:
        return None
    subtitle_words = [w for w in normalize_text(subtitle).split() if w]
    if not any(
        len(w) >= 2 and w.isalpha() and not _ROMAN_NUMERAL.fullmatch(w) for w in subtitle_words
    ):
        return None
    return f"{work} {subtitle}"


def strip_classical_movement_numeral(title: str | None) -> str | None:
    """Normalized form of ``strip_classical_movement_numeral_text``, or ``None``."""
    stripped = strip_classical_movement_numeral_text(title)
    return normalize_text(stripped) if stripped else None


_MOVEMENT_NUMBER = re.compile(
    r"(?:^|[:–—(\[]|\s-\s|\b(?:mov(?:ement)?|mvt)\.?\s+)\s*"
    r"(?P<number>\d{1,2}|x{0,2}(?:ix|iv|v?i{1,3}|v)|xx?)"
    r"(?=\.|\s*[\]):–—-]|\s*$|\s+(?:allegro|adagio|andante|presto|largo)\b)",
    re.I,
)


def movement_number(title: str) -> int | None:
    """Recognize an explicit movement, without interpreting a work or opus number."""
    match = _MOVEMENT_NUMBER.search(title)
    if not match:
        return None
    number = match["number"].lower()
    if number.isdecimal():
        return int(number)
    return sum({"i": 1, "v": 5, "x": 10}[ch] for ch in number) - (
        2 if number.endswith(("iv", "ix")) else 0
    )


_SEGMENT = re.compile(r"\s*[\(\[]([^()\[\]]+)[\)\]]")
_SPLIT_DASH = re.compile(r"\s+[\-\u2013\u2014]\s+")


_REMASTER = r"(?:(?:19|20)\d\d\s+)?(?:ojc\s+)?re-?master(?:ed|s)?(?:\s+\d{4})?"
_EDITION = (
    rf"(?:single|ep|deluxe(?: edition| version)?|expanded(?: edition)?|anniversary edition|"
    rf"bonus track version|(?:special|limited|legacy|apple music) edition|keepnews collection|"
    rf"{_REMASTER}|original jazz classics remasters|"
    rf"(?:the )?rudy van gelder edition(?: remastered)?)"
)
_BONUS_PACKAGING = r"(?:(?:with )?bonus tracks|bonus track (?:edition|version))"
_ALBUM_FEATURE = re.compile(r"[(\[]\s*(?:feat(?:uring)?|ft)(?:\.\s*|\s+)([^()\[\]]+)[)\]]", re.I)
_ALBUM_SUFFIX = re.compile(
    rf"(?:\s+-\s*{_EDITION}|\s*[–—]\s*{_EDITION}|"
    rf"\s*[(\[]\s*{_EDITION}(?:\s*/\s*{_EDITION})*\s*[)\]])\s*$",
    re.I,
)
_SHORT_RELEASE = re.compile(r"(?:\s+-\s*|[–—]\s*|[(\[])\s*(?:single|ep)\s*[)\]]?\s*$", re.I)
_BONUS_SUFFIX = re.compile(rf"\s*[(\[]\s*{_BONUS_PACKAGING}\s*[)\]]\s*$", re.I)
_REPERTOIRE = re.compile(
    r"\b(?:orchestra|orchestral|symphonic|philharmonic|quartet|quintet|trio|jazz|standards?|"
    r"classical|big band|concerto|sonata|symphony|chamber music)\b",
    re.I,
)
_SESSION = re.compile(
    r"\b(?:concert|sessions?|take|re-?record(?:ing|ed)|recital|rehearsal)\b", re.I
)


def standard_repertoire(*fields: str) -> bool:
    return any(_REPERTOIRE.search(value) for value in fields)


def short_release(album: str) -> bool:
    return bool(_SHORT_RELEASE.search(album))


def session_metadata(title: str, album: str, artist: str) -> bool:
    return standard_repertoire(title, album, artist) or bool(
        _SESSION.search(f"{title} {album} {artist}")
    )


def _album_comparison_text(album: str) -> str:
    # Keep mixed credits/subtitles intact, e.g. "(feat. X - Second Session)".
    value = _ALBUM_FEATURE.sub(lambda m: m[0] if _SPLIT_DASH.search(m[1]) else " ", album).strip()
    return _expand_album_numbers(value)


def _expand_album_numbers(value: str) -> str:
    value = re.sub(r"\bvol\.?\s*(\d+)\b", r"volume \1", value, flags=re.I)
    value = re.sub(r"\bpt\.?\s*(\d+)\b", r"part \1", value, flags=re.I)
    return re.sub(r"\bep\.?\s*(\d+)\b", r"episode \1", value, flags=re.I)


def _strip_suffixes(value: str, *suffixes: re.Pattern[str]) -> str:
    while True:
        stripped = value
        for suffix in suffixes:
            stripped = suffix.sub("", stripped).strip()
        if stripped == value:
            return value
        value = stripped


def recording_edition(album: str) -> str:
    """Keep deluxe, remaster and other edition labels for secondary title keys."""
    return normalize_text(
        _strip_suffixes(_album_comparison_text(album), _SHORT_RELEASE, _BONUS_SUFFIX)
    )


def _release_key(value: str) -> str:
    # Some jazz reissues put the volume and mastering credit inside one bracket.
    value = re.sub(rf"[(\[]([^()\[\]]+?)\s*[/,]\s*{_EDITION}[)\]]$", r" \1", value, flags=re.I)
    return normalize_text(value)


@lru_cache(maxsize=2048)
def credited_album_key(album: str) -> str:
    """Retain album credits and packaging used to disambiguate same-title releases."""
    value = _strip_suffixes(album, _ALBUM_SUFFIX)
    return _release_key(_expand_album_numbers(value))


@lru_cache(maxsize=2048)
def normalize_album(album: str | None) -> str:
    """Remove allowlisted packaging and featured credits from the comparison key."""
    value = _album_comparison_text(album or "")
    return _release_key(_strip_suffixes(value, _ALBUM_SUFFIX, _BONUS_SUFFIX))


def distinct_albums(left: str | None, right: str | None) -> bool:
    """Missing release metadata is inconclusive, as are packaging-only differences."""
    # Bare "EP" and " - EP" are equivalent when both providers display the label.
    if normalize_text(left) == normalize_text(right):
        return False
    a, b = normalize_album(left), normalize_album(right)
    return bool(
        a and b and a.removesuffix(" extended collection") != b.removesuffix(" extended collection")
    )


_ALBUM_SUBTITLE = re.compile(r"\s*(?:\(([^()]*)\)|\[([^\[\]]*)\])\s*$")
_ALBUM_EDITION = re.compile(rf"\b(?:{_EDITION}|{_BONUS_PACKAGING})\b", re.I)
_ALBUM_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_ALBUM_INSTALLMENT = re.compile(
    r"\b(?:volume|vol\.?|part|pt\.?|episode|ep\.?|disc|disk|cd|book|act|no\.?|"
    r"chapter|season|series|tape|set)\s*(?:\d+|[ivx]+)\b"
    r"|\bside\s*(?:[a-z]|\d+)\b",
    re.I,
)
_ALBUM_RELEASE_TYPE = re.compile(
    r"\b(?:soundtrack|ost|score|motion\s+picture|compilation|anthology|collection|"
    r"greatest\s+hits|best\s+of|essentials|complete|sampler|tribute|highlights|"
    r"selections|singles|classics?)\b",
    re.I,
)
_SUBTITLE_PROTECTED = re.compile(
    r"\d|\b(?:soundtrack|ost|score|motion\s+picture|compilation|anthology|"
    r"collection|greatest\s+hits|best\s+of|essentials|complete|sampler|tribute|highlights|"
    r"selections|singles|classics?|volume|vol\.?|part|pt\.?|episode|ep\.?|disc|disk|cd|book|"
    r"act|no\.?|chapter|season|series|side|tape|set|i{2,3}|iv|vi{1,3}|ix)\b",
    re.I,
)
_GENERIC_ALBUM_CORES = frozenset(
    {
        "greatest hits",
        "best of",
        "essentials",
        "anthology",
        "collection",
        "complete",
        "classics",
        "classic",
        "hits",
        "singles",
        "soundtrack",
        "ost",
        "score",
        "sampler",
        "tribute",
        "selections",
        "highlights",
        "gold",
        "ultimate",
        "originals",
    }
)


def album_versions_compatible(left: str, right: str) -> bool:
    # An ensemble prefix (e.g. Wind Symphony) is not a movement marker,
    # but explicit movement numerals (e.g. "(I. Allegro)" vs "(II. Andante)") are.
    def tags(album):
        versions = extract_version_tags(album, "")[1] - {"classical_movement"}
        editions = {m[0].casefold() for m in _ALBUM_EDITION.finditer(album)}
        return versions, editions - {"single", "ep"}, movement_number(album)

    return tags(left) == tags(right)


def _strip_safe_subtitles(album: str) -> str:
    value = _strip_suffixes(album, _SHORT_RELEASE)
    while match := _ALBUM_SUBTITLE.search(value):
        inner = (match.group(1) or match.group(2) or "").strip()
        if (
            not inner
            or _SUBTITLE_PROTECTED.search(inner)
            or _ALBUM_EDITION.search(inner)
            or extract_version_tags(inner, "")[1]
            or movement_number(inner) is not None
        ):
            break
        value = value[: match.start()].strip()
        value = _strip_suffixes(value, _SHORT_RELEASE)
    return value


def album_variant_compatible(left: str | None, right: str | None) -> bool:
    """Compare release names conservatively after independent cover confirmation."""
    if not left or not right or not album_versions_compatible(left, right):
        return False
    if not distinct_albums(left, right):
        return True
    if _ALBUM_YEAR.findall(left) != _ALBUM_YEAR.findall(right):
        return False
    if [m.casefold() for m in _ALBUM_INSTALLMENT.findall(normalize_album(left))] != [
        m.casefold() for m in _ALBUM_INSTALLMENT.findall(normalize_album(right))
    ]:
        return False
    if {m.casefold() for m in _ALBUM_RELEASE_TYPE.findall(left)} != {
        m.casefold() for m in _ALBUM_RELEASE_TYPE.findall(right)
    }:
        return False

    a_raw, b_raw = _strip_safe_subtitles(left), _strip_safe_subtitles(right)
    # Only drop a leading composer/ensemble prefix when exactly one side carries one.
    has_a = bool(re.match(r"^[^:]+:\s+", a_raw))
    has_b = bool(re.match(r"^[^:]+:\s+", b_raw))
    if has_a != has_b:
        if has_a:
            a_raw = re.sub(r"^[^:]+:\s+", "", a_raw, count=1)
        else:
            b_raw = re.sub(r"^[^:]+:\s+", "", b_raw, count=1)

    def core(value: str) -> str:
        return " ".join(word for word in normalize_album(value).split() if word != "and")

    a, b = core(a_raw), core(b_raw)
    if min(len(a), len(b)) < 3 or a in _GENERIC_ALBUM_CORES or b in _GENERIC_ALBUM_CORES:
        return False
    return a == b


_VOICED_KANA = re.compile(r"[ぁ-ヺ][\u3099\u309a]")
_NON_WORD = re.compile(r"[^\w\s]")
_WHITESPACE = re.compile(r"\s+")


def normalize_text(text: str | None) -> str:
    """NFKC, drop diacritics, lowercase, expand ``&``, and collapse punctuation."""
    if not text:
        return ""
    return _normalized_text(str(text))


@lru_cache(maxsize=8192)
def _normalized_text(text: str) -> str:
    value = text
    if not value.isascii():
        value = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", value))
        value = "".join(
            char for char in value if unicodedata.category(char) != "Mn" or char in "\u3099\u309a"
        )
        value = _VOICED_KANA.sub(lambda m: unicodedata.normalize("NFC", m[0]), value)
    value = value.lower().replace("&", " and ")
    value = _NON_WORD.sub(" ", value).replace("_", " ")
    return _WHITESPACE.sub(" ", value).strip()


_CREDIT = re.compile(
    r"^((?:feat(?:uring)?|ft)(?:\.\s*|\s+)|with\s+|prod\.?\s*(?:by\b)?\s+)(.+)$",
    re.I,
)
_ARTIST_SEPARATOR = re.compile(r"\s*,\s*|\s+&\s+")
_ALIAS = re.compile(r"([^()]+)\s*\(([^()]+)\)\s*")
_HANGUL = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")


# A script boundary must separate two complete phrases. In particular, digits,
# punctuation and nested subtitles cannot be dropped to manufacture a match.
_EAST = r"[가-힣ぁ-ヺ㐀-䶿一-鿿]"
_EAST_PHRASE = rf"{_EAST}+(?: +{_EAST}+)*"
_LATIN_PHRASE = r"[A-Za-zÀ-ÖØ-öø-ÿ]+(?:[ '’.-]+[A-Za-zÀ-ÖØ-öø-ÿ]+)*"
_TITLE_PAIR = re.compile(
    rf"({_EAST_PHRASE}) +({_LATIN_PHRASE})|({_LATIN_PHRASE}) +({_EAST_PHRASE})"
)
_LANGUAGE_EDITION = re.compile(
    r"\b(?:ver|version|edit|mix|edition|english|korean|japanese|chinese)\b", re.I
)


def title_aliases(title: str) -> frozenset[str]:
    value = unicodedata.normalize("NFKC", title).strip()
    aliases = {normalize_text(value)}
    pair = _ALIAS.fullmatch(value)
    if pair:
        parts = [p.strip() for p in pair.groups()]
    elif match := _TITLE_PAIR.fullmatch(value):
        parts = [p for p in match.groups() if p]
    elif value.casefold() == "ひたむき - hitamuki":
        # A dash usually introduces a version label. Only accept this verified pair.
        parts = ["ひたむき", "Hitamuki"]
    else:
        return frozenset(aliases)
    east = next((p for p in parts if re.fullmatch(_EAST_PHRASE, p)), "")
    latin = next((p for p in parts if re.fullmatch(_LATIN_PHRASE, p)), "")
    if (
        len(east.replace(" ", "")) >= 2
        and sum(c.isalpha() for c in latin) >= 3
        and not _LANGUAGE_EDITION.search(latin)
        and not any(
            word in east
            for word in (
                "버전",
                "한국어",
                "일본어",
                "영어",
                "리믹스",
                "라이브",
                "어쿠스틱",
                "인스트",
                "반주",
                "日本語",
                "中文版",
                "版",
                "リミックス",
                "ライブ",
                "インスト",
                "カラオケ",
                "アコースティック",
                "リマスター",
                "バージョン",
            )
        )
    ):
        aliases.update((normalize_text(latin), normalize_text(east)))
    return frozenset(aliases)


_AUDIO_SUFFIX = re.compile(r"\.(?:mp3|m4a|aac|flac|wav|ogg|opus|alac|aiff?|wma)$", re.I)
_TRACK_PREFIX = re.compile(r"^\d{1,3}\s*[-–—._]\s+")


def missing_artist(artist: str) -> bool:
    return artist.strip().casefold() in {"", "unknown artist", "unknown"}


def library_title_key(artist: str, title: str, album: str) -> str | None:
    """A narrow lookup key for catalog titles that retained a filename.

    Leave punctuation, track numbers, movement names and edition text intact.
    This key never changes the display title or a public catalog search term.
    """
    if album.strip() or (not missing_artist(artist) and not _TRACK_PREFIX.match(title.strip())):
        return None
    literal = " ".join(unicodedata.normalize("NFC", title).casefold().split())
    # Only the track-number separator may change typography across exports.
    literal = re.sub(r"^(\d{1,3})\s*[-–—] ", r"\1 - ", literal)
    stem = _AUDIO_SUFFIX.sub("", literal)
    if not stem or _AUDIO_SUFFIX.search(stem) or "/" in stem or "\\" in stem:
        return None
    name = _TRACK_PREFIX.sub("", stem)
    # A long ordinary song title is still weak evidence without a credit.
    # Some exported files instead share a literal timestamp in both titles.
    if name == stem and not artist_title("", stem)[0] and not re.search(r"_\d{10,13}$", stem):
        return None
    if sum(c.isalpha() for c in name) < 6 or re.fullmatch(
        r"(?:track|audio|untitled|unknown|interlude|intro|outro|recording|song)(?:\W*\d+)?", name
    ):
        return None
    return "filename:" + stem


def has_audio_suffix(title: str) -> bool:
    return bool(_AUDIO_SUFFIX.search(title.strip()))


def uncredited_filename(artist: str, title: str) -> bool:
    return missing_artist(artist) and bool(
        has_audio_suffix(title) or _TRACK_PREFIX.match(title.strip())
    )


def artist_title(artist: str, title: str) -> tuple[str, str]:
    """Recover a missing credit only at the first space-delimited dash."""
    if not artist.strip():
        parts = _SPLIT_DASH.split(title.strip(), maxsplit=1)
        if len(parts) == 2 and all(any(c.isalpha() for c in p) for p in parts):
            return parts[0], parts[1]
    return artist, title


_INITIAL = "g kk n d tt r m b pp s ss _ j jj ch k t p h".split()
_VOWEL = "a ae ya yae eo e yeo ye o wa wae oe yo u wo we wi yu eu ui i".split()
_FINAL = "_ k k k n n n t l k m p l l p l m p p t t ng t t k t p t".split()


# Simple final consonants that link to the following vowel as an onset.
_LIAISON = {
    1: "g",
    2: "kk",
    4: "n",
    7: "d",
    8: "r",
    16: "m",
    17: "b",
    19: "s",
    20: "ss",
    22: "j",
    23: "ch",
    24: "k",
    25: "t",
    26: "p",
}


def hangul_romanizations(title: str) -> frozenset[str]:
    """Conservative syllable spellings for comparison to an explicit Latin title."""
    value = unicodedata.normalize("NFC", title).strip()
    if not re.fullmatch(r"[가-힣]+(?: +[가-힣]+)*", value) or len(value.replace(" ", "")) < 2:
        return frozenset()
    roman = []
    onset = None
    for i, char in enumerate(value):
        if char == " ":
            roman.append(char)
            continue
        syllable = ord(char) - 0xAC00
        initial, rest = divmod(syllable, 21 * 28)
        vowel, final = divmod(rest, 28)
        first = _INITIAL[initial].strip("_") if onset is None else onset
        last = _FINAL[final].strip("_")
        onset = None
        if final and i + 1 < len(value) and value[i + 1] != " ":
            following, rest = divmod(ord(value[i + 1]) - 0xAC00, 21 * 28)
            if following == 11 and final in _LIAISON:  # vowel-initial next syllable
                last, onset = "", _LIAISON[final]
                if rest // 28 == 20 and final in {7, 25}:  # ㄷ/ㅌ + 이
                    onset = "j" if final == 7 else "ch"
            elif (last, _INITIAL[following]) in {("n", "r"), ("l", "n"), ("l", "r")}:
                last, onset = "l", "l"
            elif following in {2, 6}:  # nasalization before ㄴ or ㅁ
                last = {"k": "ng", "t": "n", "p": "m"}.get(last, last)
        roman.append(first + _VOWEL[vowel] + last)
    keys = {"".join(roman)}
    # A loanword's established spelling can differ from literal romanization.
    # Keep these explicit instead of weakening consonant or vowel comparisons.
    if value == "유레카":
        keys.add("eureka")
    return frozenset(k for k in keys if len(k.replace(" ", "")) >= 4)


def localized_artist_pair(a: str, b: str) -> bool:
    # Verified alternate stage names whose English spelling is not romanization.
    if a == b:
        return False
    if {a.casefold(), b.casefold()} == {"걸스데이", "girl's day"}:
        return True
    # Preserve the word boundaries explicitly marked by both display spellings.
    spaced, camel = (a, b) if " " in a else (b, a)
    return (
        " " in spaced
        and " " not in camel
        and spaced.casefold() == re.sub(r"(?<=[a-z])(?=[A-Z])", " ", camel).casefold()
    )


def bilingual_names(text: str) -> frozenset[str]:
    """Use only explicit Hangul/Latin alternatives, without inferring transliterations."""
    alias = _ALIAS.fullmatch(text.strip())
    if (
        alias
        and any(_HANGUL.search(v) for v in alias.groups())
        and any(re.fullmatch(r"[a-zA-Z][a-zA-Z .’'′0-9-]*", v.strip()) for v in alias.groups())
    ):
        return frozenset(normalize_text(v) for v in alias.groups())
    return frozenset([normalize_text(text)])


@lru_cache(maxsize=2048)
def _names(text: str) -> tuple[frozenset[str], ...]:
    names = map(bilingual_names, _ARTIST_SEPARATOR.split(text))
    return tuple(name for name in names if all(name))


def album_guests(album: str) -> frozenset[frozenset[str]]:
    """Retain explicit album credits as evidence when both releases supply them."""
    return frozenset(
        name
        for m in _ALBUM_FEATURE.finditer(album)
        if not _SPLIT_DASH.search(m[1])
        for name in _names(m[1])
    )


def repeated_surname_album(left: str, right: str, artists: list[str]) -> bool:
    """Manual review only. Recognize 'Reed: Alfred Reed …' with the same listed artists."""
    if ":" in left:
        left, right = right, left
    match = re.fullmatch(r"([^\W\d_]{3,}):\s+([^:]+)", right.strip())
    if not match or ":" in left or len(artists) < 2:
        return False
    surname, body = match.groups()
    surname = normalize_text(surname)
    # Keep every edition, performance, year, installment and featured credit.
    album = normalize_text(_expand_album_numbers(left))
    if album != normalize_text(_expand_album_numbers(body)) or not album_versions_compatible(
        left, right
    ):
        return False

    def listed(artist):
        return sorted(normalize_text(name) for name in _ARTIST_SEPARATOR.split(artist))

    names = listed(artists[0])
    if (
        len(names) < 2 or len(names) != len(set(names))
        or any(missing_artist(name) for name in names)
        or any(listed(other) != names for other in artists[1:])
    ):
        return False
    matches = [name for name in names if name.split()[-1] == surname]
    if len(matches) != 1:
        return False
    full_name = matches[0]
    return (
        " " in full_name
        and not full_name.startswith("the ")
        and not standard_repertoire(full_name)
        and not extract_version_tags(surname, "")[1]
        and album.startswith(full_name + " ")
    )


@dataclass(frozen=True)
class Credits:
    listed: tuple[frozenset[str], ...]
    guests: tuple[frozenset[str], ...]
    producers: tuple[frozenset[str], ...]

    @property
    def performers(self) -> tuple[frozenset[str], ...]:
        return self.listed + self.guests


def split_credits(artist: str, title: str) -> tuple[str, Credits]:
    guests = []
    producers = []

    def replace(segment: re.Match[str]) -> str:
        credit = _CREDIT.fullmatch(segment[1].strip())
        if not credit or _SPLIT_DASH.search(credit[2]):
            return segment[0]
        target = producers if credit[1].lower().startswith("prod") else guests
        target.extend(_names(credit[2]))
        return " "

    core = _SEGMENT.sub(replace, title).strip()
    # Remove a verified duplicate before interpreting names like DPR LIVE as tags.
    return repeated_credit_title(title) or core, Credits(
        _names(artist), tuple(guests), tuple(producers)
    )


@lru_cache(maxsize=2048)
def repeated_credit_title(title: str) -> str | None:
    """Recover a title only when the export repeats the same featured credit."""
    if not title.endswith((")", "]")):
        return None
    features = list(_ALBUM_FEATURE.finditer(title))
    if not features:
        return None
    last = features[-1]
    suffix = title[last.end() :]
    if suffix and (suffix != ")" or len(features) != 2):
        return None
    if _SPLIT_DASH.search(last[1]) or not _names(last[1]):
        return None
    if len(features) == 2:
        # "Song (feat. X) (Song (feat. X)" or "Song (feat. X) Song (feat. X)"
        first = features[0]
        original = title[: first.start()].strip()
        repeat = title[first.end() : last.start()].strip()
        if (
            (not suffix or repeat.startswith("("))
            and original.casefold() == repeat.removeprefix("(").strip().casefold()
            and not _SPLIT_DASH.search(first[1])
            and _names(first[1]) == _names(last[1])
        ):
            return original
    elif len(features) == 1:
        # "Song ft. X (feat. X)" keeps the bracketed credit in split_credits.
        bare = re.fullmatch(r"(.+?)\s+(?:ft|feat)\.?\s+([^()\[\]]+)", title[: last.start()], re.I)
        if bare and _names(bare[2]) == _names(last[1]):
            return bare[1]
    return None


def catalog_search_terms(artist: str, title: str) -> list[str]:
    """Search the primary credit and core title, retaining explicit title alternatives."""
    if uncredited_filename(artist, title):
        # A filename or uncredited track number is local evidence only. The
        # resolver can still use an independently supplied ISRC.
        return []
    artist, title = artist_title(artist, title)
    primary = _ARTIST_SEPARATOR.split(artist, maxsplit=1)[0].strip()
    core, _ = split_credits(artist, title)
    core = " ".join(core.split())
    if not core:
        return []
    aliases = sorted(title_aliases(core) - {normalize_text(core)})
    titles = [core, *(unicodedata.normalize("NFC", alias) for alias in aliases)]
    movement_stripped = strip_classical_movement_numeral_text(core)
    if movement_stripped and normalize_text(movement_stripped) not in {
        normalize_text(item) for item in titles
    }:
        titles.append(movement_stripped)
    return [" ".join(filter(None, (primary, name))) for name in titles]


def ytm_expanded_term(
    primary: str, artist: str, title: str, album: str, *, allow_album_only: bool
) -> str | None:
    """Restore performers dropped from the primary search, keeping their display spelling."""
    artist, title = artist_title(artist, title)
    lead, *others = _ARTIST_SEPARATOR.split(artist)
    for segment in _SEGMENT.finditer(title):
        credit = _CREDIT.fullmatch(segment[1].strip())
        if not credit or _SPLIT_DASH.search(credit[2]) or credit[1].lower().startswith("prod"):
            continue
        others.extend(_ARTIST_SEPARATOR.split(credit[2]))
    seen = {normalize_text(lead)}
    parts = [primary]
    for name in others:
        key = normalize_text(name)
        if key and key not in seen:
            seen.add(key)
            parts.append(name)
    if len(parts) == 1 and not allow_album_only:
        return None
    if normalize_text(album):
        parts.append(album)
    return " ".join(" ".join(parts).split()) if len(parts) > 1 else None


def _contains(names: tuple[frozenset[str], ...], wanted: tuple[frozenset[str], ...]) -> bool:
    return all(any(name & other for other in names) for name in wanted)


# Only verified collaborator spellings. Removing every space also equates
# unrelated names ("Art Is An" / "Artisan"), even for longer tokens.
_COLLABORATOR_SPELLINGS = {
    "shin yong jae": "shin yongjae",
    "no el": "noel",
    "g soul": "gsoul",
    "lee hi": "leehi",
}


def _collaborator_keys(credits: Credits) -> set[frozenset[str]] | None:
    names = set(credits.listed[1:] + credits.guests)
    keys = {frozenset(_COLLABORATOR_SPELLINGS.get(n, n) for n in name) for name in names}
    # Two separately credited names must never become one guest.
    return keys if len(keys) == len(names) else None


def artist_relation(a: Credits, b: Credits, *, same_listing: bool = False) -> str:
    # Commas and ampersands can also be part of one stage name.
    if (
        same_listing
        and a.listed
        and b.listed
        and set(a.guests) == set(b.guests)
        and (not a.producers or not b.producers or set(a.producers) == set(b.producers))
    ):
        return "exact"
    if not a.listed or not b.listed:
        return "different"
    same_lead = bool(a.listed[0] & b.listed[0])
    reordered_co_artists = (
        not same_lead
        and len(a.listed) >= 2
        and len(a.listed) == len(b.listed)
        and _contains(b.listed, a.listed)
        and _contains(a.listed, b.listed)
    )
    if not same_lead and not reordered_co_artists:
        return "different"
    if a.producers and b.producers and set(a.producers) != set(b.producers):
        return "conflict"
    left, right = a.performers, b.performers
    left_in_right, right_in_left = _contains(right, left), _contains(left, right)
    if left_in_right and right_in_left:
        return "exact"
    if a.producers == b.producers:
        keys = _collaborator_keys(a)
        if keys and keys == _collaborator_keys(b):
            # A four-letter alias needs a second, independently matching guest.
            shared = set(a.listed[1:] + a.guests) & set(b.listed[1:] + b.guests)
            if frozenset({"noel"}) not in keys or shared - {
                frozenset({"noel"}),
                frozenset({"no el"}),
            }:
                return "spelling"
    if not (_contains(right, a.guests) and _contains(left, b.guests)):
        return "conflict"
    smaller = left if left_in_right else right
    if (left_in_right or right_in_left) and len(set(smaller)) >= 2:
        return "subset"
    return "different"


# Known alternate lead spellings. Do not drop arbitrary spaces,
# articles, Hangul text or secondary performers from a credit.
_LEAD_SPELLINGS = {
    "chung ha": "chungha",
    "hwa sa": "hwasa",
    "su ran": "suran",
    normalize_text("박재범 Jay Park"): "jay park",
    normalize_text("그레이 GRAY"): "gray",
    normalize_text("offonoff (오프온오프) offonoff"): "offonoff",
    normalize_text("1THE9(원더나인)"): "1the9",
    "the miles davis quintet": "miles davis quintet",
    "the eddie higgins trio": "eddie higgins trio",
}


def alternate_lead_spelling(a: Credits, b: Credits) -> bool:
    if not a.listed or not b.listed or a.listed[0] & b.listed[0]:
        return False
    if not any(
        _LEAD_SPELLINGS.get(name) in other.listed[0]
        for credit, other in ((a, b), (b, a))
        for name in credit.listed[0]
    ):
        return False
    # The spelling is the only allowed discrepancy. Keep all guest credits.
    left = set(a.listed[1:] + a.guests)
    return left == set(b.listed[1:] + b.guests) and a.producers == b.producers


def normalize_isrc(isrc: str | None) -> str | None:
    if not isinstance(isrc, str):
        return None
    compact = re.sub(r"[\s\-]", "", isrc).upper()
    if re.fullmatch(r"[A-Z0-9]{12}", compact):
        return compact
    return None


@lru_cache(maxsize=8192)
def extract_version_tags(title: str | None, album: str | None) -> tuple[str, frozenset[str]]:
    """Return the title without edition qualifiers, plus the detected tags.

    Classical movement markers stay in the title so two movements of the same
    work do not collapse to one base string. They still set ``classical_movement``.
    """
    tags: set[str] = set()
    for source in (title or "", album or ""):
        if _CLASSICAL.search(source):
            tags.add("classical_movement")
    tags.update(_tags_in(album or ""))
    base, title_tags = _strip_qualifiers(title or "")
    title_tags.update(_tags_in(base))
    tags.update(title_tags)
    # Both tracks can be on an album labelled "Vocal Version". That label
    # must not mask a version or take specified on just one song.
    for tag in title_tags & {"new_version", "vocal_version", "alternate_version", "alternate_take"}:
        tags.add(f"qualifier:title {tag}")
    if "alternate_take" in tags:
        # A medley can list several takes. Matching just the first number
        # loses the distinction between "Take 1 / Take 2" and "Take 1 / Take 3".
        tags.update(f"qualifier:take {take[1]}" for take in _TAKE_NUMBER.finditer(base))
        tags.update(
            f"qualifier:album take {take[1]}" for take in _TAKE_NUMBER.finditer(album or "")
        )
    return base, frozenset(tags)


def versions_compatible(tags_a: frozenset[str], tags_b: frozenset[str]) -> bool:
    """Strict tags must be equal. Remaster and mono are not strict tags."""
    differences = tags_a ^ tags_b
    return not (differences & _STRICT_TAGS or any(t.startswith("qualifier:") for t in differences))


def versions_differ(
    title_a: str | None, album_a: str | None, title_b: str | None, album_b: str | None
) -> bool:
    """Whether one title names a version, like Live, that the other song never mentions.

    An album can carry the label for its songs. Two different take numbers differ too.
    """
    def labels(text: str | None) -> set[str]:
        return _tags_in(text or "") & _STRICT_TAGS

    named_a, named_b = labels(title_a), labels(title_b)
    if named_a - named_b - labels(album_b) or named_b - named_a - labels(album_a):
        return True
    takes_a, takes_b = (set(_TAKE_NUMBER.findall(t or "")) for t in (title_a, title_b))
    return bool(takes_a and takes_b and not takes_a & takes_b)


def _strip_qualifiers(title: str) -> tuple[str, set[str]]:
    tags: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        if _CLASSICAL.search(match[1]):
            return match[0]
        if match[1].strip().casefold() == "orchestral":
            tags.add("orchestral")
            return " "
        found = _qualifier_tags(match[1])
        if not found:
            return match.group(0)
        tags.update(found)
        return " "

    stripped = _SEGMENT.sub(replace, title)
    parts = _SPLIT_DASH.split(stripped, maxsplit=1)
    if len(parts) == 2 and not _CLASSICAL.search(parts[1]) and _mostly_qualifier(parts[1]):
        tags.update(_qualifier_tags(parts[1]))
        stripped = parts[0]
    cleaned = re.sub(r"\s+", " ", stripped).strip(" -")
    return cleaned, tags


def _tags_in(text: str) -> set[str]:
    found: set[str] = set()
    for pattern, tag in _TAG_PATTERNS:
        if pattern.search(text):
            found.add(tag)
    return found


def _qualifier_tags(text: str) -> set[str]:
    """Retain which named remix, venue, take, etc. a title specified."""
    found = _tags_in(text)
    if found:
        detail = text
        for pattern, _ in _TAG_PATTERNS:
            detail = pattern.sub(" ", detail)
        if "remaster" in found:
            detail = re.sub(r"\b(?:19|20)\d{2}\b", " ", detail)
        detail = re.sub(r"\b(?:version|ver)\b", " ", detail, flags=re.I)
        if "remaster" in found:
            detail = re.sub(
                r"(?:the )?rudy van gelder edition|\b(?:digital|ojc|rvg)\b", " ", detail, flags=re.I
            )
        detail = normalize_text(detail)
        if "live" in found and detail:
            # Keep the venue and year; both distinguish live recordings.
            detail = normalize_text(text)
        if found == {"mono"} and detail == "audio":
            detail = ""
        if found == {"remaster"} and re.fullmatch(r"\d+ bit mastering", detail):
            detail = ""
        if "alternate_take" in found:
            # A standalone take number is the same inside brackets or in the title.
            # Preserve the entire qualifier for named takes and medleys.
            take = _TAKE_NUMBER.fullmatch(text.strip())
            detail = f"take {take[1]}" if take else normalize_text(text)
        if detail:
            found.add("qualifier:" + detail)
    return found


def _mostly_qualifier(text: str) -> bool:
    found = _tags_in(text)
    if not found:
        return False
    # A credited remix or a named venue can be much longer than a label.
    if re.search(r"\b(?:remix|rmx)$|^live (?:at|from|in)\b", text.strip(), re.I):
        return True
    remainder = text
    for pattern, _tag in _TAG_PATTERNS:
        remainder = pattern.sub(" ", remainder)
    remainder = re.sub(r"\b(?:19|20)\d{2}\b", " ", remainder)
    remainder = re.sub(r"[^\w\s]", " ", remainder)
    remainder = re.sub(r"\s+", " ", remainder).strip()
    return len(remainder) <= 12
