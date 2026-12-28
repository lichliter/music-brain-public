"""Positive evidence for existing private YouTube Music playlist occurrences.

The physical video and the logical release on a playlist can have different
owners. Only a saved fallback receipt can account for that difference. Never
derive one from a current recording group, title, position or track handle.
"""

import json
from collections import Counter
from dataclasses import dataclass

from music_brain.ingest.models import RemoteTrack, valid_library_song_id
from music_brain.ingest.snapshots import _encode_snapshot, _json_items
from music_brain.matching.matcher import _private_source
from music_brain.matching.recording_groups import group_exclusions, group_track_ids
from music_brain.matching.uploads import disputed_private_videos, private_video_owners
from music_brain.playlist_ownership import owned_playlist_sql
from music_brain.sync.snapshots import load_json, pending_review_blocks

_PRIVATE = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
_RECEIPT = {"binding_canonical_id", "representation", "group_id", "group_revision"}
_EXACT_FIELDS = {
    "canonical_id", "catalog_id", "item_id", "library_item_id", "position",
    "artist", "title", "added_at",
}
_FIELDS = _RECEIPT | _EXACT_FIELDS


class _Veto(Exception):
    """A non-sensitive reason why this observation needs to stay on hold."""


@dataclass(frozen=True, slots=True)
class _Owner:
    current: str
    original: str


@dataclass(frozen=True, slots=True)
class PrivateOccurrence:
    item_id: int
    video: str
    logical: str
    binding: str
    local_only: bool
    provider_item_id: str
    pinned: bool

    def restriction(self) -> dict[str, str]:
        """A durable veto on this occurrence. Never a source of membership."""
        return {
            "catalog_id": self.video,
            "provider_item_id": self.provider_item_id,
            "canonical_id": self.logical,
            "binding_canonical_id": self.binding,
        }


def _identifier(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _owned_remote(conn, scope):
    row = conn.execute(
        f"""
        SELECT p.provider_playlist_id FROM playlists pl
        JOIN playlist_provider_map p USING (playlist_id)
        WHERE pl.playlist_id=? AND pl.deleted_at IS NULL AND pl.sync_mode='two_way'
          AND p.provider='ytm' AND p.is_owner=1 AND {owned_playlist_sql("pl.playlist_id")}
          AND NOT EXISTS (
              SELECT 1 FROM pending_playlist_writes w
              WHERE w.scope=? OR (w.provider='ytm' AND w.remote_id=p.provider_playlist_id)
          )
        """,
        (scope[9:], scope),
    ).fetchone()
    return row[0] if row and _identifier(row[0]) else None


def _private_owners(conn, videos):
    """An inactive reservation or alias cannot substitute for a private primary."""
    owners = {}
    for video, owner, raw_json in conn.execute(
        """
        SELECT b.catalog_id, b.canonical_id, b.raw_json
        FROM json_each(?) wanted
        CROSS JOIN track_provider_map b ON b.provider='ytm' AND b.catalog_id=wanted.value
        JOIN tracks t USING (canonical_id)
        WHERE NOT EXISTS (
            SELECT 1 FROM track_provider_aliases a
            WHERE a.provider='ytm' AND a.catalog_id=b.catalog_id
        )
        GROUP BY b.catalog_id
        HAVING COUNT(*)=1 AND b.status='active' AND t.source_type IS NOT 'local'
        """,
        (json.dumps(list(videos)),),
    ):
        raw = load_json(raw_json)
        if not (
            _identifier(owner) and isinstance(raw, dict) and raw.get("source_type") == "upload"
            and not raw.get("ytm_private_disputed")
            and raw.get("catalog_id", video) == raw.get("videoId", video) == video
            and _identifier(raw.get("canonical_id", owner))
            and raw.get("provider", "ytm") == "ytm"
            and raw.get("videoType") in (None, _PRIVATE)
            and not raw.get("ytm_swap_projected") and not raw.get("ytm_video_swap")
        ):
            raise _Veto("invalid_private_binding")
        # A deliberate split retains the original release in the raw audit.
        # It must be the saved logical owner, with an independently proven link.
        owners[video] = _Owner(owner, raw.get("canonical_id", owner))
    return owners


def _valid_metadata(meta, key, logical):
    if not isinstance(meta, dict):
        return False
    if not meta or meta == {"provider": "ytm", "catalog_id": key}:
        return True
    if meta.get("live") is not True:
        return False
    if "apple_private" in meta:
        # The Apple guard independently rechecks the scoped map and both
        # receipts. A restriction may coexist only on a shared occurrence.
        pin = meta["apple_private"]
        return (
            len(meta) == 2 and isinstance(pin, dict)
            and pin.keys() == {"catalog_id", "provider_item_id", "canonical_id"}
            and pin["canonical_id"] == logical and valid_library_song_id(pin["catalog_id"])
            and _identifier(pin["provider_item_id"])
            and pin["provider_item_id"].endswith(":" + pin["catalog_id"])
        )
    # Apple ambiguity stays held by the Apple planner. Neither flag permits
    # sharing an occurrence or overwriting the stored restriction.
    return (
        len(meta) == 1
        or (len(meta) == 2 and meta.get("local_to") == "ytm")
        or (len(meta) == 2 and meta.get("apple_ownership_ambiguous") is True)
    )


def _restrictions(conn, playlist):
    """Read private occurrence pins even after a catalog rebind or metadata reset."""
    pins = {}
    for item_id, raw in conn.execute(
        """SELECT id, provider_item_meta_json FROM playlist_items
           WHERE playlist_id=? AND CASE WHEN json_valid(provider_item_meta_json)
               THEN json_type(provider_item_meta_json, '$.ytm_private') IS NOT NULL
               ELSE instr(provider_item_meta_json, '"ytm_private"') END""",
        (playlist,),
    ):
        meta = load_json(raw)
        pin = meta.get("ytm_private") if isinstance(meta, dict) else None
        if not isinstance(pin, dict) or not _identifier(pin.get("catalog_id")):
            raise _Veto("invalid_private_restriction")
        pins[item_id] = pin
    return pins


def _public_identity(raw, owner, video):
    # A track's library_item_id can belong to a different playlist. Only
    # the scoped map and the two playlist receipts identify this occurrence.
    return isinstance(raw, dict) and not _private_source(raw) and all(
        isinstance(part, dict)
        and part.get("canonical_id", owner) == owner and part.get("provider", "ytm") == "ytm"
        and part.get("catalog_id", video) == part.get("videoId", video) == video
        and part.get("source_type") in (None, "catalog") and not part.get("isPrivate")
        and not part.get("ytm_swap_projected") and not part.get("ytm_video_swap")
        for part in (raw, raw.get("raw_metadata", {}))
    )


def _public_split_copy(conn, scope, item_id, owner, handle, video, fresh):
    """Require one undisputed public occurrence in each raw checkpoint."""
    if (
        item_id <= 0 or not _identifier(owner) or not _identifier(handle)
        or ":" in handle or "#" in handle
    ):
        return False
    snapshots = {
        name: _json_items(payload) if complete else None
        for name, payload, complete in conn.execute(
            """SELECT scope,snapshot_json,latest_read_complete FROM sync_snapshots
               WHERE provider='ytm' AND scope IN (?,?)""",
            (scope, "live:" + scope),
        )
    }
    if scope not in snapshots:
        return False
    for name, rows in snapshots.items():
        claims = [
            (pos, row) for pos, row in enumerate(rows or ())
            if str(row.get("item_id")) == str(item_id) or row.get("catalog_id") == video
            or owner in (row.get("canonical_id"), row.get("binding_canonical_id"))
            or handle in (
                row.get("library_item_id"), row.get("setVideoId"),
                row.get("historical_library_item_id"),
            )
        ]
        if len(claims) != 1:
            return False
        pos, row = claims[0]
        # apply_dumps omits local IDs. Only the independent live receipt
        # can confirm that this exact video/handle still belongs to the map.
        audit = name == scope and "item_id" not in row and "live:" + scope in snapshots
        if (
            (not audit and str(row.get("item_id")) != str(item_id))
            or row.get("canonical_id") != owner or row.get("catalog_id") != video
            or row.get("library_item_id") != handle or row.keys() - _EXACT_FIELDS
            or type(row.get("position", pos)) is not int or row.get("position", pos) != pos
        ):
            return False
    # A fresh swap or a competing handle contradicts this identification.
    # A public deletion has no such competing claim.
    found = False
    for track in fresh or ():
        if not isinstance(track, RemoteTrack):
            return False
        if track.catalog_id != video and track.library_item_id != handle:
            continue
        if (
            found or track.provider != "ytm" or track.catalog_id != video
            or track.library_item_id != handle
            or not _public_identity(track.raw_metadata, owner, video)
            or track.raw_metadata.get("setVideoId", handle) != handle
        ):
            return False
        found = True
    return True


def _private_item_ids(conn, playlists, owners, private_ids, blocked):
    """A scoped occurrence can veto a shortened receipt even before its first pin."""
    items = {}
    if owners:
        # Upload metadata need not name the logical release. Include siblings
        # of private aliases too, but never use the group to infer membership.
        possible_owners = group_track_ids(conn, *owners)
        for pid, item_id, logical, key, remote, primary, raw in conn.execute(
            """SELECT i.playlist_id, i.id, i.canonical_id, m.provider_item_id,
                      p.provider_playlist_id, b.catalog_id, b.raw_json
               FROM playlist_items i
               JOIN tracks t ON t.canonical_id=i.canonical_id
               JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='ytm'
               LEFT JOIN playlist_provider_map p ON p.playlist_id=i.playlist_id AND p.provider='ytm'
               LEFT JOIN track_provider_map b ON b.canonical_id=i.canonical_id
                 AND b.provider='ytm' AND b.id>0 AND b.status='active'
                 AND i.deleted_at IS NULL AND coalesce(t.source_type,'catalog')='catalog'
                 AND NOT EXISTS (
                     SELECT 1 FROM track_provider_map other
                     WHERE other.provider='ytm' AND other.catalog_id=b.catalog_id AND other.id!=b.id
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM playlist_items other
                     WHERE other.playlist_id=i.playlist_id AND other.canonical_id=i.canonical_id
                       AND other.deleted_at IS NULL AND other.id!=i.id
                 )
               WHERE i.playlist_id IN (SELECT value FROM json_each(?))
                 AND i.canonical_id IN (SELECT value FROM json_each(?))""",
            (
                json.dumps([name[9:] for name in playlists]),
                json.dumps(sorted(possible_owners)),
            ),
        ):
            scope = "playlist:" + pid
            # An audit can drop the playlist mapping without dropping the
            # item map. Only a correctly scoped key can prove a public copy.
            if (
                _identifier(remote) and ":" not in remote
                and _identifier(key) and key.startswith(remote + ":")
                and logical not in blocked and _identifier(primary) and primary not in private_ids
                and (raw is None or _public_identity(load_json(raw), logical, primary))
                and _public_split_copy(
                    conn, scope, item_id, logical, key[len(remote) + 1:], primary, playlists[scope]
                )
            ):
                continue
            items.setdefault(scope, set()).add(item_id)
    return items


def _mapped_items(conn, playlist, remote, uploads, owners, pins):
    """Match real, scoped setVideoIds and reject competing local occurrences."""
    mapped = {}
    counts = Counter()
    prefix = remote + ":"
    videos = set(uploads.values())
    keys = {prefix + handle for handle in uploads}
    for item_id, logical, deleted, metadata, key, source in conn.execute(
        """
        SELECT i.id, i.canonical_id, i.deleted_at, i.provider_item_meta_json,
               m.provider_item_id, t.source_type
        FROM playlist_items i JOIN tracks t USING (canonical_id)
        LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='ytm'
        WHERE i.playlist_id=?
        """,
        (playlist,),
    ):
        if deleted is None:
            counts[logical] += 1
        meta = load_json(metadata) if metadata is not None else {}
        if isinstance(meta, dict):
            # Swaps are keyed by handle even when stored on a different item.
            # A stale audit key there also contradicts the current item map.
            swap = meta.get("ytm_video_swap")
            if isinstance(swap, dict) and (
                str(swap.get("handle", "")).strip() in uploads
                or str(swap.get("kept_catalog", "")).strip() in videos
            ):
                raise _Veto("pending_swap")
            if (
                meta.get("provider") == "ytm" and meta.get("catalog_id") != key
                and str(meta.get("catalog_id")) in keys
            ):
                raise _Veto("stale_audit_key")
        if key is not None and not isinstance(key, str):
            raise _Veto("disputed_item_map")
        if not key or not key.startswith(prefix):
            continue
        handle = key[len(prefix):]
        # The legacy snapshot reader can select a synthetic position key
        # before it sees the actual setVideoId. Never overwrite such a claim.
        position, sep, catalog = handle.partition(":")
        if sep and position.isdecimal() and catalog in videos:
            raise _Veto("positional_map")
        video = uploads.get(handle.split("#", 1)[0])
        if video is None:
            continue
        if (
            item_id <= 0 or deleted is not None or source == "local" or not _identifier(logical)
            or handle not in uploads or handle in mapped
        ):
            raise _Veto("disputed_item_map")
        if isinstance(meta, dict) and item_id in pins:
            meta.pop("ytm_private", None)
        if not _valid_metadata(meta, key, logical):
            raise _Veto("disputed_item_metadata")
        local = meta.get("local_to") == "ytm"
        if local and conn.execute(
            "SELECT 1 FROM playlist_item_provider_map WHERE playlist_item_id=? AND provider!='ytm'",
            (item_id,),
        ).fetchone():
            raise _Veto("local_item_has_peer")
        owner = owners[video]
        if owner.original not in (logical, owner.current):
            raise _Veto("unrelated_raw_owner")
        item = PrivateOccurrence(
            item_id, video, logical, owner.current, local, key, item_id in pins
        )
        if item.pinned and pins[item_id] != item.restriction():
            raise _Veto("changed_private_owner")
        mapped[handle] = item
    expected = Counter(item.logical for item in mapped.values())
    if len(mapped) != len(uploads):
        raise _Veto("missing_exact_item_map")
    if pins.keys() - {item.item_id for item in mapped.values()}:
        raise _Veto("missing_private_occurrence")
    protected = expected.keys() | {i.binding for i in mapped.values()}
    if any(counts[cid] != expected[cid] for cid in protected):
        raise _Veto("competing_occurrence")
    return mapped


def _locators(mapped):
    """Resolve a missing handle by exact item ID or a unique video/owner pair."""
    by_id = {str(item.item_id): handle for handle, item in mapped.items()}
    pairs = {}
    for handle, item in mapped.items():
        pair = (item.video, item.logical)
        pairs[pair] = None if pair in pairs else handle
    return by_id, pairs


def _verified_audit(payload, digest):
    """Only the complete, unmodified audit encoding can support elimination."""
    doc = load_json(payload)
    if not isinstance(doc, dict | list):
        return False
    if isinstance(doc, dict) and (doc.keys() - {"items", "warning"} or doc.get("warning")):
        return False
    try:
        return _encode_snapshot(doc) == (digest, payload)
    except (ValueError, RecursionError):
        return False


def _claims(rows, mapped, *, explicit):
    """Check raw historical rows before the general snapshot reader resolves IDs."""
    if not rows:
        return None
    videos = {item.video for item in mapped.values()}
    item_ids, pairs = _locators(mapped)
    owners = {cid for item in mapped.values() for cid in (item.logical, item.binding)}
    claims = {}
    for pos, row in enumerate(rows):
        video = row.get("catalog_id")
        logical = row.get("canonical_id")
        handle, item_id = row.get("library_item_id"), row.get("item_id")
        if not _identifier(video) or not _identifier(logical):
            return None
        if not isinstance(handle, str | None):
            return None
        if video not in videos:
            if (
                str(item_id) in item_ids or logical in owners
                or handle in mapped
                or str(row.get("binding_canonical_id")) in owners
                or str(row.get("setVideoId")) in mapped
                or str(row.get("historical_library_item_id")) in mapped
            ):
                return None
            continue
        if not explicit and handle is None:
            if item_id is not None:
                handle = item_ids.get(str(item_id))
            else:
                handle = pairs.get((video, logical))
                if not handle:
                    raise _Veto("missing_unique_public_locator")
        item = mapped.get(handle)
        if (
            not item or handle in claims or video != item.video or logical != item.logical
            or ((explicit or item_id is not None) and str(item_id) != str(item.item_id))
            or type(row.get("position", pos)) is not int or row.get("position", pos) != pos
            or row.keys() - _FIELDS
        ):
            return None
        if item.binding == logical:
            if _RECEIPT & row.keys():
                return None
            claims[handle] = (pos, None, None)
        else:
            revision = row.get("group_revision")
            if (
                row.get("representation") != "recording_fallback"
                or row.get("binding_canonical_id") != item.binding
                or not _identifier(row.get("group_id"))
                or type(revision) is not int or not 0 < revision < 2**63
            ):
                return None
            claims[handle] = (pos, row["group_id"], revision)
    return claims if claims.keys() == mapped.keys() else None


def _verify_splits(conn, owners, mapped, claims):
    for handle, item in mapped.items():
        owner = owners[item.video]
        if owner.original == owner.current:
            continue
        # The original and current IDs must still share the group named by
        # this exact receipt. A pointer to a replacement cannot supply proof.
        _, group, revision = claims[handle]
        if not conn.execute(
            """SELECT 1 FROM recording_group_members old
               JOIN recording_group_members new USING(group_id)
               JOIN recording_groups g USING(group_id)
               WHERE old.canonical_id=? AND new.canonical_id=?
                 AND g.group_id=? AND typeof(g.revision)='integer' AND g.revision>=?""",
            (owner.original, owner.current, group, revision),
        ).fetchone():
            raise _Veto("unlinked_or_stale_split")


def _fresh_handles(rows, private):
    if (
        getattr(rows, "unidentifiable_count", 0) or getattr(rows, "ytm_parse_failures", 0)
        or getattr(rows, "ytm_header_gap", 0) or getattr(rows, "ytm_possible_swaps", None)
        or any(
            not isinstance(t, RemoteTrack) or t.provider != "ytm"
            or not _identifier(t.catalog_id) or not isinstance(t.library_item_id, str | None)
            for t in rows
        )
    ):
        raise _Veto("partial_or_invalid_read")
    handles = Counter(t.library_item_id for t in rows)
    uploads = {}
    for track in private:
        video, handle, raw = track.catalog_id, track.library_item_id, track.raw_metadata
        if (
            not _identifier(handle) or ":" in handle or "#" in handle
            or not _identifier(video) or handles[handle] != 1
            or raw.get("source_type") != "upload" or raw.get("videoType") not in (None, _PRIVATE)
            or raw.get("videoId") != video or raw.get("setVideoId") != handle
            or raw.get("catalog_id", video) != video or raw.get("provider", "ytm") != "ytm"
            or raw.get("library_item_id", handle) != handle or raw.get("ytm_video_swap")
            or raw.get("ytm_swap_projected") or raw.get("ytm_parse_failure")
            or raw.get("retained_coverage") or raw.get("removal_unverified")
        ):
            raise _Veto("invalid_fresh_identity")
        uploads[handle] = video
    return uploads


def _saved_handles(items, seen_private):
    """A prior handle may inhibit edits, never prove fresh membership.

    Without a read there is no independent video/handle pair to fill in
    missing locators on a legacy audit. Wait for a complete YouTube read.
    """
    uploads = {}
    for row in items or ():
        video, handle = row.get("catalog_id"), row.get("library_item_id")
        if not _identifier(video):
            raise _Veto("invalid_public_receipt")
        if video in seen_private:
            if not _identifier(handle) or ":" in handle or "#" in handle or handle in uploads:
                raise _Veto("missing_saved_handle")
            uploads[handle] = video
    if set(uploads.values()) != seen_private:
        raise _Veto("invalid_public_receipt")
    return uploads


def _initial_upload_pairs(conn, scope, private, apple):
    """Preserve manual bootstrap of already linked, simultaneous Apple/YTM uploads."""
    peers = Counter(
        t.catalog_id for t in apple if isinstance(t, RemoteTrack)
        and t.raw_metadata.get("source_type") == "upload" and t.catalog_id == t.library_item_id
    )
    videos = {track.catalog_id for track in private}
    if not peers or len(videos) != len(private):
        return False
    pairs = list(conn.execute(
        """SELECT a.catalog_id FROM json_each(?) videos
           CROSS JOIN track_provider_map y ON y.provider='ytm' AND y.catalog_id=videos.value
           JOIN tracks t ON t.canonical_id=y.canonical_id
           JOIN track_provider_map a ON a.canonical_id=y.canonical_id AND a.provider='apple'
           WHERE t.source_type='upload' AND y.raw_json IS NULL AND a.raw_json IS NULL
             AND y.status='active' AND a.status='active'
             AND NOT EXISTS (SELECT 1 FROM playlist_items i
                             WHERE i.playlist_id=? AND i.canonical_id=y.canonical_id)""",
        (json.dumps(list(videos)), scope[9:]),
    ))
    return len(pairs) == len(private) and all(peers[catalog] == 1 for catalog, in pairs)


def _owner_bindings(conn, owners):
    # Probe each owner index directly. Reading the full UNION view for every
    # playlist would scan the entire provider catalog twice per playlist.
    return conn.execute(
        """WITH owners(canonical_id) AS (SELECT value FROM json_each(?))
           SELECT provider,status,catalog_id FROM owners
           CROSS JOIN track_provider_map USING(canonical_id)
           UNION ALL
           SELECT provider,'active',catalog_id FROM owners
           CROSS JOIN track_provider_aliases USING(canonical_id)""",
        (json.dumps(list(owners)),),
    )


def _private_read(track):
    return _private_source(track.raw_metadata) is not None


def _playlist_uploads(
    conn, scope, rows, private_ids, slots, blocked, remotes, manual_apple, disputed,
):
    """Validate fresh occurrences or recover only prior protections for an unread scope."""
    pins = _restrictions(conn, scope[9:])
    seen_private = {pin["catalog_id"] for pin in pins.values()}
    private = [
        t for t in rows or () if isinstance(t, RemoteTrack)
        and (_private_read(t) or t.catalog_id in private_ids)
    ]
    if not private and not private_ids and not slots and not pins:
        return {}
    fresh_videos = {t.catalog_id for t in private if _identifier(t.catalog_id)}
    snapshots = {}
    for name, payload, complete in conn.execute(
        """SELECT scope,snapshot_json,latest_read_complete FROM sync_snapshots
           WHERE provider='ytm' AND scope IN (?,?)""",
        (scope, "live:" + scope),
    ):
        try:
            items = _json_items(payload)
        except (ValueError, RecursionError):
            raise _Veto("invalid_checkpoint") from None
        if items is None:
            raise _Veto("invalid_checkpoint")
        snapshots[name] = items if complete else None
        for row in items:
            # Before the first pin, a retired or rebound slot may be the
            # only indication that this historical video was private. Check
            # the physical owner before filtering rows by current video ID.
            owner = str(row.get("binding_canonical_id") or row.get("canonical_id"))
            video = row.get("catalog_id")
            if owner in slots:
                if not slots[owner]:
                    raise _Veto("inactive_private_owner")
                if slots[owner] != video:
                    raise _Veto("changed_private_video")
            if isinstance(video, str) and (video in private_ids or video in fresh_videos):
                seen_private.add(video)
    if not private and not seen_private:
        return {}
    if disputed & (seen_private | fresh_videos):
        raise _Veto("invalid_private_binding")
    if (
        not seen_private and manual_apple
        and all(t.raw_metadata.get("source_type") == "upload" for t in private)
        and _initial_upload_pairs(conn, scope, private, manual_apple)
    ):
        return {}
    remote = _owned_remote(conn, scope)
    if not remote or (
        remotes is not None and (rows is not None or scope in remotes)
        and remotes.get(scope) != remote
    ):
        raise _Veto("unowned_or_pending")
    if rows is None:
        uploads = _saved_handles(snapshots.get(scope), seen_private)
        videos = {row["catalog_id"] for row in snapshots[scope]}
    else:
        # A missing video is not a private deletion. Losing its checkpoint
        # would also release the peers' protection on the next pass.
        uploads = _fresh_handles(rows, private)
        if seen_private - set(uploads.values()):
            raise _Veto("missing_prior_video")
        videos = {t.catalog_id for t in rows}
    private_videos = set(uploads.values())
    owners = _private_owners(conn, private_videos)
    if len(owners) != len(private_videos):
        raise _Veto("no_unique_active_private_primary")
    if any(
        "canonical_id" in track.raw_metadata
        and track.raw_metadata["canonical_id"] != owners[track.catalog_id].current
        for track in private
    ):
        raise _Veto("invalid_fresh_owner")
    mapped = _mapped_items(conn, scope[9:], remote, uploads, owners, pins)
    live = "live:" + scope
    public = _claims(snapshots.get(scope), mapped, explicit=live in snapshots)
    if public is None:
        raise _Veto("invalid_public_receipt")
    if live in snapshots and _claims(snapshots[live], mapped, explicit=True) != public:
        raise _Veto("live_public_disagreement")
    _verify_splits(conn, owners, mapped, public)
    protected = {cid for item in mapped.values() for cid in (item.logical, item.binding)}
    if protected & blocked:
        raise _Veto("pending_review")
    # A second visible spelling could acquire a fresh occurrence under the
    # same owner. Neither an alias nor a pending decision can disambiguate it.
    others = videos - private_videos
    if any(
        status == "needs_review" or catalog in others
        for provider, status, catalog in _owner_bindings(conn, protected) if provider == "ytm"
    ):
        raise _Veto("competing_binding")
    if conn.execute("SELECT 1 FROM manual_exclusions LIMIT 1").fetchone():
        pairs = {(item.logical, item.binding) for item in mapped.values()}
        if any(group_exclusions(conn, {logical, binding}) for logical, binding in pairs):
            raise _Veto("excluded_pair")
    return mapped


def playlist_uploads(
    conn, scopes, private_ids, *, remotes=None, vetoes=None, manual_apple=None,
):
    """Return saved protections for unread scopes and check fresh reads against them.

    A None result holds the scope. Only a list of current tracks can prove
    membership. For offline replay, pass a dict to collect the first veto.
    """
    playlists = {
        name: rows for name, rows in scopes.items()
        if isinstance(name, str) and name.startswith("playlist:") and name[9:]
        and (isinstance(rows, list) or rows is None)
    }
    if not playlists:
        return {}
    # Cleared or inactive reservations can only veto an edit. A retained
    # raw video ID must never supply positive evidence of an active primary.
    slots = {}
    map_owners = set()
    disputed = disputed_private_videos(conn)
    private_ids = set(private_ids) | disputed
    for binding, owner, video, status, payload in conn.execute(
        """SELECT id,canonical_id,catalog_id,status,raw_json FROM track_provider_bindings
           WHERE provider='ytm' AND raw_json IS NOT NULL"""
    ):
        raw = load_json(payload)
        if not isinstance(raw, dict) or not _private_source(raw):
            continue
        reserved = video or raw.get("catalog_id") or raw.get("videoId")
        if _identifier(reserved):
            private_ids.add(reserved)
        # A merge may demote an upload to an alias alongside a public
        # primary. Its scoped map can still veto edits after a truncated
        # audit, but the alias must never act as a primary slot.
        map_owners.add(owner)
        original = raw.get("canonical_id")
        if _identifier(original):
            map_owners.add(original)
        if binding > 0:
            slots[owner] = video if status == "active" else None
    blocked = set().union(*pending_review_blocks(conn).values()) if private_ids else set()
    mapped_ids = _private_item_ids(conn, playlists, map_owners, private_ids, blocked)
    result = {}
    for name, rows in playlists.items():
        try:
            copies = _playlist_uploads(
                conn, name, rows, private_ids, slots, blocked, remotes,
                (manual_apple or {}).get(name), disputed,
            )
            # Check even an empty proof. A map alone cannot supply a missing
            # video, handle or owner to either the public or live checkpoint.
            if name in mapped_ids and mapped_ids[name] - {i.item_id for i in copies.values()}:
                raise _Veto("missing_private_occurrence")
        except _Veto as veto:
            if vetoes is not None:
                vetoes[name] = str(veto)
            result[name] = None
        else:
            if copies:
                result[name] = copies
    return result


def saved_playback_uploads(db, remote: str) -> set[tuple[str, str]]:
    """Corroborate a private play control against both saved occurrence receipts.

    These pairs are vetoes until the reader independently supplies the exact
    video, scoped handle and private type. The planner rechecks fresh rows.
    """
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        matches = conn.execute(
            "SELECT playlist_id FROM playlist_provider_map "
            "WHERE provider='ytm' AND provider_playlist_id=?", (remote,),
        ).fetchall()
        if len(matches) != 1:
            return set()
        scope = "playlist:" + matches[0][0]
        checkpoints = conn.execute(
            "SELECT snapshot_json,snapshot_hash FROM sync_snapshots WHERE provider='ytm' "
            "AND scope IN (?,?) AND latest_read_complete=1", (scope, "live:" + scope),
        ).fetchall()
        if len(checkpoints) != 2 or not all(_verified_audit(*row) for row in checkpoints):
            return set()
        prior = playlist_uploads(conn, {scope: None}, set(), remotes={scope: remote})
        return {(item.video, handle) for handle, item in (prior.get(scope) or {}).items()}


def shared_private_restrictions(conn, playlist: str) -> dict[str, dict[str, str]]:
    """Only independently validated, shared YTM pins can coexist with Apple proof."""
    scope = "playlist:" + playlist
    copies = playlist_uploads(conn, {scope: None}, private_video_owners(conn)).get(scope)
    return {
        str(item.item_id): item.restriction() for item in (copies or {}).values()
        if item.pinned and not item.local_only
    }
