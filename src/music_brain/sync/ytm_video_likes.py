"""Policy for incoming Liked Music rows, independent of playlist membership."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping

from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _catalog_hash, held_ytm_like_videos
from music_brain.matching.uploads import disputed_private_videos
from music_brain.matching.ytm_upload_inventory import _tokens
from music_brain.sync import ytm_like_evidence as evidence
from music_brain.sync.catalog_disappearance import _trusted_id
from music_brain.sync.fallback import private_like_vetoes
from music_brain.sync.snapshots import _like_payload
from music_brain.sync.ytm_pages import LikesRead, _like_occurrence, like_handle_digest

_UGC = "MUSIC_VIDEO_TYPE_UGC"
_PRIVATE = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"
_MUSIC = ("MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV", "MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC")
_LM_MARKERS = {
    "LM", "VLLM", "likes", "live:likes", "likeStatus", "like_receipt_unverified",
    "ytm_like_occurrence", "ytm_like_verified", "ytm_like_disputed", "ytm_occurrence_hash",
}


def verified_music_like(track: RemoteTrack, read) -> bool:
    """Require the exact LM rating and a positive song or official video label."""
    raw = track.raw_metadata
    kind = raw.get("videoType")
    return (
        isinstance(read, LikesRead) and read.verified(track) and not raw.get("ytm_like_disputed")
        and raw.get("videoId") == track.catalog_id
        and kind in _MUSIC and raw.get("musicVideoType", kind) == kind
        and raw.get("source_type") not in ("upload", "local")
    )


def is_ugc_video_like(track: RemoteTrack | Mapping) -> bool:
    """Only explicit user-video evidence counts. Personal uploads have their own checks."""
    if isinstance(track, RemoteTrack):
        if track.provider != "ytm":
            return False
        track = track.raw_metadata
    if not isinstance(track, Mapping) or track.get("provider", "ytm") != "ytm":
        return False
    raw = track.get("raw_metadata")
    parts = (track, raw) if isinstance(raw, Mapping) else (track,)
    if any(part.get("source_type") in ("upload", "local") for part in parts):
        return False
    kinds = [part.get(key) for part in parts for key in ("videoType", "musicVideoType")]
    return _UGC in kinds and _PRIVATE not in kinds


def _protected_receipts(conn, scope, handles):
    """Count every reservation before selecting exact, handle-free receipts."""
    snapshot = evidence._snapshot(conn, scope)
    rows = evidence._document(snapshot["snapshot_json"]) if snapshot else None
    if not isinstance(rows, list):
        return {}
    videos, owners = Counter(), Counter()
    pairs = {}
    for row in rows:
        if not isinstance(row, dict):
            return {}
        video, owner = row.get("catalog_id"), row.get("canonical_id")
        if not isinstance(video, str) or not isinstance(owner, str):
            return {}
        claims = row if row.keys() - evidence._ORDINARY else row.get("library_item_id")
        handles.update(_tokens(claims))
        videos[video] += 1
        owners[owner] += 1
        for key in ("binding_canonical_id", "logical_canonical_id"):
            if isinstance(row.get(key), str):
                owners[row[key]] += 1
        if (
            (row.keys() == evidence._ORDINARY or (
                scope == "likes" and row.keys() == evidence._ORDINARY | {"artist", "title"}
            ))
            and row["like_receipt_unverified"] is True
            and row["library_item_id"] is None and owner and owner == owner.strip()
        ):
            pairs[video, owner] = row
    return {key: row for key, row in pairs.items() if videos[key[0]] == owners[key[1]] == 1}


def _handle(value):
    return isinstance(value, str) and value and not any(c.isspace() or c in ":#" for c in value)


def _primary(conn, cid, video):
    """Require a single public primary for a song that is still liked."""
    slots = conn.execute(
        """SELECT * FROM track_provider_bindings
           WHERE provider='ytm' AND (canonical_id=? OR catalog_id=?)""", (cid, video),
    ).fetchall()
    liked = conn.execute(
        """SELECT 1 FROM tracks t JOIN likes l USING(canonical_id)
           WHERE t.canonical_id=? AND coalesce(t.source_type,'catalog')='catalog'
             AND t.local_file_path IS NULL AND l.is_liked=1 AND l.deleted_at IS NULL""", (cid,),
    ).fetchone()
    if len(slots) != 1 or not liked:
        return None
    slot = slots[0]
    raw = evidence._document(slot["raw_json"])
    if (
        slot["id"] <= 0 or slot["canonical_id"] != cid or slot["catalog_id"] != video
        or slot["status"] != "active"
        or not isinstance(raw, dict) or raw.get("catalog_id", raw.get("videoId")) != video
    ):
        return None
    return slot, raw


def _claimed_by_like(conn, handle):
    """Check the exact LM side of a pending loss, including a retained peer target."""
    for source, destination, cid, *fields in conn.execute(
        """SELECT 0,0,canonical_id,source_track_json,candidates_json,research_json
           FROM review_queue WHERE status!='resolved'
             AND (source_provider='ytm' OR target_provider='ytm')
           UNION ALL SELECT source='ytm' AND source_scope='likes',
             destination='ytm' AND destination_scope='likes',
             canonical_id,prior_json,observed_key,target_key
           FROM pending_removal_evidence WHERE source='ytm' OR destination='ytm'
           UNION ALL SELECT 0,1,r.canonical_id,NULL,NULL,r.target_json
           FROM shared_like_resolutions r JOIN likes l USING(canonical_id)
           WHERE r.destination='ytm' AND r.destination_scope='likes'
             AND r.target_json IS NOT NULL AND l.is_liked=0 AND l.deleted_at=r.resolved_at"""
    ):
        prior, observed, target = (
            evidence._document(raw) if raw is not None else () for raw in fields
        )
        for lm, data in ((source, prior), (destination, observed), (destination, target)):
            if data is None or lm and handle in _tokens(data):
                return True
        # A rejected peer removal stores the verified LM hash on the source
        # receipt. The YouTube video belongs to the destination keys alone.
        if (
            destination and isinstance(prior, list) and len(prior) == 1
            and isinstance(prior[0], dict) and prior[0].get("canonical_id") == cid
            and isinstance(token := prior[0].get("ytm_occurrence_hash"), str)
        ):
            for key in (observed, target):
                if (
                    isinstance(key, list) and len(key) == 4 and key[0] == cid
                    and isinstance(key[1], str) and _trusted_id("ytm", key[1])
                    and _like_occurrence(key[1], handle) == token
                ):
                    return True
    return conn.execute(
        """SELECT 1 FROM like_fallback_claims
           WHERE provider='ytm' AND scope='likes' AND library_item_id=?""", (handle,),
    ).fetchone() is not None


def _lm_claims(conn, tracks, read, handles):
    # Some callers pass just the verified sparse rows. Never use a second
    # occurrence, even one without a video type, to confirm the first.
    current = {}
    occurrences, digests = {}, defaultdict(list)
    for token, digest in getattr(read, "handles", None) or ():
        if digest:
            digests[digest].append(token)
    for key, in conn.execute(
        """SELECT m.provider_item_id FROM playlist_item_provider_map m
           JOIN playlist_items i ON i.id=m.playlist_item_id
           LEFT JOIN playlist_provider_map pm ON pm.playlist_id=i.playlist_id AND pm.provider='ytm'
           WHERE m.provider='ytm' AND (m.provider_item_id GLOB 'LM:*'
             OR m.provider_item_id GLOB 'VLLM:*' OR pm.provider_playlist_id IN ('LM','VLLM'))"""
    ):
        handles.add(key.rpartition(":")[2].partition("#")[0])
    for track in tracks:
        if not isinstance(track, RemoteTrack) or track.provider != "ytm":
            continue
        video, raw = track.catalog_id, track.raw_metadata
        handles.add(track.library_item_id)
        handles.update(_tokens(raw))
        token = raw.get("ytm_like_occurrence")
        if isinstance(token, str) and track.library_item_id is None and (
            read is None or read.verified(track)
        ):
            occurrences[token] = None if token in occurrences else video
        current[video] = None if video in current else track
    return current, occurrences, digests


def _playlist_handle(conn, video, handle, saved, handles, occurrences, digests):
    """A stored playlist locator is never a Like locator, even on its own video."""
    if handle is None:
        return True
    if (
        not _handle(handle) or saved.get("library_item_id") != handle
        or handle in handles or _like_occurrence(video, handle) in occurrences
    ):
        return False
    # A different video may have a raw-only LM control with the same spelling.
    # Require its exact scope and video. Neither occurrence supplies a Like handle.
    tokens = digests.get(like_handle_digest(handle), ())
    if tokens:
        other = occurrences.get(tokens[0])
        if (
            len(tokens) != 1 or not other or other == video
            or tokens[0] != _like_occurrence(other, handle)
        ):
            return False
    if _claimed_by_like(conn, handle):
        return False
    # Reuse on other playlists is ordinary, including after a playlist disappears.
    # An explicit LM map or LM evidence on any slot with this handle still vetoes.
    for payload, in conn.execute(
        """SELECT raw_json FROM track_provider_bindings
           WHERE provider='ytm' AND library_item_id=? AND raw_json IS NOT NULL""", (handle,),
    ):
        data = evidence._document(payload)
        if not isinstance(data, dict) or not _LM_MARKERS.isdisjoint(_tokens(data)):
            return False
    return True


def _existing_protected_likes(conn, tracks, candidates, *, audit, omitted):
    """Recognize a prior positive only. The marker still vetoes loss and retry proof."""
    from music_brain.matching.matcher import _clock_conflict

    read = getattr(tracks, "ytm_read", None)
    if read is not None and (
        not isinstance(read, LikesRead) or read.traversal_verified is not True
        or read.missing_video_ids or getattr(tracks, "ytm_parse_failures", 0)
    ):
        return {}
    handles = set()
    live = _protected_receipts(conn, "live:likes", handles)
    public = _protected_receipts(conn, "likes", handles)
    pairs = live.keys() & public.keys()
    if not pairs:
        return {}
    blocked, disputed = evidence._blocked(conn)
    blocked.update(private_like_vetoes(conn))
    disputed.update(disputed_private_videos(conn), getattr(tracks, "ytm_rating_targets", ()))
    current, occurrences, digests = _lm_claims(conn, tracks, read, handles)
    existing = {}
    for video, owner in sorted(pairs):
        if video in disputed or owner in blocked:
            continue
        missing = audit and omitted is not None and video not in current
        if not missing and video not in candidates:
            continue
        if not _trusted_id("ytm", video) or not (binding := _primary(conn, owner, video)):
            continue
        slot, saved = binding
        track = current.get(video)
        if missing:
            # The audit saved the provider's credits. A canonical display label
            # can describe a different service and cannot fill an LM omission.
            receipt = public[video, owner]
            artist = receipt.get("artist", saved.get("artist"))
            title = receipt.get("title", saved.get("title"))
            album = saved.get("album", "")
            if not all(isinstance(v, str) for v in (artist, title, album)):
                continue
            track = RemoteTrack(
                provider="ytm", catalog_id=video, artist=artist, title=title, album=album,
                raw_metadata={"retained_coverage": True},
            )
        if not track or track.library_item_id is not None:
            continue
        raw = track.raw_metadata
        unlabeled = not raw.get("videoType") and not raw.get("musicVideoType")
        if unlabeled:
            if saved.get("media") != "video":
                continue
        elif (
            raw.get("videoType") != _UGC or raw.get("musicVideoType", _UGC) != _UGC
            or not audit and raw.get("ytm_like_verified") is not True
            or read is not None and not read.verified(track)
        ):
            continue
        if not missing and (
            raw.get("videoId") != video or not evidence._public(raw, owner, video, None)
            or raw.get("playlistSetVideoId") is not None or raw.get("copy_conflict")
        ):
            continue
        handle = slot["library_item_id"]
        label = evidence._Label(*(evidence._literal(v) for v in (
            track.artist, track.title, track.album,
        )))
        if (
            not evidence._label_agrees(raw, label)
            or not _playlist_handle(conn, video, handle, saved, handles, occurrences, digests)
            or not evidence._label_agrees(public[video, owner], label)
            or any(
                not evidence._public(part, owner, video, handle)
                or not evidence._label_agrees(part, label)
                or part.get("playlistSetVideoId") not in (None, handle)
                or _clock_conflict(track, part.get("duration_ms"))
                or track.explicit is not None and part.get("explicit") not in (None, track.explicit)
                or part.get("media", "video") != "video" or part.get("copy_conflict")
                or any(part.get(k) not in (None, _UGC) for k in ("videoType", "musicVideoType"))
                for part in (saved, saved.get("raw_metadata", {}), saved.get("attributes", {}))
            )
        ):
            continue
        # No new destination or interrupted write may depend on this exception.
        if not conn.execute(
            """SELECT 1 FROM track_provider_bindings WHERE canonical_id=:owner
                 AND provider!='ytm' AND status='active'
               UNION ALL SELECT 1 FROM pending_like_writes WHERE canonical_id=:owner
                 OR (provider='ytm' AND (catalog_id=:video OR library_item_id=:handle))
               UNION ALL SELECT 1 FROM pending_like_sources WHERE provider='ytm'
                 AND (physical_catalog_id=:video OR library_item_id=:handle
                      OR binding_canonical_id=:owner)
               UNION ALL SELECT 1 FROM pending_like_aliases WHERE alias_id=:owner
               UNION ALL SELECT 1 FROM pending_like_catalogs WHERE catalog_hash=:digest LIMIT 1""",
            dict(owner=owner, video=video, handle=handle, digest=_catalog_hash("ytm", video)),
        ).fetchone():
            existing[video] = owner
            if missing:
                omitted.append(track)
    return existing


def _prior_likes(conn):
    prior = _like_payload(conn, "ytm", "live:likes")
    if prior is None:
        prior = _like_payload(conn, "ytm", "likes")
    return prior or ()


def unverified_video_receipts(conn, tracks, *, prior=None):
    """Carry only a veto for a prior video. No new binding or Like comes from this read."""
    read = getattr(tracks, "ytm_read", None)
    unproven = {
        t.catalog_id for t in tracks or ()
        if isinstance(t, RemoteTrack) and t.provider == "ytm"
        and t.raw_metadata.get("source_type") not in ("upload", "local")
        and _PRIVATE not in (t.raw_metadata.get("videoType"), t.raw_metadata.get("musicVideoType"))
        and not verified_music_like(t, read)
    }
    if not unproven:
        return {}
    if prior is None:
        prior = _prior_likes(conn)
    marked = {
        (r["catalog_id"], r["canonical_id"]) for r in prior
        if isinstance(r, dict) and r.get("like_receipt_unverified") is True
        and isinstance(r.get("catalog_id"), str) and r["catalog_id"] in unproven
        and isinstance(r.get("canonical_id"), str)
    }
    if not marked:
        return {}
    return {
        video: owner for video, owner in conn.execute(
            """SELECT catalog_id,canonical_id FROM track_provider_map WHERE provider='ytm'
               AND catalog_id IN (SELECT value FROM json_each(?)) AND status='active'
               AND CASE WHEN json_valid(raw_json)
                   THEN json_extract(raw_json,'$.media') END='video'""",
            (json.dumps([v for v, _ in marked]),),
        ) if (video, owner) in marked
    }


def held_ugc_like_ids(
    conn, tracks, *, audit=False, preserved=None, omitted=None,
) -> frozenset[str]:
    """Grandfather an existing physical Like, never a catalog or playlist binding alone."""
    if not tracks and omitted is None:
        return frozenset()
    vetoes = held_ytm_like_videos(conn)
    videos, untyped = set(), set()
    for track in tracks:
        if not isinstance(track, RemoteTrack) or track.provider != "ytm":
            continue
        raw = track.raw_metadata
        if is_ugc_video_like(track):
            videos.add(track.catalog_id)
        elif (
            track.catalog_id in vetoes and raw.get("source_type") not in ("upload", "local")
            and raw.get("videoType") != _PRIVATE
            and (
                raw.get("ytm_like_disputed")
                or not any(raw.get(k) in _MUSIC for k in ("videoType", "musicVideoType"))
            )
        ):
            # Neither a missing label nor an unverified live rating resolves
            # a hold. Unrelated songs keep the ordinary import behavior.
            videos.add(track.catalog_id)
        elif audit and not raw.get("videoType") and not raw.get("musicVideoType"):
            untyped.add(track.catalog_id)
    prior = _prior_likes(conn) if videos or untyped else None
    if preserved is not None:
        # An audit needs both receipts for UGC or an absent label. Other
        # positives keep their ordinary membership, but cannot lift the veto.
        unproven = unverified_video_receipts(conn, tracks, prior=prior)
        videos.update(untyped.intersection(unproven))
        preserved.update((v, owner) for v, owner in unproven.items() if v not in videos)
    if not videos and omitted is None:
        return frozenset()
    # Re-reading a stale or reassigned ID cannot supply the very binding
    # that would turn it into a saved Like. Preserve the physical owner.
    owners = dict(conn.execute(
        """SELECT catalog_id,canonical_id FROM track_provider_bindings
           WHERE provider='ytm' AND status='active'
             AND catalog_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(videos)),),
    ))
    candidates = set()
    for row in prior or ():
        if not isinstance(row, dict) or not isinstance(video := row.get("catalog_id"), str):
            continue
        owner = owners.get(video)
        if not owner or owner != row.get("binding_canonical_id", row.get("canonical_id")):
            continue
        if not row.get("like_receipt_unverified"):
            videos.discard(video)
        elif row["like_receipt_unverified"] is True and video not in vetoes:
            candidates.add(video)
    if candidates or omitted is not None:
        existing = _existing_protected_likes(
            conn, tracks, candidates, audit=audit, omitted=omitted,
        )
        videos.difference_update(existing)
        if preserved is not None:
            preserved.update(existing)
    return frozenset(videos)
