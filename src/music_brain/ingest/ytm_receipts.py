"""Protect YouTube Likes and proven private playlist occurrences across full audits."""

import json
from collections import Counter
from itertools import chain

from music_brain.db import utcnow
from music_brain.ingest.snapshots import (
    _json_items,
    _write_snapshot,
    held_ytm_like_owners,
    held_ytm_like_videos,
)
from music_brain.ingest.ytm import _UPLOAD, _playlist_private_signal
from music_brain.matching.matcher import _private_source
from music_brain.matching.uploads import disputed_private_videos, remember_disputed_videos
from music_brain.sync import ytm_private as private
from music_brain.sync.snapshots import load_json
from music_brain.sync.ytm_pages import like_rating_veto
from music_brain.sync.ytm_video_likes import held_ugc_like_ids


def _claims(rows, mapped, *, live):
    # An audit-only row can lack a saved handle if its explicit item ID
    # identifies the scoped map. Never accept the reader's pair-only guess.
    claims = private._claims(rows, mapped, explicit=live)
    if not claims:
        return None
    ids = Counter()
    for row in rows:
        value = row.get("item_id")
        if isinstance(value, str) and value.isdecimal() and len(value) <= 19:
            value = int(value)
        if isinstance(value, int | float):
            ids[value] += 1
    for handle, (pos, _, _) in claims.items():
        item_id = mapped[handle].item_id
        if (
            rows[pos].get("position") != pos
            or ids[item_id] != 1
            or str(rows[pos].get("item_id")) != str(item_id)
        ):
            return None
    return claims


def _receipts(conn, scope, playlist, mapped):
    if not mapped or not playlist.is_owner:
        return None
    snapshots = {
        name: _json_items(payload)
        for name, payload in conn.execute(
            """SELECT scope,snapshot_json FROM sync_snapshots
               WHERE provider='ytm' AND scope IN (?,?)""",
            (scope, "live:" + scope),
        )
    }
    saved = snapshots[scope]
    live = snapshots.get("live:" + scope)
    claims = _claims(saved, mapped, live=live is not None)
    if not claims:
        return None
    if live is None:
        # This audit is still the diff baseline, even if peers already have
        # live checkpoints. A prepend can mask a loss, including one duplicate.
        # Older audits may not have saved handles, so check counts as well.
        if not Counter(row["catalog_id"] for row in saved) <= Counter(
            t.catalog_id for t in playlist.tracks
        ):
            return None
        if not Counter(
            (row["catalog_id"], row["library_item_id"]) for row in saved
            if row.get("library_item_id")
        ) <= Counter((t.catalog_id, t.library_item_id) for t in playlist.tracks):
            return None
    else:
        # Routine compares private positions across both checkpoints. Let it
        # reconcile edits before moving either side. Even adding audit labels
        # to a pinned checkpoint would cause an unnecessary routine rebuild.
        if (
            any(copy.pinned for copy in mapped.values())
            or _claims(live, mapped, live=True) != claims
        ):
            return None
        if [(t.catalog_id, t.library_item_id) for t in playlist.tracks] != [
            (row.get("catalog_id"), row.get("library_item_id")) for row in live
        ]:
            return None
    fields = {"item_id", "canonical_id"} | private._RECEIPT
    result = {}
    for handle, (pos, _, _) in claims.items():
        row = saved[pos]
        result[mapped[handle].provider_item_id] = {k: row[k] for k in fields & row.keys()}
    return result


def _prior_videos(conn, candidates):
    """Both checkpoints and pins can veto promotion, even on an unread playlist."""
    videos = set()
    protected = set()
    pinned = set()

    def retain(row, *, pin=False):
        video = row.get("catalog_id")
        if isinstance(video, str) and video:
            videos.add(video)
            if pin:
                pinned.add(video)
            if video in candidates:
                # These are deletion vetoes only. Even a matching item ID
                # cannot supply a missing physical binding.
                protected.update(
                    cid for cid in (row.get("canonical_id"), row.get("binding_canonical_id"))
                    if isinstance(cid, str) and cid
                )

    for payload, in conn.execute(
        """SELECT snapshot_json FROM playlists p CROSS JOIN sync_snapshots s
           WHERE p.sync_mode!='from_ytm' AND s.provider='ytm'
             AND s.scope IN ('playlist:'||p.playlist_id, 'live:playlist:'||p.playlist_id)"""
    ):
        for row in _json_items(payload) or ():
            retain(row)
    for payload, in conn.execute(
        """SELECT json_extract(provider_item_meta_json,'$.ytm_private')
           FROM playlist_items JOIN playlists USING(playlist_id)
           WHERE sync_mode!='from_ytm' AND CASE WHEN json_valid(provider_item_meta_json)
             THEN json_type(provider_item_meta_json,'$.ytm_private.catalog_id')='text' END"""
    ):
        retain(json.loads(payload), pin=True)
    return videos, protected, pinned


def _consistent_video(payload, owner, video, *, alias, handle=None):
    """A private alias explains only its own identity, never a disputed sibling."""
    from music_brain.matching.ytm_upload_inventory import _load

    if payload is None:
        return not alias
    try:
        raw = _load(payload)
    except (ValueError, RecursionError):
        return False
    if not isinstance(raw, dict):
        return False
    if alias:
        if raw.get("source_type") != "upload":
            return False
    # The inventory accepts identities in raw_metadata, attributes and
    # playParams. An additional copy anywhere can contradict the video but
    # can never stand in for the explicit marker on the binding itself.
    pending = [raw]
    while pending:
        part = pending.pop()
        if isinstance(part, list):
            pending.extend(part)
            continue
        if not isinstance(part, dict):
            continue
        if (
            part.get("provider", "ytm") != "ytm"
            or part.get("canonical_id", owner) != owner
            or any(
                part.get(k, video) != video
                for k in ("catalog_id", "catalogId", "videoId", "video_id")
            )
            or any(
                k in part and not isinstance(part[k], dict)
                for k in ("raw_metadata", "attributes", "playParams")
            )
            or any(part.get(k) for k in (
                "binding_canonical_id", "logical_canonical_id", "representation", "group_id",
                "ytm_private_disputed", "ytm_swap_projected", "ytm_video_swap",
                "is_local", "local_file_path", "retained_coverage", "removal_unverified",
            ))
            or part.get("source_type") not in (None, "upload" if alias else "catalog")
        ):
            return False
        kind = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
        if alias:
            if (
                any(part.get(k, handle) != handle for k in ("library_item_id", "setVideoId"))
                or any(part.get(k) not in (None, kind) for k in ("videoType", "musicVideoType"))
                or (part.get("isPrivate") is not None and part["isPrivate"] is not True)
                or (
                    part.get("album_id")
                    and "FEmusic_library_privately_owned_" not in str(part["album_id"])
                )
            ):
                return False
        elif part.get("musicVideoType") == kind or not private._public_identity(part, owner, video):
            return False
        pending.extend(part.values())
    return True


def _inherited_uploads(conn, prior_disputes):
    """Separate an owner's upload label from an explicitly marked private alias."""
    inherited = set()
    private_alias_owners = set()
    disputed = set()
    for video, owner, binding, raw, handle in conn.execute(
        """SELECT catalog_id,canonical_id,id,raw_json,library_item_id
           FROM track_provider_bindings JOIN tracks USING(canonical_id)
           WHERE provider='ytm' AND status='active' AND source_type='upload'
             AND catalog_id!=''"""
    ):
        inherited.add(video)
        if binding > 0:
            continue
        if video in prior_disputes or not _consistent_video(
            raw, owner, video, alias=True, handle=handle
        ):
            disputed.add(owner)
        else:
            private_alias_owners.add(owner)
    return inherited, private_alias_owners - disputed


def _guard_video_likes(conn, dump, private_videos, protected, frozen):
    """Filter only the matcher's view, leaving the provider backup and counts intact."""
    prior = held_ytm_like_videos(conn)
    raw = dump.raw_backup.get("liked_songs")
    rows = raw.get("tracks") if isinstance(raw, dict) else raw
    count = raw.get("trackCount") if isinstance(raw, dict) else None
    # held_ugc_like_ids keeps ambiguous sightings held even on a full read.
    # A short page or missing ID also protects videos we didn't see.
    partial = not dump.favorites_complete or isinstance(rows, list) and (
        count not in (None, len(rows))
        or any(not isinstance(r, dict) or not r.get("videoId") for r in rows)
    )
    preserved, omitted = {}, []
    held = held_ugc_like_ids(
        conn, dump.liked_tracks, audit=True, preserved=preserved,
        omitted=omitted if partial else None,
    )
    held = set(held) - private_videos - {""}
    for video in private_videos | prior:
        preserved.pop(video, None)
    if preserved and isinstance(rows, list):
        # A skipped upload is not a gap. The decoder also omits negative ratings.
        missing = {t.catalog_id for t in omitted}
        for item in rows:
            if not isinstance(item, dict) or not isinstance(video := item.get("videoId"), str):
                continue
            if video in missing:
                preserved.pop(video, None)
            elif video in preserved and like_rating_veto(item):
                held.add(video)
                del preserved[video]
    if prior and partial:
        held.update(prior.difference(t.catalog_id for t in dump.liked_tracks))
    if held != prior:
        if held:
            _write_snapshot(
                conn, "ytm", "held:likes", {"videos": sorted(held)}, utcnow(), fresh=False,
            )
        else:
            conn.execute("DELETE FROM sync_snapshots WHERE provider='ytm' AND scope='held:likes'")
    # An audit has no live rating proof. Keep the exact owner and its original
    # playlist binding, and pass the deletion veto through the audit serializer.
    frozen.update({("ytm", video): owner for video, owner in preserved.items()})
    if not held and not preserved:
        return dump
    protected.update(held_ytm_like_owners(conn, held))
    return dump.model_copy(update={
        "liked_tracks": [
            t.model_copy(update={"raw_metadata": dict(t.raw_metadata, removal_unverified=True)})
            if t.catalog_id in preserved else t
            for t in chain(dump.liked_tracks, (r for r in omitted if r.catalog_id in preserved))
            if t.catalog_id not in held
        ],
    })


def remember_held_video_negatives(conn, tracks):
    """Retain a playback veto even when a playlist independently supplied the binding."""
    held = held_ytm_like_videos(conn)
    if not held:
        return
    unavailable = {
        t.catalog_id for t in tracks if t.catalog_id in held
        and t.raw_metadata.get("is_playable") is False
        and t.raw_metadata.get("videoId", t.catalog_id) == t.catalog_id
    }
    if unavailable:
        from music_brain.sync.live_plan import _remember_unavailable_likes

        _remember_unavailable_likes(conn, {"ytm": unavailable})


def _incomplete_private_videos(dump):
    """Only an explicit video ID can carry a veto out of rejected membership."""
    videos = {
        t.catalog_id
        for p in dump.playlists if not p.tracks_complete
        for t in p.tracks
        if t.catalog_id and t.raw_metadata.get("videoId", t.catalog_id) == t.catalog_id
        and _private_source(t.raw_metadata)
    }
    for entry in dump.raw_backup.get("playlist_tracks", []):
        if not isinstance(entry, dict) or entry.get("tracks_complete") is not False:
            continue
        # The parser derives videoType from the first menu, losing contrary
        # labels from playback, title and other controls on the same video.
        vetoes = entry.get("private_video_vetoes")
        if isinstance(vetoes, list):
            videos.update(v for v in vetoes if isinstance(v, str) and v and v == v.strip())
        foreign = entry.get("foreign_upload_menus")
        for position, row in enumerate(entry.get("tracks") or ()):
            if not isinstance(row, dict):
                continue
            video = row.get("videoId")
            if (
                isinstance(foreign, dict) and foreign.get(str(position)) == video
                and row.get("videoType") == _UPLOAD
            ):
                # Only this field came from another video. A separate copy,
                # album, or playback marker can still veto this video.
                row = dict(row, videoType=None)
            if isinstance(video, str) and video.strip() and (
                _playlist_private_signal(row) or _private_source(row)
            ):
                videos.add(video.strip())
    return videos


def _observed_private(dump, playlists):
    return {
        track.catalog_id
        for track in chain(
            dump.liked_tracks, dump.extra_library_tracks,
            *(p.tracks for p in playlists if p.tracks_complete),
        )
        if _private_source(track.raw_metadata)
    }


def _returning_scopes(conn, returning):
    """Check history at a proposed destination without treating it as an owned copy."""
    if not returning:
        return {}
    return dict(conn.execute(
        """SELECT r.key,'playlist:'||r.value FROM json_each(?) r
           WHERE EXISTS (SELECT 1 FROM sync_snapshots s WHERE s.provider='ytm'
               AND s.scope IN ('playlist:'||r.value,'live:playlist:'||r.value))
             OR EXISTS (SELECT 1 FROM playlist_items i
               LEFT JOIN playlist_item_provider_map m
                 ON m.playlist_item_id=i.id AND m.provider='ytm'
               WHERE i.playlist_id=r.value AND (m.id IS NOT NULL
                 OR instr(i.provider_item_meta_json,'"ytm_private"')
                 OR CASE WHEN json_valid(i.provider_item_meta_json)
                      THEN json_extract(i.provider_item_meta_json,'$.provider')='ytm' END))""",
        (json.dumps(returning),),
    ))


def _unchanged_public_read(conn, scope, tracks):
    """Only unchanged membership can accompany a return with missing item maps."""
    fresh = [(t.catalog_id, t.library_item_id) for t in tracks]
    audit = False
    for name, raw, complete in conn.execute(
        """SELECT scope,snapshot_json,latest_read_complete FROM sync_snapshots
           WHERE provider='ytm' AND scope IN (?,?)""", (scope, "live:" + scope),
    ):
        rows = _json_items(raw)
        if not complete or rows is None or fresh != [
            (row.get("catalog_id"), row.get("library_item_id")) for row in rows
        ]:
            return False
        audit |= name == scope
    return audit


def _reserve_disputes(conn, unverified, bindings):
    remember_disputed_videos(conn, unverified)
    for binding in bindings:
        table = "track_provider_map" if binding > 0 else "track_provider_aliases"
        conn.execute(
            f"""UPDATE {table} SET raw_json=json_set(
                    CASE WHEN raw_json IS NULL THEN '{{}}'
                         WHEN json_valid(raw_json) AND json_type(raw_json)='object' THEN raw_json
                         ELSE json_object('prior_raw_json',raw_json) END,
                    '$.ytm_private_disputed',json('true'))
                WHERE id=?""",
            (abs(binding),),
        )


def guard_ytm_import(conn, dump, *, returning=None):
    """Freeze scoped proof before the audit can change bindings or item maps."""
    missing_maps = {
        "playlist:" + pid for pid, in conn.execute(
            """SELECT DISTINCT i.playlist_id FROM playlist_items i
               LEFT JOIN playlist_item_provider_map m
                 ON m.playlist_item_id=i.id AND m.provider='ytm'
               WHERE i.deleted_at IS NULL AND m.id IS NULL
                 AND CASE WHEN json_valid(i.provider_item_meta_json)
                      THEN json_extract(i.provider_item_meta_json,'$.provider')='ytm' END"""
        )
    }
    # Losing ownership changes an ordinary playlist to ignored. Keep checking
    # its private history and missing maps on every read. Only a current owner
    # can refresh a private receipt, while public followed copies still refresh.
    scopes = {
        remote: "playlist:" + pid
        for remote, pid, mode in conn.execute(
            """SELECT provider_playlist_id,playlist_id,sync_mode FROM playlist_provider_map
               JOIN playlists USING(playlist_id) WHERE provider='ytm'"""
        )
        if mode != "from_ytm" or "playlist:" + pid in missing_maps
    }
    detached = _returning_scopes(conn, returning)
    scopes.update(detached)
    reads = {
        scopes[p.provider_playlist_id]: p.tracks
        for p in dump.playlists
        if p.tracks_complete and p.provider_playlist_id in scopes
    }
    # Only independently usable rows may participate in matching.
    observed_private = _observed_private(dump, dump.playlists)
    # Never reparse a rejected occurrence as a track. Even an invalid handle
    # can accompany a credible privacy warning. Independent private evidence
    # still follows the normal receipt checks.
    veto_only = _incomplete_private_videos(dump) - observed_private
    prior_disputes = disputed_private_videos(conn)
    candidates = observed_private | prior_disputes | veto_only
    # The matcher can inherit privacy from an upload owner even when both
    # the saved binding and the current video omit the label. Protect both
    # ends of that receipt on the first audit, before matching prunes peers.
    inherited, private_alias_owners = _inherited_uploads(conn, prior_disputes)
    saved, protected, pinned = _prior_videos(conn, candidates | inherited)
    inherited &= saved
    inherited_only = inherited - candidates - pinned
    candidates.update(inherited)
    unverified = (observed_private & saved) | veto_only
    current = {track.catalog_id for tracks in reads.values() for track in tracks}
    # A missing binding must stay missing. Otherwise rediscovery can supply
    # the very owner needed to validate a previously disputed receipt.
    frozen: dict[tuple[str, str], str | None] = {
        ("ytm", video): None for video in unverified | prior_disputes
    }
    mark_bindings = []
    provisional = {}
    for video, owner, payload, binding in conn.execute(
        """SELECT catalog_id,canonical_id,raw_json,id
           FROM track_provider_bindings
           WHERE provider='ytm' AND status='active' AND catalog_id IS NOT NULL"""
    ):
        raw = load_json(payload)
        reserved = video in prior_disputes or video in veto_only or (
            video in candidates and video in saved
        )
        if reserved:
            frozen["ytm", video] = owner
        if isinstance(raw, dict) and _private_source(raw):
            candidates.add(video)
            # A split's original owner is evidence even if its playlist is unread.
            if (
                reserved or video in current or video in saved
                or raw.get("canonical_id", owner) != owner
                or raw.get("ytm_private_disputed")
            ):
                frozen["ytm", video] = owner
                # An old private marker can veto publication even when this
                # audit omits the label. Keep the original document intact.
                if raw.get("source_type") != "upload" or raw.get("ytm_private_disputed"):
                    unverified.add(video)
                else:
                    unverified.discard(video)
        elif reserved:
            # A separately marked upload alias can explain the owner's label.
            # Keep the primary frozen and its receipts protected, but don't
            # turn inheritance alone into a permanent dispute on that video.
            if (
                binding > 0 and video in inherited_only and owner in private_alias_owners
                and _consistent_video(payload, owner, video, alias=False)
            ):
                continue
            # This observation can veto edits after omission or relabeling,
            # but cannot certify that the old receipt was a private upload.
            unverified.add(video)
            mark_bindings.append(binding)
        elif video in observed_private:
            provisional[video] = (owner, binding)
    # Missing and inactive slots carry no writable binding. A later public
    # spelling must still be reserved, even on a different scope.
    _reserve_disputes(conn, unverified, mark_bindings)
    proof = private.playlist_uploads(conn, reads, candidates)
    # An empty or shortened audit can omit a mapped upload's last video
    # label. Its local ID can veto a refresh, never identify a video.
    proven = {copy.item_id for copies in proof.values() if copies for copy in copies.values()}
    for scope, item_id in conn.execute(
        """SELECT r.value,i.id FROM json_each(?) r
           CROSS JOIN playlist_items i ON i.playlist_id=substr(r.value,10)
           JOIN tracks t USING(canonical_id)
           CROSS JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='ytm'
           WHERE i.deleted_at IS NULL AND t.source_type='upload'""",
        (json.dumps(list(reads)),),
    ):
        if item_id not in proven:
            proof[scope] = None
    receipts = {}
    playlists = []
    for playlist in dump.playlists:
        remote = playlist.provider_playlist_id
        scope = scopes.get(remote)
        if scope in missing_maps and playlist.tracks_complete:
            # The normal planner may restore a public playlist's own link.
            # Never fabricate an occurrence map from its old audit metadata,
            # duplicate the physical rows, or replace either checkpoint.
            if (
                remote in detached and scope not in proof
                and _unchanged_public_read(conn, scope, playlist.tracks)
            ):
                receipts[scope[9:], remote] = None
                playlist = playlist.model_copy(update={"tracks": []})
            else:
                playlist = playlist.model_copy(update={"tracks_complete": False})
        elif scope in proof and playlist.tracks_complete:
            prior = _receipts(conn, scope, playlist, proof[scope])
            if prior:
                receipts[scope[9:], remote] = prior
            else:
                # Keep both the old map and the raw checkpoint. Dropping a bad
                # item_id can make a later reader accept a weaker locator.
                playlist = playlist.model_copy(update={"tracks_complete": False})
        if not playlist.tracks_complete and playlist.tracks:
            # _collect merges every track even when the scope is incomplete.
            playlist = playlist.model_copy(update={"tracks": []})
        playlists.append(playlist)
    # Receipt checks can reject a page that passed traversal. Only a
    # surviving private observation can support an exception for a Like.
    rejected = observed_private - _observed_private(dump, playlists)
    veto_only.update(rejected)
    newly_disputed = {video for video in rejected if ("ytm", video) not in frozen}
    if newly_disputed:
        for video in newly_disputed:
            frozen["ytm", video] = provisional[video][0] if video in provisional else None
        _reserve_disputes(conn, newly_disputed, [
            provisional[video][1] for video in newly_disputed if video in provisional
        ])
    # An omission can detach the provider map without retiring the physical
    # items. Losing their owners in orphan cleanup would cascade-delete the
    # only scoped handles available to check a later return.
    complete = [p.provider_playlist_id for p in playlists if p.tracks_complete]
    protected.update(owner for owner, in conn.execute(
        """SELECT DISTINCT i.canonical_id FROM playlist_items i
           LEFT JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id AND m.provider='ytm'
           LEFT JOIN playlist_provider_map p ON p.playlist_id=i.playlist_id AND p.provider='ytm'
           WHERE i.deleted_at IS NULL AND (p.provider_playlist_id IS NULL
                  OR p.provider_playlist_id NOT IN (SELECT value FROM json_each(?)))
             AND (m.id IS NOT NULL OR CASE WHEN json_valid(i.provider_item_meta_json)
                  THEN json_extract(i.provider_item_meta_json,'$.provider')='ytm' END)""",
        (json.dumps(complete),),
    ))
    # A rejected upload can veto publication, but neither that sighting nor
    # its persistent dispute marker can exempt a UGC Like from the hold.
    private_likes = candidates.difference(veto_only, prior_disputes, unverified)
    dump = _guard_video_likes(conn, dump, private_likes, protected, frozen)
    return dump.model_copy(update={"playlists": playlists}), frozen, receipts, protected


def refresh_owners(conn, playlist_id, playlist, receipts, desired):
    """Keep pre-live ownership. A deleted or foreign item can still reserve a key."""
    if receipts is None:
        return None
    if not any(t.raw_metadata.get("source_type") == "upload" for t in playlist.tracks):
        return desired
    refreshed = [
        (key, position, receipts[key]["canonical_id"] if key in receipts else cid, added)
        for key, position, cid, added in desired
    ]
    wanted = {
        key: cid
        for key, pos, cid, _ in refreshed
        if playlist.tracks[pos].raw_metadata.get("source_type") == "upload"
    }
    if conn.execute(
        """SELECT 1 FROM json_each(?) wanted
           CROSS JOIN playlist_item_provider_map m
             ON m.provider='ytm' AND m.provider_item_id=wanted.key
           JOIN playlist_items i ON i.id=m.playlist_item_id
           WHERE i.deleted_at IS NOT NULL OR i.playlist_id!=? OR i.canonical_id!=wanted.value
           LIMIT 1""",
        (json.dumps(wanted), playlist_id),
    ).fetchone():
        return None
    return refreshed
