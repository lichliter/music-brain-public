"""Offline, additive inventory of an independently verified private YTM shelf.

The caller owns acquisition, completeness checks, independent Apple purchase /
match evidence, backup, job exclusion and transaction. Shelf presence is never
evidence of a Like, a playlist occurrence, or permission to publish a recording.
"""

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import astuple, dataclass
from typing import Literal

from music_brain.ingest.artwork import valid_apple_id
from music_brain.ingest.models import RemoteTrack, valid_library_song_id
from music_brain.ingest.snapshots import _catalog_hash
from music_brain.matching.matcher import _observation, _public_track, _track_id, title_features
from music_brain.matching.normalize import has_audio_suffix, missing_artist, normalize_isrc
from music_brain.matching.uploads import APPLE_UPLOAD_STATUSES, YTM_UPLOAD_INVENTORY_ORIGIN

_PRIVATE = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
_LABELS = ("artist", "title", "album")
_Action = Literal["create", "bind_apple", "mark_private", "existing", "hold"]


@dataclass(frozen=True, slots=True)
class Upload:
    video: str
    title: str
    artist: str = ""
    album: str = ""
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    video: str
    action: _Action
    canonical_id: str | None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    digest: str
    counts: dict[str, int]
    decisions: tuple[Decision, ...]


def _safe(value):
    return type(value) is str and not any(unicodedata.category(c) in ("Cc", "Cs") for c in value)


def _identifier(value):
    return _safe(value) and bool(value) and value == value.strip()


def _clock(value):
    return type(value) is int and 0 < value < 2**63


def _inputs(rows, apple_owners):
    uploads = {}
    for row in rows:
        if (
            type(row) is not Upload
            or type(row.video) is not str
            or not re.fullmatch("[a-zA-Z0-9_-]{11}", row.video)
            or not all(_safe(getattr(row, k)) for k in _LABELS)
            or not row.title.strip()
            or row.duration_ms is not None
            and not _clock(row.duration_ms)
        ):
            raise ValueError("Expected a valid upload video and typed metadata")
        if row.video in uploads:
            raise ValueError("Duplicate upload video")
        uploads[row.video] = row
    if apple_owners is None:
        apple_owners = {}
    if not isinstance(apple_owners, Mapping) or any(
        type(key) is not str or key not in uploads or not _identifier(cid)
        for key, cid in apple_owners.items()
    ):
        raise ValueError("Expected explicit video to Apple owner selections for this inventory")
    return dict(sorted(uploads.items())), dict(apple_owners)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous metadata")
    return result


def _invalid_number(_):
    raise ValueError("Invalid metadata")


def _load(raw):
    if not isinstance(raw, str):
        raise ValueError("Expected JSON text")
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_number)


def _tokens(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from value
        for part in value.values():
            yield from _tokens(part)
    elif isinstance(value, list):
        for part in value:
            yield from _tokens(part)


def _literal(value):
    # Deliberately keep punctuation, accents, credits, movement and edition labels.
    return unicodedata.normalize("NFC", value).casefold() if isinstance(value, str) else None


def _labels(row):
    return tuple(_literal(getattr(row, key)) for key in _LABELS)


class _Hold(Exception):
    pass


def _require(ok, reason):
    if not ok:
        raise _Hold(reason)


def _parts(raw):
    yield raw
    for name in ("raw_metadata", "attributes", "playParams"):
        if name in raw:
            if isinstance(raw[name], dict):
                yield from _parts(raw[name])
            else:
                yield raw[name]


def _evidence(upload, slot, track, raw, *, apple):
    """Check the physical document. A catalog display can be richer than its YTM copy."""
    catalog, handle = slot["catalog_id"], slot["library_item_id"]
    clocks = [raw.get("duration_ms")]
    codes, ratings = set(), set()
    labels = _labels(upload)
    if apple:
        _require(
            not missing_artist(upload.artist)
            and upload.album.strip()
            and not has_audio_suffix(upload.title)
            and labels[1] not in ("unknown", "unknown title")
            and labels[2] not in ("unknown", "unknown album"),
            "incomplete_labels",
        )
        _require(
            tuple(_literal(track["display_" + k]) for k in _LABELS) == labels, "canonical_labels"
        )
        clocks.append(track["duration_ms"])
    if track["isrc"] and (apple or raw.get("isrc")):
        codes.add(normalize_isrc(track["isrc"]))
    _require(all(isinstance(raw.get(k), str) for k in _LABELS), "missing_labels")
    tags = sorted(title_features(raw["artist"], raw["title"], raw["album"]).tags)
    for part in _parts(raw):
        _require(
            isinstance(part, dict)
            and part.get("canonical_id", track["canonical_id"]) == track["canonical_id"]
            and part.get("provider", slot["provider"]) == slot["provider"]
            and part.get("catalog_id", catalog) == catalog
            and part.get("library_item_id", handle) == handle
            and part.get("source_type") in (None, "upload")
            and all(
                part.get(k) is None or not apple and part[k] == _PRIVATE
                for k in ("videoType", "musicVideoType")
            )
            and not any(
                part.get(k)
                for k in (
                    "is_local",
                    "local_file_path",
                    "rating_conflict",
                    "ytm_swap_projected",
                    "ytm_video_swap",
                    "retained_coverage",
                    "apple_library_only",
                    "removal_unverified",
                    "binding_canonical_id",
                    "logical_canonical_id",
                    "representation",
                    "group_id",
                )
            ),
            "raw_identity",
        )
        if apple:
            _require(
                part.get("id", handle) in (catalog, handle)
                and part.get("library_id", handle) == handle
                and part.get("catalogId", catalog) == catalog
                and part.get("source_kind") in (None, "upload", "purchase")
                and part.get("apple_cloud_status", raw["apple_cloud_status"])
                == raw["apple_cloud_status"]
                and part.get("likeStatus") not in ("LIKE", "DISLIKE")
                and not any(
                    part.get(k)
                    for k in (
                        "like_claims",
                        "liked_at",
                        "is_liked",
                        "liked",
                        "videoId",
                        "video_id",
                    )
                ),
                "apple_evidence",
            )
        else:
            _require(
                part.get("videoId", catalog) == part.get("video_id", catalog) == catalog
                and part.get("setVideoId", handle) == handle
                and (
                    not part.get("album_id")
                    or "FEmusic_library_privately_owned_" in str(part["album_id"])
                )
                and (part.get("isPrivate") is None or part["isPrivate"] is True),
                "video_identity",
            )
        for k, alternate in zip(_LABELS, ("artistName", "name", "albumName"), strict=True):
            expected = getattr(upload, k)
            for name in (k, alternate):
                if name in part:
                    value = part[name]
                    _require(
                        _literal(value) == _literal(expected) if apple else value == expected,
                        "binding_labels",
                    )
        _require(part.get("tags", tags) == tags, "binding_tags")
        clocks.extend(part[k] for k in ("duration_ms", "durationInMillis") if k in part)
        if part.get("isrc"):
            codes.add(normalize_isrc(part["isrc"]))
        for key in ("explicit", "isExplicit"):
            if part.get(key) is not None:
                _require(type(part[key]) is bool, "rating_conflict")
                ratings.add(part[key])
        for key in ("content_rating", "contentRating"):
            if part.get(key) is not None:
                _require(part[key] in ("explicit", "clean", "cleaned"), "rating_conflict")
                ratings.add(part[key] == "explicit")
    _require(all(map(_clock, clocks)) and _clock(upload.duration_ms), "duration")
    low, high = min(clocks), max(clocks)
    tolerance = 2000 if apple else 0
    _require(max(high, upload.duration_ms) - min(low, upload.duration_ms) <= tolerance, "duration")
    _require(None not in codes and len(codes) <= 1, "isrc_conflict")
    _require(len(ratings) <= 1, "rating_conflict")
    return low, high


def _apple_slot(row, track, slots, apple_ids, peers):
    """Only a nominated owner is eligible. Similar shelf rows can veto, never nominate."""
    _require(
        track is not None
        and track["source_type"] == "upload"
        and track["local_file_path"] is None,
        "apple_owner",
    )
    _require(not any(s["id"] < 0 for s in slots), "alias")
    _require(not any(s["provider"] == "ytm" for s in slots), "reserved_slot")
    _require(len(slots) == 1 and slots[0]["provider"] == "apple", "provider_slots")
    slot = slots[0]
    catalog, handle = slot["catalog_id"], slot["library_item_id"]
    _require(
        slot["status"] == "active"
        and isinstance(catalog, str)
        and valid_apple_id(catalog)
        and valid_library_song_id(handle),
        "apple_identity",
    )
    _require(apple_ids[catalog] == apple_ids[handle] == 1, "conflicting_owner")
    raw = _load(slot["raw_json"])
    _require(isinstance(raw, dict), "invalid_raw")
    _require(raw.get("source_type") == "upload"
             and raw.get("apple_cloud_status") in APPLE_UPLOAD_STATUSES, "apple_origin")
    low, high = _evidence(row, slot, track, raw, apple=True)
    for other in peers:
        if other.video != row.video and other.duration_ms is not None:
            _require(
                max(high, other.duration_ms) - min(low, other.duration_ms) > 2000, "ambiguous_shelf"
            )
    return slot


class _Inventory:
    def __init__(self, conn, rows, apple_owners):
        self.rows, self.nominations = _inputs(rows, apple_owners)
        self.cur = conn.cursor()
        self.cur.row_factory = sqlite3.Row
        self.reasons = defaultdict(set)
        self.targets, self.marks, self.inserts = {}, {}, {}
        self.refs, self.scopes = defaultdict(set), defaultdict(set)
        self.apple, self.ignored = {}, defaultdict(set)
        self.digest = hashlib.sha256()
        self._hash(
            ["ytm_upload_inventory_v1", [astuple(u) for u in self.rows.values()], self.nominations]
        )
        self._catalog()
        if self.refs:
            self._history()
        if self.cur.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
            for video in self.rows:
                self.reasons[video].add("running_job")

    def _hash(self, value):
        # Invalid SQLite BLOB fields cannot supply evidence. Fingerprint them
        # without including their contents in any diagnostic.
        if isinstance(value, dict):
            value = {
                k: ["blob", hashlib.sha256(v).hexdigest()] if isinstance(v, bytes) else v
                for k, v in value.items()
            }
        self.digest.update((_encode(value) + "\n").encode())

    def _bindings(self):
        # The bindings view includes negative alias ids and inactive reservations.
        videos, slots = defaultdict(list), defaultdict(list)
        selected = set(self.nominations.values())
        apple_ids = Counter()
        for slot in self.cur.execute(
            """
            SELECT * FROM track_provider_bindings
            WHERE provider='ytm' OR (? AND provider='apple')
               OR canonical_id IN (SELECT value FROM json_each(?))
            ORDER BY provider,id
        """,
            (bool(selected), _encode(sorted(selected))),
        ):
            cid, catalog = slot["canonical_id"], slot["catalog_id"]
            if cid in selected:
                slots[cid].append(slot)
                self._hash(dict(slot))
            if slot["provider"] == "spotify":
                continue
            try:
                raw = _load(slot["raw_json"]) if slot["raw_json"] is not None else {}
            except (ValueError, TypeError, RecursionError):
                raw = None
            # A cleared column or a stale raw id may veto, never establish, ownership.
            apple = slot["provider"] == "apple"
            fields = (
                ("id", "catalog_id", "catalogId", "library_item_id", "library_id")
                if apple
                else ("catalog_id", "videoId", "video_id")
            )
            ids = {catalog, slot["library_item_id"]}
            if isinstance(raw, dict):
                ids.update(
                    part[k]
                    for part in _parts(raw)
                    if isinstance(part, dict)
                    for k in fields
                    if isinstance(part.get(k), str)
                )
            ids = {x.strip() for x in ids if isinstance(x, str) and x.strip()}
            if apple:
                apple_ids.update(ids)
                continue
            for video in ids & self.rows.keys():
                self._hash(dict(slot))
                if catalog != video:
                    self.reasons[video].add("reserved_video")
                else:
                    videos[video].append((slot, raw))
        return videos, slots, apple_ids

    def _existing(self, row, owner, claims, tracks, slots):
        if len(claims) != 1:
            self.reasons[row.video].add("multiple_video_owners")
            return
        slot, raw = claims[0]
        cid = slot["canonical_id"]
        self.targets[row.video] = cid
        try:
            _require(slot["status"] == "active", "inactive_video")
            _require(
                _identifier(cid)
                and cid in tracks
                and tracks[cid]["source_type"] != "local"
                and tracks[cid]["local_file_path"] is None,
                "video_owner",
            )
            _require(isinstance(raw, dict), "invalid_raw")
            if owner is not None:
                # Replaying a successful Apple selection is harmless. A
                # standalone upload is never itself an Apple nomination.
                _require(
                    owner == cid
                    and tracks[cid]["source_type"] == "upload"
                    and any(
                        s["provider"] == "apple" and s["id"] > 0 and s["status"] == "active"
                        and isinstance(doc := _load(s["raw_json"]), dict)
                        and doc.get("source_type") == "upload"
                        and doc.get("apple_cloud_status") in APPLE_UPLOAD_STATUSES
                        for s in slots[cid]
                    ),
                    "already_bound",
                )
            # Previously reviewed splits may keep the former owner in their
            # raw document. Only the physical copy's own marker proves it
            # already has the privacy veto, even on an upload owner.
            if raw.get("source_type") == "upload":
                return
            _require(owner is None, "already_bound")
            _evidence(row, slot, tracks[cid], raw, apple=False)
            self.marks[row.video] = slot
        except _Hold as exc:
            self.reasons[row.video].add(str(exc))

    def _catalog(self):
        videos, slots, apple_ids = self._bindings()
        owners = Counter(self.nominations.values())
        selected = set(owners)
        ids = selected | {slot["canonical_id"] for hits in videos.values() for slot, _ in hits}
        proposed = {}
        shelf = defaultdict(list)
        for video, row in self.rows.items():
            shelf[_labels(row)].append(row)
            if video in videos:
                continue
            obs = _observation(
                RemoteTrack(
                    provider="ytm",
                    catalog_id=video,
                    artist=row.artist,
                    title=row.title,
                    album=row.album,
                    duration_ms=row.duration_ms,
                    raw_metadata={"source_type": "upload"},
                )
            )
            cid = self.nominations.get(video) or _track_id(obs)
            proposed[video] = (cid, obs)
            ids.add(cid)
        tracks = {}
        for track in self.cur.execute(
            """
            SELECT * FROM tracks WHERE canonical_id IN (SELECT value FROM json_each(?))
            ORDER BY canonical_id
        """,
            (_encode(sorted(ids)),),
        ):
            self._hash(dict(track))
            tracks[track["canonical_id"]] = track

        for video, row in self.rows.items():
            owner = self.nominations.get(video)
            if owner and owners[owner] != 1:
                self.reasons[video].add("duplicate_nomination")
            if video in videos:
                self._existing(row, owner, videos[video], tracks, slots)
                continue
            cid, obs = proposed[video]
            self.targets[video] = cid
            self.refs[video].add(video)
            self.refs[_catalog_hash("ytm", video)].add(video)
            self.refs[cid].add(video)
            try:
                if owner is None:
                    _require(cid not in tracks, "canonical_collision")
                else:
                    slot = _apple_slot(
                        row, tracks.get(cid), slots[cid], apple_ids, shelf[_labels(row)]
                    )
                    self.apple[video] = slot
                    for key in (slot["catalog_id"], slot["library_item_id"]):
                        self.refs[key].add(video)
                        self.refs[_catalog_hash("apple", key)].add(video)
                document = _public_track(obs, cid)
                document.update(origin=YTM_UPLOAD_INVENTORY_ORIGIN, videoId=video)
                self.inserts[video] = obs, _encode(document)
            except _Hold as exc:
                self.reasons[video].add(str(exc))
            except (TypeError, ValueError, RecursionError):
                self.reasons[video].add("invalid_raw")

    def _block(self, reason, *tokens):
        for token in tokens:
            for video in self.refs.get(token, ()):
                self.reasons[video].add(reason)

    def _history_json(self, raw, table):
        try:
            return _load(raw)
        except (TypeError, ValueError, RecursionError):
            # An unreadable receipt cannot rule out a pending physical claim.
            for video in self.inserts:
                self.reasons[video].add("invalid_" + table)
            return None

    def _history(self):
        """Check logical owners, catalog IDs, library IDs and interrupted-write hashes."""
        self._playlists()
        for table in (
            "likes",
            "like_fallback_claims",
            "routine_like_absences",
            "routine_like_conflicts",
            "contradicted_like_receipts",
            "shared_like_resolutions",
            "shared_like_absences",
            "pending_like_sources",
            "pending_like_writes",
            "pending_like_catalogs",
            "pending_like_aliases",
            "routine_observed_work",
            "pending_removal_evidence",
            "pending_playlist_writes",
            "manual_exclusions",
            "recording_group_members",
            "track_provider_fallbacks",
            "split_guards",
        ):
            for row in self.cur.execute(f"SELECT * FROM {table}"):
                for key, value in dict(row).items():
                    if key.endswith("_json") and value is not None:
                        self._block(table, *_tokens(self._history_json(value, table)))
                    elif isinstance(value, str):
                        self._block(table, value)
                        if table in ("pending_playlist_writes", "pending_removal_evidence"):
                            for video in self.scopes.get(value, ()):
                                self.reasons[video].add(table)
        for (cid,) in self.cur.execute("""
            SELECT canonical_id FROM split_checkpoints
            JOIN track_provider_map m ON m.id=binding_id
        """):
            self._block("split_checkpoint", cid)
        for cid, key, reason in self.cur.execute("""
            SELECT canonical_id, catalog_id, reason FROM recording_events
            LEFT JOIN recording_event_keys USING(event_id)
            WHERE scope IN ('likes','apple_library','live:likes','live:apple_library')
               OR caused_by_scope IN ('likes','apple_library','live:likes','live:apple_library')
               OR reason='split_release'
        """):
            self._block("split_history" if reason == "split_release" else "like_history", cid, key)
        for cid, *fields in self.cur.execute("""
            SELECT canonical_id,source_track_json,candidates_json,research_json
            FROM review_queue WHERE status!='resolved'
        """):
            self._block("review", cid)
            for raw in fields:
                if raw is not None:
                    self._block("review", *_tokens(self._history_json(raw, "review")))
        self._snapshots()

    def _playlists(self):
        if self.apple:
            for row in self.cur.execute(
                """
                SELECT i.*,p.sync_mode,m.provider,m.provider_playlist_id,
                       h.provider AS item_provider,h.provider_item_id
                FROM playlist_items i JOIN playlists p USING(playlist_id)
                LEFT JOIN playlist_provider_map m USING(playlist_id)
                LEFT JOIN playlist_item_provider_map h ON h.playlist_item_id=i.id
                WHERE i.canonical_id IN (SELECT value FROM json_each(?))
                ORDER BY i.id,m.provider,h.provider
            """,
                (_encode(sorted(self.nominations.values())),),
            ):
                self._hash(dict(row))
                for video in self.refs.get(row["canonical_id"], ()):
                    pid, remote = row["playlist_id"], row["provider_playlist_id"]
                    try:
                        meta = _load(row["provider_item_meta_json"] or "{}")
                    except (TypeError, ValueError, RecursionError):
                        meta = None
                    if (
                        row["sync_mode"] != "ignored"
                        or row["provider"] != "apple"
                        or row["item_provider"] not in (None, "apple")
                        or not _identifier(remote)
                        or not isinstance(meta, dict)
                        or "ytm_private" in meta
                        or "ytm_video_swap" in meta
                        or meta.get("local_to") == "ytm"
                        or meta.get("provider") not in (None, "apple")
                    ):
                        self.reasons[video].add("playlist")
                        continue
                    scope = "playlist:" + pid
                    self.ignored[video].add(scope)
                    self.scopes[scope].add(video)
                    self.scopes[remote].add(video)
        for (meta,) in self.cur.execute("""
            SELECT provider_item_meta_json FROM playlist_items
            WHERE instr(provider_item_meta_json,'ytm_private')
               OR instr(provider_item_meta_json,'ytm_video_swap')
               OR instr(provider_item_meta_json,'catalog_id')
        """):
            data = self._history_json(meta, "playlist_claim")
            if isinstance(data, dict):
                self._block(
                    "playlist_claim",
                    *_tokens(data.get("ytm_private")),
                    *_tokens(data.get("ytm_video_swap")),
                )
                if data.get("provider") == "ytm":
                    self._block("playlist_claim", *_tokens(data.get("catalog_id")))

    def _snapshots(self):
        mapping = self.cur.execute(
            "SELECT apple_likes_mapping FROM sync_settings WHERE id=1"
        ).fetchone()[0]
        self._hash(mapping)
        for provider, stored_scope, raw in self.cur.execute("""
            SELECT provider,scope,snapshot_json FROM sync_snapshots ORDER BY provider,scope
        """):
            scope = stored_scope.removeprefix("live:")
            payload = self._history_json(raw, "snapshot")
            entries = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(entries, list):
                self._block("snapshot_shape", *_tokens(payload))
                continue
            inventory = scope == "apple_library" and mapping == "favorites"
            for entry in entries:
                hits = {v for key in _tokens(entry) for v in self.refs.get(key, ())}
                for video in sorted(hits):
                    slot = self.apple.get(video)
                    if (
                        slot is not None
                        and provider == "apple"
                        and isinstance(entry, dict)
                        and (inventory or scope in self.ignored[video])
                        and entry.get("provider", "apple") == "apple"
                        and entry.get("canonical_id") == slot["canonical_id"]
                        and entry.get("catalog_id") == slot["catalog_id"]
                        and entry.get("library_item_id") in (None, slot["library_item_id"])
                        and entry.get("library_id") in (None, slot["library_item_id"])
                        and entry.get("binding_canonical_id") in (None, slot["canonical_id"])
                        and entry.get("representation") in (None, "exact")
                        and entry.get("group_id") is None
                        and not entry.get("like_claims")
                        and entry.get("group_revision") is None
                        and not entry.get("like_receipt_unverified")
                        and not entry.get("videoId")
                        and not entry.get("ytm_video_swap")
                    ):
                        self._hash([provider, stored_scope, entry])
                    else:
                        self.reasons[video].add("snapshot_claim")
                        if (
                            slot is not None
                            and provider == "apple"
                            and isinstance(entry, dict)
                            and entry.get("library_item_id") not in (None, slot["library_item_id"])
                        ):
                            self.reasons[video].add("apple_snapshot_handle")

    def report(self):
        decisions = []
        for video in self.rows:
            reasons = tuple(sorted(self.reasons[video]))
            if reasons:
                action = "hold"
            elif video in self.marks:
                action = "mark_private"
            elif video in self.apple:
                action = "bind_apple"
            elif video in self.inserts:
                action = "create"
            else:
                action = "existing"
            decisions.append(Decision(video, action, self.targets.get(video), reasons))
        counts = dict(
            rows=len(decisions), create=0, bind_apple=0, mark_private=0, existing=0, hold=0
        )
        for decision in decisions:
            counts[decision.action] += 1
        self._hash([astuple(d) for d in decisions])
        self._hash([document for _, document in self.inserts.values()])
        return Plan(self.digest.hexdigest(), counts, tuple(decisions))

    def write(self, conn):
        start = conn.total_changes
        for video, slot in self.marks.items():
            table = "track_provider_map" if slot["id"] > 0 else "track_provider_aliases"
            changed = self.cur.execute(
                f"""
                UPDATE {table} SET raw_json=json_set(raw_json, '$.source_type', 'upload')
                WHERE id=? AND provider='ytm' AND catalog_id=? AND canonical_id=? AND raw_json=?
            """,
                (abs(slot["id"]), video, slot["canonical_id"], slot["raw_json"]),
            )
            if changed.rowcount != 1:
                raise ValueError("Private inventory binding changed")
        created = self.cur.executemany(
            """
            INSERT INTO tracks (canonical_id, norm_artist, norm_title, norm_album,
                                display_artist, display_title, display_album, duration_ms,
                                source_type)
            VALUES (?,?,?,?,?,?,?,?,'upload')
        """,
            (
                (
                    self.targets[v],
                    obs.norm_artist,
                    obs.norm_title,
                    obs.norm_album,
                    obs.artist,
                    obs.title,
                    obs.album,
                    obs.duration_ms,
                )
                for v, (obs, _) in self.inserts.items()
                if v not in self.apple
            ),
        ).rowcount
        # A later ordinary audit sees Likes and playlists, not the whole shelf.
        # The manual tier keeps the operator-approved physical ids on omission.
        bound = self.cur.executemany(
            """
            INSERT INTO track_provider_map (canonical_id,provider,catalog_id,library_item_id,
                                            match_tier,match_confidence,status,raw_json)
            VALUES (?,'ytm',?,NULL,'manual',1.0,'active',?)
        """,
            ((self.targets[v], v, doc) for v, (_, doc) in self.inserts.items()),
        ).rowcount
        if (
            created != len(self.inserts) - len(self.apple)
            or bound != len(self.inserts)
            or conn.total_changes - start != len(self.marks) + created + bound
            or self.cur.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Unexpected inventory changes")


def plan(
    conn: sqlite3.Connection,
    rows: Iterable[Upload],
    *,
    apple_owners: Mapping[str, str] | None = None,
) -> Plan:
    """SELECT-only preview, independent of input order. No inferred Apple nominations."""
    return _Inventory(conn, rows, apple_owners).report()


def apply(
    conn: sqlite3.Connection,
    rows: Iterable[Upload],
    *,
    apple_owners: Mapping[str, str] | None = None,
    expected_digest: str,
) -> dict[str, int]:
    """Apply the exact approved, hold-free set under the caller's BEGIN IMMEDIATE."""
    if not conn.in_transaction or not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise ValueError("Caller must hold BEGIN IMMEDIATE with foreign keys enabled")
    conn.execute("SAVEPOINT ytm_upload_inventory")
    try:
        # sqlite3 does not expose the transaction mode. Require the writer lock
        # before the first read even if the caller started a deferred transaction.
        conn.execute("UPDATE track_provider_map SET raw_json=raw_json WHERE 0")
        batch = _Inventory(conn, rows, apple_owners)
        report = batch.report()
        if type(expected_digest) is not str or report.digest != expected_digest:
            raise ValueError("Upload inventory plan changed")
        if report.counts["hold"]:
            raise ValueError("Resolve upload inventory holds before applying")
        batch.write(conn)
        conn.execute("RELEASE ytm_upload_inventory")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO ytm_upload_inventory")
            conn.execute("RELEASE ytm_upload_inventory")
        raise
    return report.counts
