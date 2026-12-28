"""Offline release evidence. Only the explicit audit warmer populates these caches."""

import json
import re
from dataclasses import asdict, dataclass, field
from itertools import combinations
from typing import Literal

from music_brain.ingest.album_context import album_fields, positive, valid_album_id
from music_brain.ingest.models import RemoteTrack
from music_brain.matching.normalize import (
    album_versions_compatible,
    extract_version_tags,
    movement_number,
    normalize_album,
    normalize_isrc,
    normalize_text,
)
from music_brain.matching.recording import recording_conflict, stored_recording


@dataclass(frozen=True)
class AlbumTrackEntry:
    disc_number: int | None
    track_number: int | None
    title: str
    norm_title: str
    duration_ms: int | None
    catalog_id: str | None = None
    isrc: str | None = None


@dataclass(frozen=True)
class CachedAlbumTracklist:
    provider: str
    album_id: str
    storefront: str
    album_name: str
    album_type: str | None
    track_count: int
    tracks: tuple[AlbumTrackEntry, ...]

    @property
    def complete(self):
        return positive(self.track_count) and len(self.tracks) == self.track_count


@dataclass(frozen=True)
class TrackAlbumRef:
    provider: str
    catalog_id: str
    storefront: str
    album_id: str | None
    disc_number: int | None
    track_number: int | None
    total_tracks: int | None
    album_type: str | None


@dataclass(frozen=True)
class TracklistComparison:
    verdict: Literal["same", "different", "unknown"]
    overlap: float | None
    left_count: int | None
    right_count: int | None
    reason: str


UNKNOWN = TracklistComparison("unknown", None, None, None, "missing_tracklist")


@dataclass
class TracklistContext:
    storefront: str = "us"
    refs: dict[tuple[str, str], TrackAlbumRef] = field(default_factory=dict)
    albums: dict[tuple[str, str], CachedAlbumTracklist] = field(default_factory=dict)


def apple_storefront(conn):
    row = conn.execute("SELECT storefront FROM provider_accounts WHERE provider='apple'").fetchone()
    value = str(row[0] or "").strip().lower() if row else ""
    return value if len(value) == 2 and value.isascii() and value.isalpha() else "us"


def binding(item):
    if isinstance(item, RemoteTrack):
        return item.model_dump()
    if isinstance(item, TrackAlbumRef):
        return asdict(item)
    return item


def private(item):
    raw = item.get("raw_metadata")
    raw_dict = raw if isinstance(raw, dict) else {}
    return (
        item.get("source_type") in ("upload", "local")
        or raw_dict.get("source_type") in ("upload", "local")
        or item.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or raw_dict.get("videoType") == "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        or "FEmusic_library_privately_owned_" in str(album_fields(item).get("album_id"))
    )


def load_cached_tracklist_context(conn, tracks=None) -> TracklistContext:
    """Two cache queries regardless of page size. Never mix Apple storefronts."""
    ctx = TracklistContext(apple_storefront(conn))
    keys = albums = None
    if tracks is not None:
        items = [binding(t) for t in tracks if t]
        keys = [(t.get("provider"), t.get("catalog_id")) for t in items]
        albums = [(t.get("provider"), album_fields(t).get("album_id")) for t in items]

    def rows(table, column, wanted):
        query = f"SELECT c.* FROM {table} c"
        params = ()
        if wanted is not None:
            query = (
                f"SELECT c.* FROM json_each(?) k CROSS JOIN {table} c "
                f"ON c.provider=k.value->>0 AND c.{column}=k.value->>1"
            )
            params = (
                json.dumps(
                    sorted({(p, i) for p, i in wanted if isinstance(p, str) and isinstance(i, str)})
                ),
            )
        return conn.execute(
            query
            + """ WHERE c.status='ok' AND
            ((c.provider != 'apple' AND c.storefront='') OR (c.provider='apple' AND c.storefront=?))
            ORDER BY c.storefront""",
            (*params, ctx.storefront),
        )

    for row in rows("track_album_refs", "catalog_id", keys):
        ref = TrackAlbumRef(*tuple(row)[:8])
        ctx.refs[ref.provider, ref.catalog_id] = ref
        if albums is not None:
            albums.append((ref.provider, ref.album_id))
    for row in rows("album_tracklists", "album_id", albums):
        try:
            entries = tuple(AlbumTrackEntry(**t) for t in json.loads(row["tracks_json"]))
        except (TypeError, ValueError):
            continue
        album = CachedAlbumTracklist(*tuple(row)[:6], entries)
        if album.complete and all(
            isinstance(t.title, str) and isinstance(t.norm_title, str) for t in entries
        ):
            ctx.albums[album.provider, album.album_id] = album
    return ctx


def _ordered(album):
    return [
        track
        for _, track in sorted(
            enumerate(album.tracks, 1),
            key=lambda it: (
                positive(it[1].disc_number) or 1,
                positive(it[1].track_number) or it[0],
            ),
        )
    ]


_PAREN_GROUP = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_BRACKET_SLOT_CREDIT = re.compile(
    r"[(\[]\s*(?:(?:feat(?:uring)?|ft)(?:\.|\b)|with\b)[^()\[\]]*[)\]]",
    re.I,
)
_BARE_SLOT_CREDIT = re.compile(
    r"(?<!\s)\s+(?:feat(?:uring)?|ft)(?:\.(?=\s|$)|(?=\s))[^()\[\]–—]*",
    re.I,
)
_DASH_SUFFIX = re.compile(r"(?<!\s)\s+-\s+.*$")
_SLOT_INST = re.compile(r"(?:[(\[]|\s-\s)\s*inst\.?\s*(?:[)\]]|$)", re.I)
_SLOT_PART = re.compile(
    r"\b(?:part|pt\.?|vol\.?|volume|chapter|act)\s*(\d+|[ivx]+)\b"
    r"|\bside\s*([ab12])\b",
    re.I,
)
_NON_LATIN = re.compile(r"[^\x00-\u024F\s\d\W]", re.UNICODE)
_LATIN = re.compile(r"[A-Za-z]")
_LEAD_TRACK_NUM = re.compile(r"^\s*\d{1,2}\.\s+")
_REMASTER_WORD = re.compile(r"\b(?:re-?master(?:ed|s)?|rudy\s+van\s+gelder)\b", re.I)


def _strip_slot_remaster_trail(title: str) -> str:
    """Strip compound remaster/RVG trailing suffixes unless they carry strict recording tags."""
    value = title.rstrip()
    for _ in range(2):
        if value.endswith((")", "]")):
            open_ch = "(" if value.endswith(")") else "["
            idx = value.rfind(open_ch)
            if idx > 0:
                segment = value[idx:]
                if _REMASTER_WORD.search(segment) and not (
                    extract_version_tags(segment, "")[1]
                    - {"remaster", "mono", "classical_movement"}
                ):
                    value = value[:idx].rstrip()
                    continue
        if " - " in value:
            head, tail = value.rsplit(" - ", 1)
            if (
                head.strip()
                and "(" not in tail
                and "[" not in tail
                and _REMASTER_WORD.search(tail)
                and not (
                    extract_version_tags(" - " + tail, "")[1]
                    - {"remaster", "mono", "classical_movement"}
                )
            ):
                value = head.rstrip()
                continue
        break
    return value


def _split_contiguous_bilingual(text: str) -> tuple[str, str] | None:
    """Split whitespace-separated contiguous non-Latin + Latin halves, preserving numbers."""
    tokens = text.split()
    if len(tokens) < 2:
        return None
    kinds: list[str] = []
    for tok in tokens:
        has_nl = bool(_NON_LATIN.search(tok))
        has_l = bool(_LATIN.search(tok))
        if has_nl and has_l:
            return None
        if has_nl:
            kinds.append("non_latin")
        elif has_l:
            kinds.append("latin")
        else:
            kinds.append("neutral")
    # Assign neutral tokens (e.g. digits) to their adjacent script half.
    resolved = list(kinds)
    for idx, kind in enumerate(resolved):
        if kind != "neutral":
            continue
        prev_k = next((resolved[j] for j in range(idx - 1, -1, -1) if resolved[j] != "neutral"), "")
        next_k = next(
            (resolved[j] for j in range(idx + 1, len(resolved)) if resolved[j] != "neutral"), ""
        )
        resolved[idx] = prev_k or next_k or "neutral"
    if "non_latin" not in resolved or "latin" not in resolved or "neutral" in resolved:
        return None
    transitions = [i for i in range(1, len(resolved)) if resolved[i] != resolved[i - 1]]
    if len(transitions) != 1:
        return None
    split_at = transitions[0]
    first = normalize_text(" ".join(tokens[:split_at]))
    second = normalize_text(" ".join(tokens[split_at:]))
    if not first or not second:
        return None
    return first, second


def _script_kind(text: str) -> str:
    has_non_latin = bool(_NON_LATIN.search(text))
    has_latin = bool(_LATIN.search(text))
    if has_non_latin and not has_latin:
        return "non_latin"
    if has_latin and not has_non_latin:
        return "latin"
    if has_non_latin and has_latin:
        return "mixed"
    return "other"


def _strip_slot_credits(title: str) -> str:
    value = _BRACKET_SLOT_CREDIT.sub(" ", title)
    value = _BRACKET_SLOT_CREDIT.sub(" ", value)
    # Preserve any " - Version" suffix while removing a trailing bare "feat. ..." clause.
    suffix = ""
    if m := _DASH_SUFFIX.search(value):
        suffix = m.group(0)
        value = value[: m.start()]
    value = _BARE_SLOT_CREDIT.sub(" ", value)
    return value + suffix


def _slot_version_tags(title: str) -> frozenset[str]:
    tags = set(extract_version_tags(title, "")[1] - {"remaster", "mono", "classical_movement"})
    if _SLOT_INST.search(title):
        tags.add("instrumental")
    return frozenset(tags)


def _slot_parts(title: str) -> tuple[str, ...]:
    return tuple((m.group(1) or m.group(2)).casefold() for m in _SLOT_PART.finditer(title))


def _slot_bilingual_parts(title: str, fallback: str = "") -> tuple[str, set[str], bool]:
    """Extract outer base title, bilingual/duplicate parenthetical aliases, and whether
    all stripped parentheticals were benign (duplicate of outer or different-script translation).
    """
    cleaned = _strip_slot_remaster_trail(_SLOT_INST.sub(" ", _strip_slot_credits(title)))
    cleaned = _LEAD_TRACK_NUM.sub("", cleaned)
    inners: list[str] = []

    def collect(match: re.Match[str]) -> str:
        inner = (match.group(1) or match.group(2) or "").strip()
        if inner:
            inners.append(inner)
        return " "

    outer = cleaned
    for _ in range(3):
        updated = _PAREN_GROUP.sub(collect, outer)
        if updated == outer:
            break
        outer = updated
    outer_base, _ = extract_version_tags(outer, "")
    norm_outer = normalize_text(outer_base) or normalize_text(extract_version_tags(cleaned, "")[0])
    if not norm_outer:
        norm_outer = fallback
    outer_script = _script_kind(outer_base)
    aliases: set[str] = set()
    # Space-separated bilingual titles like "새벽 Dawn".
    if outer_script == "mixed":
        if halves := _split_contiguous_bilingual(outer_base):
            for part in halves:
                min_len = 2 if _NON_LATIN.search(part) else 3
                if len(part) >= min_len:
                    aliases.add(part)
    benign_only = True
    for inner in inners:
        inner_clean = _SLOT_INST.sub(" ", _strip_slot_credits(inner))
        inner_base, inner_tags = extract_version_tags(f"({inner_clean})", "")
        norm_inner = normalize_text(inner_base)
        if inner_tags - {"remaster", "mono", "classical_movement"}:
            # Pure version-tag parens like "(Instrumental)" are checked by _slot_version_tags.
            if norm_inner:
                benign_only = False
            continue
        if not norm_inner:
            continue
        inner_script = _script_kind(inner_clean)
        is_duplicate = norm_inner == norm_outer or norm_inner in aliases
        is_translation = (
            outer_script in ("latin", "non_latin")
            and inner_script in ("latin", "non_latin")
            and outer_script != inner_script
        )
        if is_duplicate or is_translation:
            aliases.add(norm_inner)
        else:
            benign_only = False
    return norm_outer, aliases, benign_only


def _base(title):
    cleaned = _strip_slot_remaster_trail(_SLOT_INST.sub(" ", _strip_slot_credits(title)))
    cleaned = _LEAD_TRACK_NUM.sub("", cleaned)
    return normalize_text(extract_version_tags(cleaned, "")[0])


def _titles_match(a, b):
    if (
        movement_number(a.title) != movement_number(b.title)
        or _slot_version_tags(a.title) != _slot_version_tags(b.title)
        or _slot_parts(a.title) != _slot_parts(b.title)
    ):
        return False
    left_full = _base(a.title) or a.norm_title
    right_full = _base(b.title) or b.norm_title
    if left_full and left_full == right_full:
        return True
    left_outer, left_aliases, left_benign = _slot_bilingual_parts(a.title, a.norm_title)
    right_outer, right_aliases, right_benign = _slot_bilingual_parts(b.title, b.norm_title)
    if not left_outer or not right_outer or not (left_benign and right_benign):
        return False
    return (
        left_outer == right_outer
        or left_outer in right_aliases
        or right_outer in left_aliases
    )


def _matches(a, b):
    x, y = normalize_isrc(a.isrc), normalize_isrc(b.isrc)
    if x and y:
        return x == y
    return _titles_match(a, b) and (
        not positive(a.duration_ms)
        or not positive(b.duration_ms)
        or abs(a.duration_ms - b.duration_ms) <= 5000
    )


def _position(tracks, anchor):
    if not anchor:
        return None
    anchor = binding(anchor)
    fields = album_fields(anchor)
    catalog = anchor.get("catalog_id")
    raw_title = str(anchor.get("title") or "")
    title = _base(raw_title) or anchor.get("norm_title")
    anchor_tags = _slot_version_tags(raw_title) if raw_title else None
    anchor_move = movement_number(raw_title) if raw_title else None
    anchor_parts = _slot_parts(raw_title) if raw_title else None
    duration = positive(anchor.get("duration_ms"))
    number, disc = fields.get("track_number"), fields.get("disc_number")
    for test in (
        lambda t: catalog and catalog == t.catalog_id,
        lambda t: (
            title
            and duration
            and title == (_base(t.title) or t.norm_title)
            and (anchor_tags is None or anchor_tags == _slot_version_tags(t.title))
            and (anchor_move is None or anchor_move == movement_number(t.title))
            and (anchor_parts is None or anchor_parts == _slot_parts(t.title))
            and positive(t.duration_ms)
            and abs(t.duration_ms - duration) <= 5000
        ),
        lambda t: (
            number and number == t.track_number and (not disc or disc == (t.disc_number or 1))
        ),
    ):
        hits = [i for i, t in enumerate(tracks) if test(t)]
        if len(hits) == 1:
            return hits[0]
    return None


def compare_album_tracklists(
    left: CachedAlbumTracklist | None,
    right: CachedAlbumTracklist | None,
    left_anchor=None,
    right_anchor=None,
) -> TracklistComparison:
    if (
        not left
        or not right
        or not left.complete
        or not right.complete
        or any(private(binding(t)) for t in (left_anchor, right_anchor) if t)
        or any(private({"album_id": t.album_id}) for t in (left, right))
    ):
        return UNKNOWN
    n, m = left.track_count, right.track_count
    if n != m:
        return TracklistComparison("different", None, n, m, "track_count_mismatch")
    a, b = _ordered(left), _ordered(right)
    if n == 1:
        x, y = normalize_isrc(a[0].isrc), normalize_isrc(b[0].isrc)
        if x and y and x != y and a[0].title and b[0].title and not _titles_match(a[0], b[0]):
            return TracklistComparison("different", 0.0, 1, 1, "single_track_conflict")
        return TracklistComparison("unknown", None, 1, 1, "single_track_release")
    matches = [_matches(x, y) for x, y in zip(a, b, strict=True)]
    overlap = sum(matches) / n
    i, j = _position(a, left_anchor), _position(b, right_anchor)
    if i is not None and j is not None and i != j:
        return TracklistComparison("different", overlap, n, n, "track_position_mismatch")
    if overlap < 0.5:
        return TracklistComparison("different", overlap, n, n, "low_tracklist_overlap")
    if (left_anchor is not None and i is None) or (right_anchor is not None and j is None):
        return TracklistComparison("unknown", overlap, n, n, "unresolved_anchor")
    enough = all(matches) if n == 2 else sum(matches) >= n - 1 if n <= 5 else overlap >= 0.85
    if enough and all(matches[k] for k in (i, j) if k is not None):
        return TracklistComparison("same", overlap, n, n, "matching_tracklist")
    return TracklistComparison("unknown", overlap, n, n, "insufficient_overlap")


def _resolve(item, ctx):
    provider = item.get("provider")
    ref = ctx.refs.get((provider, item.get("catalog_id")))
    fields = album_fields(item)
    if fields.get("album_id") and not valid_album_id(provider, fields["album_id"]):
        fields.pop("album_id", None)
    if ref and (not fields.get("album_id") or fields["album_id"] == ref.album_id):
        fields = {**album_fields(asdict(ref)), **fields}
    album = ctx.albums.get((provider, fields.get("album_id")))
    total = album.track_count if album and album.complete else fields.get("total_tracks")
    return album, {**item, **fields}, total


def compare_track_album_context(left, right, ctx: TracklistContext) -> TracklistComparison:
    a, x, n = _resolve(binding(left), ctx)
    b, y, m = _resolve(binding(right), ctx)
    if private(x) or private(y):
        return UNKNOWN
    if a and b and a.complete and b.complete:
        return compare_album_tracklists(a, b, x, y)
    if n and m and n != m:
        return TracklistComparison("different", None, n, m, "track_count_mismatch")
    return TracklistComparison("unknown", None, n, m, "missing_tracklist")


def corroborated_ytm_tracklists(
    sources: list[dict], candidate: RemoteTrack, ctx: TracklistContext
) -> bool:
    """Require the actual catalog IDs at one unique slot on three complete releases.

    The normal comparison allows partial overlap and inferred positions. Neither
    is enough to resolve conflicting source codes. Check each cached anchor's
    code against its own binding, never across the two disagreeing providers.
    """
    releases = []
    anchors = []
    for item in [*sources, binding(candidate)]:
        album, anchor, _ = _resolve(item, ctx)
        fields = album_fields(item)
        ref = ctx.refs.get((item["provider"], item["catalog_id"]))
        if (
            not album or not album.complete or album.track_count < 3
            or private(item) or not valid_album_id(album.provider, album.album_id)
            or fields.get("album_id", album.album_id) != album.album_id
            or (ref and ref.album_id != album.album_id)
            or anchor.get("total_tracks", album.track_count) != album.track_count
            or any(
                normalize_text(t) == "compilation"
                for t in (album.album_type, anchor.get("album_type"), ref and ref.album_type)
            )
            or normalize_album(album.album_name) != normalize_album(candidate.album)
            or not album_versions_compatible(album.album_name, candidate.album)
        ):
            return False
        tracks = _ordered(album)
        ids = [t.catalog_id for t in tracks]
        if (
            not all(isinstance(t, str) and t.strip() for t in ids)
            or len(set(ids)) != len(ids) or item["catalog_id"] not in ids
        ):
            return False
        i = ids.index(item["catalog_id"])
        track = tracks[i]
        code = normalize_isrc(item.get("isrc"))
        # The direct binding wins in _resolve, so also check the independent
        # reference before relying on this slot to override a code conflict.
        if ref and (
            ref.track_number not in (None, i + 1)
            or ref.disc_number not in (None, 1)
            or ref.total_tracks not in (None, album.track_count)
        ):
            return False
        if (
            (track.isrc and (not code or normalize_isrc(track.isrc) != code))
            or (code and any(normalize_isrc(t.isrc) == code for t in tracks if t is not track))
            or anchor.get("track_number", i + 1) != i + 1
            or anchor.get("disc_number", 1) != 1
            or not positive(track.duration_ms)
            or not positive(item.get("duration_ms"))
            or abs(track.duration_ms - item["duration_ms"]) > 1000
            or normalize_text(track.title) != normalize_text(item.get("title"))
        ):
            return False
        titles = [normalize_text(_strip_slot_credits(t.title)) for t in tracks]
        if not all(titles) or titles.count(titles[i]) != 1 or len(set(titles)) < 3:
            return False
        anchors.append((i, titles))
        releases.append(tracks)
    if any(anchor != anchors[0] for anchor in anchors[1:]):
        return False
    for n, slot in enumerate(zip(*releases, strict=True), 1):
        if any((t.disc_number or 1) != 1 or (t.track_number or n) != n for t in slot):
            return False
        clocks = [positive(t.duration_ms) for t in slot]
        if not all(clocks) or max(clocks) - min(clocks) > 1500:
            return False
    return True


def compare_binding_tracklists(
    left_bindings, right_bindings, ctx: TracklistContext
) -> TracklistComparison:
    """One contradiction vetoes the whole canonical, including its aliases."""
    best = UNKNOWN
    right = list(right_bindings)
    for a in left_bindings:
        for b in right:
            result = compare_track_album_context(a, b, ctx)
            if result.verdict == "different":
                return result
            if result.verdict == "same" or (best == UNKNOWN and result != UNKNOWN):
                best = result
    return best


_UNICODE_DASH = re.compile(r"[\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]")
_UNICODE_APOSTROPHE = re.compile(r"[\u2018\u2019\u02BC]")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_ALBUM_RERECORD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bre-?record(?:ed|ing)s?\b", re.I), "rerecord"),
    (re.compile(r"\btaylor'?s\s+version\b", re.I), "taylors_version"),
    (re.compile(r"\bnew\s+recording\b", re.I), "new_recording"),
    (re.compile(r"\bstripped\b", re.I), "stripped"),
    (re.compile(r"\bconcert\s+(?:recording|version)\b", re.I), "concert_recording"),
    (re.compile(r"\blive\s+sessions?\b", re.I), "live_session"),
)


def _rerecord_signature(album: str) -> tuple[frozenset[str], tuple[str, ...]]:
    text = _UNICODE_APOSTROPHE.sub("'", _UNICODE_DASH.sub("-", album))
    tags = frozenset(tag for pattern, tag in _ALBUM_RERECORD_PATTERNS if pattern.search(text))
    years = tuple(_YEAR_RE.findall(text)) if tags else ()
    return tags, years


def album_recording_version_conflict(left: str, right: str) -> bool:
    """Catch recording-version qualifiers on albums while allowing packaging/remaster labels."""
    if not left or not right:
        return False
    left_tags = extract_version_tags(left, "")[1] - {"remaster", "mono", "classical_movement"}
    right_tags = extract_version_tags(right, "")[1] - {"remaster", "mono", "classical_movement"}
    if left_tags != right_tags or movement_number(left) != movement_number(right):
        return True
    return _rerecord_signature(left) != _rerecord_signature(right)


def _has_recording_identity(track: RemoteTrack) -> bool:
    return bool(
        normalize_isrc(track.isrc)
        or (normalize_text(track.title) and normalize_text(track.artist))
    )


def compatible_tracks(left_items, right_items, *canonical_codes):
    """Prove recording compatibility on both sides while ignoring packaging-only album labels."""
    left_pairs: list[tuple[RemoteTrack, str]] = []
    right_pairs: list[tuple[RemoteTrack, str]] = []
    codes = {normalize_isrc(code) for code in canonical_codes} - {None}
    for items, bucket in ((left_items, left_pairs), (right_items, right_pairs)):
        for item in items:
            data = binding(item)
            if private(data):
                return False
            t = stored_recording(data)
            if code := normalize_isrc(t.isrc):
                codes.add(code)
            album_name = t.album
            t.album = ""
            bucket.append((t, album_name))
    if len(codes) > 1:
        return False
    # Release evidence alone cannot identify which song on the album this is.
    if not any(_has_recording_identity(t) for t, _ in left_pairs) or not any(
        _has_recording_identity(t) for t, _ in right_pairs
    ):
        return False
    affirmed = False
    for a, _ in left_pairs:
        ai = normalize_isrc(a.isrc)
        at, aa = normalize_text(a.title), normalize_text(a.artist)
        for b, _ in right_pairs:
            bi = normalize_isrc(b.isrc)
            bt, ba = normalize_text(b.title), normalize_text(b.artist)
            if (ai and bi and ai == bi) or (at and bt and at == bt and aa and ba and aa == ba):
                affirmed = True
                break
        if affirmed:
            break
    if not affirmed:
        return False
    for (a, a_album), (b, b_album) in combinations([*left_pairs, *right_pairs], 2):
        if (
            positive(a.duration_ms)
            and positive(b.duration_ms)
            and abs(a.duration_ms - b.duration_ms) > 3000
        ):
            return False
        if recording_conflict(a, b, same_isrc=True):
            return False
        if album_recording_version_conflict(a_album, b_album):
            return False
        if a.title and b.title and normalize_text(a.title) != normalize_text(b.title):
            return False
        if a.artist and b.artist and normalize_text(a.artist) != normalize_text(b.artist):
            return False
    return True


def blocked_tracklist_tie(verdicts, covers, left_recordings, right_recordings, *canonical_codes):
    """Removing a vetoed release must not make a conflicting recording look unique."""
    if len(verdicts) < 2 or "same" not in verdicts:
        return False
    if "unknown" in verdicts:
        return True
    if verdicts.count("same") != 1:
        return False
    return covers[verdicts.index("same")] == "different" or not compatible_tracks(
        left_recordings, right_recordings, *canonical_codes
    )


def mixed_release_evidence(source, candidate, current, ctx):
    """Identify a third binding contradicting the displayed pair, never authorize a merge."""
    left, x, _ = _resolve(source, ctx)
    right, y, _ = _resolve(candidate, ctx)
    if (
        not left
        or not right
        or not left.complete
        or not right.complete
        or left.provider == right.provider
        or private(x)
        or private(y)
        or left.track_count < 3
        or left.track_count != right.track_count
    ):
        return None
    a, b = _ordered(left), _ordered(right)
    for item, tracks in ((x, a), (y, b)):
        if (
            not item.get("catalog_id")
            or sum(t.catalog_id == item["catalog_id"] for t in tracks) != 1
        ):
            return None
    position = _position(a, x)
    if position is None or position != _position(b, y):
        return None
    if len({t.duration_ms for t in a}) < 3:
        return None
    for u, v in zip(a, b, strict=True):
        first, second = positive(u.duration_ms), positive(v.duration_ms)
        if not first or not second:
            return None
        if left.provider == "ytm":
            second = (second + 999) // 1000 * 1000
        if right.provider == "ytm":
            first = (first + 999) // 1000 * 1000
        if abs(first - second) > (0 if "ytm" in (left.provider, right.provider) else 5):
            return None
    for item in current:
        if any(
            (item.get("provider"), item.get("catalog_id")) == (t["provider"], t["catalog_id"])
            for t in (x, y)
        ):
            continue
        _, _, count = _resolve(item, ctx)
        if count and count != len(a) and not private(item):
            return dict(
                track_count=len(a),
                position=position + 1,
                other_provider=item["provider"],
                other_count=count,
            )
    return None
