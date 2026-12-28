"""Local recording equivalence and explicit, single-hop provider fill-ins."""

import json
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping
from typing import Any

from music_brain.constants import PROVIDERS
from music_brain.db import Database, utcnow
from music_brain.ingest.models import valid_library_song_id
from music_brain.matching.guards import (
    ReviewConflict,
    ReviewRejected,
    TrackNotFound,
    _merge_job_lock,
)

type State = dict[str, Any]

# Shared by the Library filter and review badges. Scope to active physical
# bindings, including aliases. A catalog release can own a private copy.
YTM_UPLOAD_BINDING = """
    provider = 'ytm' AND trim(catalog_id, ' ' || char(9) || char(10) || char(13)) != ''
    AND CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.source_type')='upload' END
"""


def _idle(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
        raise ReviewConflict("A sync or audit is running. Retry after the run.")


def _members(conn: sqlite3.Connection, ids: Collection[str]) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT m.*, g.revision FROM recording_group_members m
        JOIN recording_groups g USING(group_id)
        WHERE group_id IN (SELECT group_id FROM recording_group_members
                           WHERE canonical_id IN (SELECT value FROM json_each(?)))
        ORDER BY fallback_rank, canonical_id
    """,
        (json.dumps(sorted(ids)),),
    ).fetchall()


def _validate_tracks(conn: sqlite3.Connection, ids: Collection[str]) -> None:
    rows = conn.execute(
        "SELECT source_type FROM tracks WHERE canonical_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(ids)),),
    ).fetchall()
    if len(rows) != len(ids):
        raise TrackNotFound("Track not found.")
    if any(r["source_type"] not in {None, "catalog", "upload"} for r in rows):
        raise ReviewConflict("Local files cannot be linked.")


def group_track_ids(conn: sqlite3.Connection, *ids: str) -> set[str]:
    return {*ids, *(m["canonical_id"] for m in _members(conn, ids))}


# Probe the two owner indexes directly. Filtering the UNION view after a join
# can materialize both entire catalogs per review candidate or lookup checkpoint.
_OWNER_IDENTITIES = """
    SELECT o.owner, m.provider, m.catalog_id
    FROM owners o CROSS JOIN track_provider_map m USING(canonical_id)
    WHERE m.status='active' AND m.catalog_id != ''
    UNION ALL
    SELECT o.owner, a.provider, a.catalog_id
    FROM owners o CROSS JOIN track_provider_aliases a USING(canonical_id)
"""


def sibling_identities(conn: sqlite3.Connection, ids: Collection[str]):
    """Return active identities on other releases, keyed by the requested track."""
    return conn.execute(
        f"""
        WITH owners(owner, canonical_id) AS (
            SELECT a.canonical_id, b.canonical_id FROM recording_group_members a
            JOIN recording_group_members b USING(group_id)
            WHERE a.canonical_id IN (SELECT value FROM json_each(?))
              AND a.canonical_id != b.canonical_id
        )
        {_OWNER_IDENTITIES}
        """,
        (json.dumps(sorted(ids)),),
    )


def excluded_recording_groups(conn: sqlite3.Connection) -> set[str]:
    """Batch equivalent of group_exclusions for groups with outbound pointers."""
    return {
        row[0] for row in conn.execute(f"""
        WITH owners(owner, canonical_id) AS (
            SELECT group_id, canonical_id FROM recording_group_members
            WHERE group_id IN (SELECT group_id FROM track_provider_fallbacks
                               JOIN recording_group_members USING(canonical_id))
        ), identities AS MATERIALIZED ({_OWNER_IDENTITIES})
        SELECT DISTINCT a.owner FROM identities a
        JOIN manual_exclusions e ON (a.provider,a.catalog_id)=(e.provider_a,e.catalog_id_a)
        JOIN identities b ON b.owner=a.owner
                         AND (b.provider,b.catalog_id)=(e.provider_b,e.catalog_id_b)
        """)
    }


def group_exclusions(conn: sqlite3.Connection, ids: Collection[str]) -> list[State]:
    """Include all active primary and alias identities, even on indirect siblings."""
    return [
        dict(r)
        for r in conn.execute(
            f"""
        WITH owners(owner, canonical_id) AS (SELECT value, value FROM json_each(?)),
             identities AS MATERIALIZED ({_OWNER_IDENTITIES})
        SELECT DISTINCT e.* FROM identities a
        JOIN manual_exclusions e ON (a.provider,a.catalog_id)=(e.provider_a,e.catalog_id_a)
        JOIN identities b ON (b.provider,b.catalog_id)=(e.provider_b,e.catalog_id_b)
        ORDER BY e.id
    """,
            (json.dumps(sorted(ids)),),
        )
    ]


def _snapshot(conn: sqlite3.Connection, ids: Collection[str]) -> State:
    members = _members(conn, ids)
    groups = sorted({m["group_id"] for m in members})
    return {
        "groups": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM recording_groups WHERE group_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY group_id",
                (json.dumps(groups),),
            )
        ],
        "members": [dict(m) for m in members],
        "fallbacks": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM track_provider_fallbacks "
                "WHERE canonical_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY canonical_id,provider",
                (json.dumps(sorted(set(ids) | {m["canonical_id"] for m in members})),),
            )
        ],
    }


def _history(
    conn: sqlite3.Connection,
    gid: str,
    action: str,
    before: State,
    after: State,
    review_id: str | None = None,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO recording_group_history(group_id,action,review_id,before_json,after_json)
        VALUES (?,?,?,?,?)
    """,
        (gid, action, review_id, json.dumps(before), json.dumps(after)),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _bump(conn: sqlite3.Connection, gid: str, now: str | None = None) -> int:
    return conn.execute(
        "UPDATE recording_groups SET revision=revision+1, updated_at=? "
        "WHERE group_id=? RETURNING revision",
        (now or utcnow(), gid),
    ).fetchone()[0]


def _slots(conn: sqlite3.Connection, ids: Collection[str]) -> dict[tuple[str, str], sqlite3.Row]:
    return {
        (r["canonical_id"], r["provider"]): r
        for r in conn.execute(
            "SELECT canonical_id, provider, status, catalog_id, raw_json FROM track_provider_map "
            "WHERE canonical_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(ids)),),
        )
    }


def _catalog_ids(conn: sqlite3.Connection, ids: Collection[str]) -> set[str]:
    """Only catalog releases can supply a fill-in, including in split previews."""
    return {r[0] for r in conn.execute(
        "SELECT canonical_id FROM tracks WHERE COALESCE(source_type,'catalog')='catalog' "
        "AND canonical_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(ids)),),
    )}


def _exact(slot: sqlite3.Row | None) -> bool:
    return bool(slot and slot["status"] == "active" and (slot["catalog_id"] or "").strip())


def _streaming_slot(slot: sqlite3.Row | None) -> bool:
    """A legacy catalog owner can still carry a private video or Apple library song."""
    if not _exact(slot):
        return False
    if slot["provider"] == "apple" and valid_library_song_id(slot["catalog_id"]):
        return False
    try:
        raw = json.loads(slot["raw_json"] or "{}")
    except (TypeError, ValueError):
        return True
    return not isinstance(raw, dict) or raw.get("source_type") != "upload"


def _available_for_fill(slot: sqlite3.Row | None) -> bool:
    return slot is None or slot["status"] == "unavailable"


_MISSING = object()


def _removal_unverified(slot: sqlite3.Row | None) -> bool:
    if not slot:
        return False
    try:
        raw = json.loads(slot["raw_json"] or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(raw, dict) and bool(raw.get("removal_unverified"))


def _can_supply_slot(slot: sqlite3.Row | None, *, is_catalog: bool, provider: str) -> bool:
    """Catalog releases can supply any service; uploads can supply Apple/YTM playlists."""
    if not _exact(slot):
        return False
    if is_catalog:
        return not _removal_unverified(slot)
    return provider in ("apple", "ytm")


def usable_catalog_slot(slot: sqlite3.Row | None) -> bool:
    return _streaming_slot(slot) and not _removal_unverified(slot)


def reconcile_provider_fallbacks(
    conn: sqlite3.Connection, canonical_id: str, provider: str, now: str
) -> None:
    """Retire obsolete edges after an exact binding changes, without rewriting receipts."""
    member = conn.execute(
        "SELECT group_id FROM recording_group_members WHERE canonical_id=?", (canonical_id,)
    ).fetchone()
    if not member:
        return
    slot = _slots(conn, [canonical_id]).get((canonical_id, provider))
    is_catalog = canonical_id in _catalog_ids(conn, [canonical_id])
    can_supply = _can_supply_slot(slot, is_catalog=is_catalog, provider=provider)
    condition = """provider=? AND (
        (canonical_id=? AND (? OR NOT EXISTS (
            SELECT 1 FROM tracks t WHERE t.canonical_id=track_provider_fallbacks.via_canonical_id
              AND (COALESCE(t.source_type,'catalog')='catalog'
                   OR (COALESCE(t.source_type,'catalog')='upload'
                       AND track_provider_fallbacks.provider IN ('apple','ytm')))
        ))) OR (via_canonical_id=? AND ?)
    )"""
    args = (provider, canonical_id, _exact(slot), canonical_id, not can_supply)
    if not conn.execute(
        f"SELECT 1 FROM track_provider_fallbacks WHERE {condition}", args
    ).fetchone():
        return
    before = _snapshot(conn, [canonical_id])
    conn.execute(f"DELETE FROM track_provider_fallbacks WHERE {condition}", args)
    _bump(conn, member["group_id"], now)
    _history(conn, member["group_id"], "clear_fallback", before, _snapshot(conn, [canonical_id]))


def reconcile_bulk_fallbacks(conn: sqlite3.Connection, now: str) -> None:
    """Check only pointer endpoints after a bulk replacement has settled."""
    endpoints = conn.execute("""
        SELECT f.canonical_id, f.via_canonical_id, f.provider,
               src.status AS src_status, src.catalog_id AS src_catalog,
               COALESCE(dst.source_type,'catalog') AS dst_source_type,
               via.status, via.catalog_id, via.raw_json
        FROM track_provider_fallbacks f
        LEFT JOIN track_provider_map src
          ON src.canonical_id=f.canonical_id AND src.provider=f.provider
        JOIN tracks dst ON dst.canonical_id=f.via_canonical_id
        LEFT JOIN track_provider_map via
          ON via.canonical_id=f.via_canonical_id AND via.provider=f.provider
    """)
    changed = set()
    for row in endpoints:
        if row["src_status"] == "active" and (row["src_catalog"] or "").strip():
            changed.add((row["canonical_id"], row["provider"]))
        dst_type = row["dst_source_type"]
        if dst_type == "local" or not _can_supply_slot(
            row, is_catalog=dst_type == "catalog", provider=row["provider"]
        ):
            changed.add((row["via_canonical_id"], row["provider"]))
    for cid, provider in sorted(changed):
        reconcile_provider_fallbacks(conn, cid, provider, now)


def _fill_candidates(ids, slots, catalog_ids):
    """Prefer streaming catalog siblings first; fall back to uploads on Apple/YTM."""
    for provider in PROVIDERS:
        chosen: Any = _MISSING
        for via in ids:
            if via in catalog_ids and usable_catalog_slot(slots.get((via, provider))):
                chosen = via
                break
        if chosen is _MISSING and provider in ("apple", "ytm"):
            for via in ids:
                slot = slots.get((via, provider))
                if _can_supply_slot(slot, is_catalog=via in catalog_ids, provider=provider):
                    chosen = via
                    break
        if chosen is _MISSING:
            continue
        for cid in ids:
            if cid != chosen and _available_for_fill(slots.get((cid, provider))):
                yield cid, provider, chosen


def _auto_fill(conn: sqlite3.Connection, ids: list[str]) -> list[State]:
    added = []
    for cid, provider, via in _fill_candidates(ids, _slots(conn, ids), _catalog_ids(conn, ids)):
        inserted = conn.execute(
            """
            INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id)
            VALUES (?,?,?) ON CONFLICT(canonical_id,provider) DO NOTHING
        """,
            (cid, provider, via),
        )
        if inserted.rowcount:
            added.append(dict(canonical_id=cid, provider=provider, via_canonical_id=via))
    return added


def fill_likes(conn: sqlite3.Connection) -> int:
    """A like also goes to a linked release where a service has no Bind for the song.

    A Link sets that fill-in for the releases it knows then. This covers one that came
    later or that an open question held back. A fill-in that was cleared once stays
    cleared, and an answer that the song is not there stands.
    """
    _idle(conn)
    vacant = defaultdict(set)
    for cid, gid, provider in conn.execute(
        "SELECT l.canonical_id, m.group_id, p.value FROM likes l "
        "JOIN recording_group_members m USING (canonical_id) JOIN json_each(?) p "
        "WHERE l.is_liked=1 AND l.deleted_at IS NULL AND NOT EXISTS ("
        "  SELECT 1 FROM track_provider_map s WHERE s.canonical_id=l.canonical_id "
        "  AND s.provider=p.value AND (s.status!='unavailable' OR s.match_tier='manual')"
        ") AND NOT EXISTS (SELECT 1 FROM track_provider_fallbacks f "
        "  WHERE f.canonical_id=l.canonical_id AND f.provider=p.value)", (json.dumps(PROVIDERS),),
    ):
        vacant[cid, gid].add(provider)
    filled = 0
    for (cid, gid), providers in vacant.items():
        before = _snapshot(conn, [cid])
        ids = [member["canonical_id"] for member in before["members"]]
        cleared = {
            pointer["provider"] for (saved,) in conn.execute(
                "SELECT before_json FROM recording_group_history "
                "WHERE group_id=? AND action='clear_fallback'", (gid,),
            ) for pointer in json.loads(saved)["fallbacks"] if pointer["canonical_id"] == cid
        }
        found = [
            (cid, provider, via) for source, provider, via in _fill_candidates(
                ids, _slots(conn, ids), _catalog_ids(conn, ids)
            ) if source == cid and provider in providers - cleared
        ]
        if not found or group_exclusions(conn, ids):
            continue
        conn.executemany(
            "INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id) "
            "VALUES (?,?,?)", found,
        )
        _bump(conn, gid)
        _history(conn, gid, "set_fallback", before, _snapshot(conn, ids))
        filled += len(found)
    return filled


def link_canonical_aliases(
    db: Database | sqlite3.Connection,
    source_id: str,
    target_id: str,
    *,
    auto_fill_unavailable: bool = True,
    review_id: str | None = None,
    override_exclusions: bool = False,
    expected_group_revisions: Mapping[str, int] | None = None,
    redirect_fallbacks: Collection[tuple[str, str]] = (),
    from_split_release: bool = False,
) -> State:
    """The review path supplies its already locked, immediate transaction."""
    if isinstance(db, Database):
        with _merge_job_lock(db), db.transaction(immediate=True) as conn:
            return link_canonical_aliases(
                conn,
                source_id,
                target_id,
                auto_fill_unavailable=auto_fill_unavailable,
                review_id=review_id,
                override_exclusions=override_exclusions,
                expected_group_revisions=expected_group_revisions,
                redirect_fallbacks=redirect_fallbacks,
                from_split_release=from_split_release,
            )
    conn = db
    _idle(conn)
    if not source_id or not target_id or source_id == target_id:
        raise ReviewRejected("Choose two different releases.")
    if type(override_exclusions) is not bool or type(auto_fill_unavailable) is not bool:
        raise ReviewRejected("Use boolean link options.")
    before = _snapshot(conn, [source_id, target_id])
    revisions = {g["group_id"]: g["revision"] for g in before["groups"]}
    existing = {m["canonical_id"]: m["group_id"] for m in before["members"]}
    if source_id in existing and existing[source_id] == existing.get(target_id):
        raise ReviewConflict("These releases are already linked.")
    ids = {source_id, target_id, *existing}
    _validate_tracks(conn, ids)
    if redirect_fallbacks and target_id not in _catalog_ids(conn, [target_id]) and any(
        p == "spotify" for _, p in redirect_fallbacks
    ):
        raise ReviewConflict("Uploads cannot supply a Spotify fill-in.")
    if expected_group_revisions is not None and revisions != expected_group_revisions:
        raise ReviewConflict("Linked releases changed. Refresh the library.")
    blocked = group_exclusions(conn, ids)
    if blocked and not override_exclusions:
        raise ReviewConflict("A manual exclusion blocks linking these releases.")
    if blocked:
        before["exclusions"] = blocked
        for item in blocked:
            item["reviews"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT s.*, q.resolved_at, q.resolution_json
                       FROM manual_exclusion_reviews s LEFT JOIN review_queue q USING(review_id)
                       WHERE s.exclusion_id=?""",
                    (item["id"],),
                )
            ]
            conn.execute("DELETE FROM manual_exclusions WHERE id=?", (item["id"],))

    gid = existing.get(source_id) or existing.get(target_id) or str(uuid.uuid4())
    revision = max(revisions.values(), default=0) + 1
    conn.execute(
        """
        INSERT INTO recording_groups(group_id, revision) VALUES (?,?)
        ON CONFLICT(group_id) DO UPDATE SET revision=excluded.revision,updated_at=?
    """,
        (gid, revision, utcnow()),
    )
    conn.executemany(
        """
        INSERT INTO recording_group_members(canonical_id,group_id) VALUES (?,?)
        ON CONFLICT(canonical_id) DO UPDATE SET group_id=excluded.group_id
    """,
        [(cid, gid) for cid in sorted(ids)],
    )
    for old in revisions.keys() - {gid}:
        conn.execute("DELETE FROM recording_groups WHERE group_id=?", (old,))
    # A release split can move an existing fill-in's physical recording.
    # Redirect before filling vacant slots and include it in the link history.
    conn.executemany(
        """UPDATE track_provider_fallbacks SET via_canonical_id=?,updated_at=?
           WHERE canonical_id=? AND provider=? AND via_canonical_id=?""",
        [(target_id, utcnow(), cid, p, source_id) for cid, p in redirect_fallbacks],
    )
    # Prefer the explicitly selected pair, then siblings in fallback rank order.
    ordered = [
        source_id,
        target_id,
        *(cid for cid in existing if cid not in {source_id, target_id}),
    ]
    added = _auto_fill(conn, ordered) if auto_fill_unavailable else []
    history_id = _history(
        conn,
        gid,
        "merge_groups" if len(revisions) > 1 else "link",
        before,
        _snapshot(conn, ids),
        review_id,
    )
    resolution = dict(
        action="link_alias",
        group_id=gid,
        group_revision=revision,
        target_canonical_id=target_id,
        auto_fallbacks=added,
        history_id=history_id,
        **({"from_split_release": True} if from_split_release or redirect_fallbacks else {}),
    )
    for review_id, other in group_pair_reviews(conn, ids).items():
        conn.execute(
            """
            UPDATE review_queue SET status='resolved', resolved_at=?, resolution_json=?
            WHERE review_id=?
        """,
            (utcnow(), json.dumps({**resolution, "target_canonical_id": other}), review_id),
        )
    return resolution


def hand_over_links(conn: sqlite3.Connection, old: str, target: str) -> None:
    """Give a release the links of another one that is about to be merged into it."""
    groups = {m["canonical_id"]: m["group_id"] for m in _members(conn, [old, target])}
    if old not in groups:
        return
    if groups[old] != groups.get(target):
        link_canonical_aliases(conn, old, target)
    before = _snapshot(conn, [target])
    gid = before["groups"][0]["group_id"]
    # What filled in for these two stays as it was for the target. For the other
    # releases the target fills in now.
    conn.execute(
        "DELETE FROM track_provider_fallbacks WHERE canonical_id=? "
        "OR (canonical_id=? AND via_canonical_id=?)", (old, target, old),
    )
    conn.execute(
        "UPDATE track_provider_fallbacks SET via_canonical_id=?, updated_at=? "
        "WHERE via_canonical_id=?", (target, utcnow(), old),
    )
    conn.execute("DELETE FROM recording_group_members WHERE canonical_id=?", (old,))
    if len(before["members"]) <= 2:
        conn.execute("DELETE FROM recording_groups WHERE group_id=?", (gid,))
    else:
        _bump(conn, gid)
    _history(conn, gid, "merge_groups", before, _snapshot(conn, [target]))


def group_pair_reviews(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    """Find both directions of a pair, never consuming a multi-choice review."""
    return {
        row["review_id"]: row["other"]
        for row in conn.execute(
            """
            SELECT review_id, canonical_id,
                   json_extract(candidates_json,'$[0].canonical_id') AS other
            FROM review_queue WHERE status='pending' AND reason IN ('duplicate_recording',
            'exclusion_recheck') AND canonical_id IN (SELECT value FROM json_each(?))
            AND json_valid(candidates_json) AND json_array_length(candidates_json)=1
        """,
            (json.dumps(sorted(ids)),),
        )
        if row["other"] in ids and row["other"] != row["canonical_id"]
    }


def reciprocal_pair_review_ids(
    conn: sqlite3.Connection, source_id: str, target_id: str
) -> set[str]:
    """Return pending duplicate/exclusion reviews between members of the union."""
    return set(group_pair_reviews(conn, group_track_ids(conn, source_id, target_id)))


def _edit_snapshot(
    conn, cid, expected_group_revision, expected_group_id: str | None = None
):
    _validate_tracks(conn, {cid})
    before = _snapshot(conn, [cid])
    if expected_group_id is not None and (
        not before["groups"] or before["groups"][0]["group_id"] != expected_group_id
    ):
        raise ReviewConflict("Linked releases changed. Refresh the library.")
    if expected_group_revision is not None and (
        not before["groups"] or before["groups"][0]["revision"] != expected_group_revision
    ):
        raise ReviewConflict("Linked releases changed. Refresh the library.")
    return before


def unlink_canonical_alias(
    db: Database,
    canonical_id: str,
    *,
    expected_group_id: str | None = None,
    expected_group_revision: int | None = None,
) -> State:
    with _merge_job_lock(db), db.transaction(immediate=True) as conn:
        _idle(conn)
        before = _edit_snapshot(
            conn, canonical_id, expected_group_revision, expected_group_id
        )
        if not before["groups"]:
            raise ReviewRejected("This release is not linked.")
        gid = before["groups"][0]["group_id"]
        revision = _bump(conn, gid)
        conn.execute("DELETE FROM recording_group_members WHERE canonical_id=?", (canonical_id,))
        if len(before["members"]) <= 2:
            conn.execute("DELETE FROM recording_groups WHERE group_id=?", (gid,))
        conn.execute(
            "DELETE FROM track_provider_fallbacks WHERE canonical_id=? OR via_canonical_id=?",
            (canonical_id, canonical_id),
        )
        conn.execute(
            """
            UPDATE like_fallback_claims SET representation='detached', updated_at=?
            WHERE logical_canonical_id=? OR binding_canonical_id=?
        """,
            (utcnow(), canonical_id, canonical_id),
        )
        ids = [m["canonical_id"] for m in before["members"]]
        _history(conn, gid, "unlink", before, _snapshot(conn, ids))
        return dict(action="unlink", group_id=gid, group_revision=revision)


def set_provider_fallback(
    db: Database,
    canonical_id: str,
    provider: str,
    via_canonical_id: str,
    *,
    expected_group_id: str | None = None,
    expected_group_revision: int | None = None,
) -> State:
    if not via_canonical_id or via_canonical_id == canonical_id:
        raise ReviewRejected("Choose another linked release as the fill-in.")
    return _edit_fallback(
        db,
        canonical_id,
        provider,
        via_canonical_id,
        expected_group_revision,
        expected_group_id,
    )


def clear_provider_fallback(
    db: Database,
    canonical_id: str,
    provider: str,
    *,
    expected_group_id: str | None = None,
    expected_group_revision: int | None = None,
) -> State:
    return _edit_fallback(
        db, canonical_id, provider, None, expected_group_revision, expected_group_id
    )


def _edit_fallback(
    db: Database,
    cid: str,
    provider: str,
    via: str | None,
    expected_group_revision: int | None,
    expected_group_id: str | None = None,
) -> State:
    if provider not in PROVIDERS:
        raise ReviewRejected("Unknown provider.")
    with _merge_job_lock(db), db.transaction(immediate=True) as conn:
        _idle(conn)
        before = _edit_snapshot(
            conn, cid, expected_group_revision, expected_group_id
        )
        if via:
            _validate_tracks(conn, {via})
            is_catalog = via in _catalog_ids(conn, [via])
            if not is_catalog and provider == "spotify":
                raise ReviewConflict("Uploads cannot supply a Spotify fill-in.")
        ids = {m["canonical_id"] for m in before["members"]}
        if not ids or (via and via not in ids):
            raise ReviewConflict("Choose releases in the same recording group.")
        gid = before["groups"][0]["group_id"]
        if via:
            _validate_tracks(conn, ids)
            if group_exclusions(conn, ids):
                raise ReviewConflict("A manual exclusion blocks this fill-in.")
            slots = _slots(conn, [cid, via])
            if not _available_for_fill(slots.get((cid, provider))):
                raise ReviewConflict("This release already has a binding or needs review.")
            if not _can_supply_slot(
                slots.get((via, provider)), is_catalog=is_catalog, provider=provider
            ):
                raise ReviewConflict("The fill-in must have an active exact binding.")
            conn.execute(
                """
                INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id)
                VALUES (?,?,?) ON CONFLICT(canonical_id,provider) DO UPDATE SET
                via_canonical_id=excluded.via_canonical_id, updated_at=?
            """,
                (cid, provider, via, utcnow()),
            )
            action = "set_fallback"
        else:
            deleted = conn.execute(
                "DELETE FROM track_provider_fallbacks WHERE canonical_id=? AND provider=?",
                (cid, provider),
            )
            if not deleted.rowcount:
                raise ReviewRejected("No fill-in is set for this service.")
            action = "clear_fallback"
        revision = _bump(conn, gid)
        _history(conn, gid, action, before, _snapshot(conn, ids))
        return dict(action=action, group_id=gid, group_revision=revision)


def confirm_review_fallback(conn, cid, provider, via, catalog, review_id):
    """Confirm one existing link in the review transaction. Never run group auto-fill."""
    _idle(conn)
    before = _edit_snapshot(conn, cid, None)
    ids = {m["canonical_id"] for m in before["members"]}
    if via == cid or via not in ids or group_exclusions(conn, ids):
        raise ReviewConflict("The linked releases changed. Refresh the review.")
    group = before["groups"][0]
    gid, revision = group["group_id"], group["revision"]
    slots = _slots(conn, [cid, via])
    supply = slots.get((via, provider))
    if (not _available_for_fill(slots.get((cid, provider)))
            or not usable_catalog_slot(supply) or supply["catalog_id"] != catalog):
        raise ReviewConflict("The selected fill-in is unavailable.")
    existing = next((f for f in before["fallbacks"]
                     if f["canonical_id"] == cid and f["provider"] == provider), None)
    if existing and existing["via_canonical_id"] != via:
        raise ReviewConflict("This service already uses a different fill-in.")
    # A later confirmation must invalidate an earlier decision's Undo even
    # when both point to the same physical recording.
    revision = _bump(conn, gid)
    history_id = None
    if not existing:
        conn.execute(
            "INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id) "
            "VALUES (?,?,?)", (cid, provider, via),
        )
        history_id = _history(conn, gid, "set_fallback", before, _snapshot(conn, ids), review_id)
    return dict(
        action="link_alias", confirmed_existing_link=True, group_id=gid, group_revision=revision,
        target_canonical_id=via, target_provider=provider, target_catalog_id=catalog,
        fallback_history_id=history_id,
    )


def undo_review_fallback(conn, cid, review_id, resolution):
    """Only a pointer created by this decision can be removed. Never reverse a group union."""
    _idle(conn)
    gid = resolution["group_id"]
    current = _edit_snapshot(conn, cid, resolution["group_revision"], gid)
    if (history_id := resolution["fallback_history_id"]) is None:
        return
    history = conn.execute(
        "SELECT after_json FROM recording_group_history WHERE id=? AND review_id=? "
        "AND group_id=? AND action='set_fallback'", (history_id, review_id, gid),
    ).fetchone()
    if not history or json.loads(history[0]) != current:
        raise ReviewConflict("The fill-in changed since this review.")
    deleted = conn.execute(
        "DELETE FROM track_provider_fallbacks WHERE canonical_id=? AND provider=? "
        "AND via_canonical_id=?",
        (cid, resolution["target_provider"], resolution["target_canonical_id"]),
    )
    if deleted.rowcount != 1:
        raise ReviewConflict("The fill-in changed since this review.")
    _bump(conn, gid)
    _history(conn, gid, "undo", current, _snapshot(conn, [cid]), review_id)


def undo_link_alias(conn: sqlite3.Connection, review_id: str, resolution: State) -> None:
    """Reverse this exact union, preserving previous groups, choices and exclusion support."""
    if resolution.get("from_split_release"):
        raise ReviewConflict("Links created by a release split cannot be undone. Unlink manually.")
    _idle(conn)
    gid = resolution.get("group_id")
    history_id = resolution.get("history_id")
    row = conn.execute(
        """
        SELECT * FROM recording_group_history WHERE id=? AND group_id=?
          AND action IN ('link','merge_groups')
    """,
        (history_id, gid),
    ).fetchone()
    if not row:
        raise ReviewConflict("The original link is no longer available.")
    before = json.loads(row["before_json"])
    after = json.loads(row["after_json"])
    ids = [m["canonical_id"] for m in after["members"]]
    current = _snapshot(conn, ids)
    if current != after or after["groups"][0]["revision"] != resolution.get("group_revision"):
        raise ReviewConflict("Linked releases changed since this review. Refresh the library.")
    for item in before.get("exclusions", []):
        for support in item["reviews"]:
            current_support = conn.execute(
                """SELECT resolved_at, resolution_json FROM review_queue
                   WHERE review_id=? AND status='resolved' AND json_valid(resolution_json)
                     AND json_extract(resolution_json,'$.action')
                         IN ('keep_separate','split_provider')
                """,
                (support["review_id"],),
            ).fetchone()
            if not current_support or any(
                key in support and current_support[key] != support[key]
                for key in ("resolved_at", "resolution_json")
            ):
                raise ReviewConflict("Exclusion support changed since this link. Unlink manually.")
    conn.execute("DELETE FROM recording_groups WHERE group_id=?", (gid,))
    for group in before["groups"]:
        conn.execute(
            """
            INSERT INTO recording_groups(group_id,revision,created_at,updated_at)
            VALUES (?,?,?,?)
        """,
            (group["group_id"], resolution["group_revision"] + 1, group["created_at"], utcnow()),
        )
    conn.executemany(
        """
        INSERT INTO recording_group_members(canonical_id,group_id,fallback_rank,created_at)
        VALUES (:canonical_id,:group_id,:fallback_rank,:created_at)
    """,
        before["members"],
    )
    previous = {(p["canonical_id"], p["provider"]) for p in before["fallbacks"]}
    conn.executemany(
        "DELETE FROM track_provider_fallbacks WHERE canonical_id=? AND provider=?",
        [
            (p["canonical_id"], p["provider"])
            for p in after["fallbacks"]
            if (p["canonical_id"], p["provider"]) not in previous
        ],
    )
    conn.execute(
        """
        DELETE FROM track_provider_fallbacks
        WHERE (canonical_id IN (SELECT value FROM json_each(?))
               OR via_canonical_id IN (SELECT value FROM json_each(?)))
          AND NOT EXISTS (
            SELECT 1 FROM recording_group_members a JOIN recording_group_members b USING(group_id)
            WHERE a.canonical_id=track_provider_fallbacks.canonical_id
              AND b.canonical_id=track_provider_fallbacks.via_canonical_id
          )
    """,
        (json.dumps(ids), json.dumps(ids)),
    )
    conn.execute(
        """
        UPDATE like_fallback_claims SET representation='detached', updated_at=?
        WHERE representation='recording_fallback'
          AND logical_canonical_id IN (SELECT value FROM json_each(?))
          AND NOT EXISTS (
            SELECT 1 FROM recording_group_members a JOIN recording_group_members b USING(group_id)
            WHERE a.canonical_id=logical_canonical_id AND b.canonical_id=binding_canonical_id
          )
    """,
        (utcnow(), json.dumps(ids)),
    )
    for item in before.get("exclusions", []):
        try:
            conn.execute(
                """
                INSERT INTO manual_exclusions
                (id,provider_a,catalog_id_a,provider_b,catalog_id_b,created_at)
                VALUES (:id,:provider_a,:catalog_id_a,:provider_b,:catalog_id_b,:created_at)
            """,
                item,
            )
            conn.executemany(
                """
                INSERT INTO manual_exclusion_reviews(exclusion_id,review_id,created_at)
                VALUES (:exclusion_id,:review_id,:created_at)
            """,
                item["reviews"],
            )
        except sqlite3.IntegrityError as exc:
            raise ReviewConflict("Exclusions changed since this review.") from exc
    conn.execute(
        """
        UPDATE review_queue SET status='pending',resolution_json=NULL,resolved_at=NULL
        WHERE status='resolved' AND json_valid(resolution_json)
          AND json_extract(resolution_json,'$.action')='link_alias'
          AND json_extract(resolution_json,'$.history_id')=?
    """,
        (history_id,),
    )
    _history(conn, gid, "undo", current, _snapshot(conn, ids), review_id)


def hydrate_recording_groups(
    conn: sqlite3.Connection,
    canonical_ids: Collection[str],
) -> dict[str, State]:
    """Read entire groups for a page in a fixed number of queries."""
    if not canonical_ids:
        return {}
    members = _members(conn, canonical_ids)
    if not members:
        return {}
    ids = [m["canonical_id"] for m in members]
    slots = _slots(conn, ids)
    tracks = {
        r["canonical_id"]: dict(r)
        for r in conn.execute(
            f"""
        SELECT canonical_id, display_album AS album, display_artist AS artist,
               display_title AS title, COALESCE(source_type,'catalog') AS source_type,
               EXISTS (
                   SELECT 1 FROM track_provider_bindings b
                   WHERE b.canonical_id=tracks.canonical_id AND b.status='active'
                     AND {YTM_UPLOAD_BINDING}
               ) AS has_ytm_upload
        FROM tracks
        WHERE canonical_id IN (SELECT value FROM json_each(?))
    """,
            (json.dumps(ids),),
        )
    }
    groups = {m["canonical_id"]: m["group_id"] for m in members}
    blocked = {
        r[0]
        for r in conn.execute(
            f"""
            WITH owners(owner, canonical_id) AS (
                SELECT group_id, canonical_id FROM recording_group_members
                WHERE canonical_id IN (SELECT value FROM json_each(?))
            ), identities AS MATERIALIZED ({_OWNER_IDENTITIES})
            SELECT DISTINCT a.owner FROM identities a
            JOIN manual_exclusions e ON (a.provider,a.catalog_id)=(e.provider_a,e.catalog_id_a)
            JOIN identities b ON (b.provider,b.catalog_id)=(e.provider_b,e.catalog_id_b)
                             AND b.owner=a.owner
        """,
            (json.dumps(ids),),
        )
    }
    siblings = defaultdict(list)
    outgoing = defaultdict(dict)
    incoming = defaultdict(list)
    for m in members:
        cid = m["canonical_id"]
        is_catalog = tracks[cid]["source_type"] == "catalog"
        tracks[cid]["has_ytm_upload"] = bool(tracks[cid]["has_ytm_upload"])
        tracks[cid]["exact_providers"] = [
            p for p in PROVIDERS
            if _can_supply_slot(slots.get((cid, p)), is_catalog=is_catalog, provider=p)
        ]
        siblings[m["group_id"]].append(tracks[cid])
    for cid, provider, via in conn.execute(
        """
        SELECT canonical_id,provider,via_canonical_id FROM track_provider_fallbacks
        WHERE canonical_id IN (SELECT value FROM json_each(?)) ORDER BY canonical_id,provider
    """,
        (json.dumps(ids),),
    ):
        via_type = tracks.get(via, {}).get("source_type")
        active = (
            groups[cid] == groups.get(via)
            and via_type in {"catalog", "upload"}
            and groups[cid] not in blocked
            and _available_for_fill(slots.get((cid, provider)))
            and _can_supply_slot(
                slots.get((via, provider)), is_catalog=via_type == "catalog", provider=provider
            )
        )
        outgoing[cid][provider] = dict(
            via_canonical_id=via, album=tracks.get(via, {}).get("album"), active=active
        )
        if active:
            incoming[via].append(
                dict(canonical_id=cid, provider=provider, album=tracks[cid]["album"])
            )
    requested = set(canonical_ids)
    result = {}
    for m in members:
        cid, gid = m["canonical_id"], m["group_id"]
        if cid in requested:
            result[cid] = dict(
                group_id=gid,
                revision=m["revision"],
                siblings=[s for s in siblings[gid] if s["canonical_id"] != cid],
                fallbacks=outgoing[cid],
                used_as_fallback_by=incoming[cid],
                fillable_providers=[
                    p
                    for p in PROVIDERS
                    if gid not in blocked and _available_for_fill(slots.get((cid, p)))
                ],
            )
    return result


def active_fallback_canonical_ids(conn: sqlite3.Connection) -> list[str]:
    """Return canonical IDs with at least one currently active provider fill-in pointer."""
    owners = [
        str(row[0])
        for row in conn.execute("SELECT DISTINCT canonical_id FROM track_provider_fallbacks")
    ]
    if not owners:
        return []
    hydrated = hydrate_recording_groups(conn, owners)
    return [
        cid
        for cid, group in hydrated.items()
        if any(pointer["active"] for pointer in group["fallbacks"].values())
    ]
