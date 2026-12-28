"""Physical Like membership is a set. Its receipts belong to individual releases."""

import hashlib
import json
from collections import defaultdict


def claims_for(conn, provider, scope):
    result = defaultdict(list)
    # Older databases can replay an audit before migration 22.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='like_fallback_claims'").fetchone():
        return result
    for row in conn.execute(
        """SELECT logical_canonical_id AS canonical_id, binding_canonical_id,
                  physical_catalog_id AS catalog_id, representation, group_id, group_revision
           FROM like_fallback_claims WHERE provider=? AND scope=?
           ORDER BY physical_catalog_id, logical_canonical_id""",
        (provider, scope),
    ):
        result[row["catalog_id"]].append(dict(row))
    return result


def project_likes(conn, provider, scope, rows):
    """Expand a physical observation once, even when the input is a saved logical list."""
    claims = claims_for(conn, provider, scope)
    if not claims or not rows:
        return rows
    projected = []
    seen = set()
    for row in rows:
        catalog = row.get("catalog_id")
        if catalog not in claims:
            projected.append(row)
            continue
        physical = (catalog, row.get("library_item_id") if scope == "apple_library" else None)
        if physical in seen:
            continue
        seen.add(physical)
        projected.extend(row | claim for claim in claims[catalog])
    return projected


def ambiguous_library_catalogs(rows):
    """Logical owners can share one handle. Two handles are two physical songs."""
    handles = defaultdict(set)
    catalogs = defaultdict(set)
    for row in rows or ():
        catalog, handle = row.get("catalog_id"), row.get("library_item_id")
        handles[catalog].add(handle)
        if handle:
            catalogs[handle].add(catalog)
    return {c for c, values in handles.items() if len(values) > 1} | {
        c for values in catalogs.values() if len(values) > 1 for c in values
    }


def shared_reason(conn, provider, name, owners):
    labels = [
        f"{album or title or cid} ({cid})"
        for cid, album, title in conn.execute(
            """SELECT canonical_id,display_album,display_title FROM tracks
               WHERE canonical_id IN (SELECT value FROM json_each(?)) ORDER BY canonical_id""",
            (json.dumps(sorted(owners)),),
        )
    ]
    return f"Shared Like missing from {provider} {name}. Held for review: " + ", ".join(labels)


def observe_shared_likes(conn, provider, scope, rows, now, *, held_videos=frozenset()):
    """Only replace loss evidence on a complete read, independently of cache validity."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='shared_like_absences'").fetchone():
        return
    pending = conn.execute(
        "SELECT rowid,canonical_id,target_json FROM shared_like_resolutions "
        "WHERE destination=? AND destination_scope=?",
        (provider, scope),
    ).fetchall()
    if pending:
        from music_brain.ingest.snapshots import held_ytm_like_owners

        protected = held_ytm_like_owners(conn, held_videos)
        seen = {r.get("canonical_id") for r in rows if isinstance(r, dict)}
        conn.executemany(
            "DELETE FROM shared_like_resolutions WHERE rowid=?",
            ((rid,) for rid, cid, target in pending
             if cid not in protected and (cid in seen) == (target is None)),
        )
    conn.execute("DELETE FROM shared_like_absences WHERE provider=? AND scope=?", (provider, scope))
    shared = conn.execute(
        """SELECT physical_catalog_id FROM like_fallback_claims
           WHERE provider=? AND scope=? GROUP BY physical_catalog_id HAVING count(*)>1""",
        (provider, scope),
    ).fetchall()
    if shared:
        present = {r.get("catalog_id") for r in rows if isinstance(r, dict)}
        conn.executemany(
            "INSERT INTO shared_like_absences VALUES (?,?,?,?)",
            ((provider, scope, c, now) for (c,) in shared
             if c not in present and c not in held_videos),
        )


def shared_holds(conn):
    from music_brain.sync.snapshots import _like_scopes

    mapping = conn.execute("SELECT apple_likes_mapping FROM sync_settings").fetchone()[0]
    groups = defaultdict(list)
    for row in conn.execute("""
        SELECT c.*,a.observed_at,g.revision AS current_revision
        FROM shared_like_absences a JOIN like_fallback_claims c
            USING(provider,scope,physical_catalog_id)
        LEFT JOIN recording_groups g ON g.group_id=c.group_id
        WHERE NOT EXISTS (SELECT 1 FROM pending_like_writes w
            WHERE w.provider=c.provider AND w.scope=c.scope AND w.catalog_id=c.physical_catalog_id)
        ORDER BY c.logical_canonical_id
    """):
        groups[row["provider"], row["scope"], row["physical_catalog_id"]].append(dict(row))
    if not groups:
        return []
    snapshots = {}
    for p, name, raw, *stamp in conn.execute(
        """SELECT provider,scope,snapshot_json,id,snapshot_hash,captured_at,latest_read_complete
           FROM sync_snapshots WHERE scope IN
           ('likes','apple_library','live:likes','live:apple_library')"""
    ):
        try:
            entries = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(entries, list):
            snapshots[p, name] = (
                [*stamp, hashlib.sha256(raw.encode()).hexdigest()],
                {r.get("catalog_id") for r in entries if isinstance(r, dict)},
            )
    # A decision also authorizes removals from peer receipts. Pin the
    # configured observations used when those receipts are selected.
    observations = [
        (p, name, snapshot[0])
        for (p, name), snapshot in sorted(snapshots.items())
        if name.removeprefix("live:") in dict(_like_scopes(p, mapping))
    ]
    result = []
    for (p, name, catalog), claims in groups.items():
        if len(claims) < 2 or name not in dict(_like_scopes(p, mapping)):
            continue
        live = snapshots.get((p, "live:" + name))
        public = snapshots.get((p, name))
        if not live or catalog not in live[1] or not public:
            continue
        owners = [row["logical_canonical_id"] for row in claims]
        evidence = json.dumps([mapping, observations, claims], sort_keys=True)
        revision = hashlib.sha256(evidence.encode()).hexdigest()
        result.append(
            dict(
                kind="shared_like",
                hold_revision=revision,
                provider=p,
                scope=name,
                catalog_id=catalog,
                canonical_ids=owners,
                reason=shared_reason(conn, p, name, owners),
                guidance="Choose one release to keep liked, or unlike all releases. "
                "The next sync will apply the choice.",
            )
        )
    return result
