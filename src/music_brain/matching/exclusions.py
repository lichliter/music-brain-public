"""Canonical ordering for user decisions that two recordings stay distinct."""

import sqlite3
from collections import defaultdict

Pair = tuple[tuple[str, str], tuple[str, str]]


def canonical_pair(
    provider_a: str,
    catalog_a: str,
    provider_b: str,
    catalog_b: str,
) -> Pair:
    """Order a pair so ``(a, b)`` and ``(b, a)`` are stored once."""
    left = (provider_a, catalog_a)
    right = (provider_b, catalog_b)
    if left <= right:
        return left, right
    return right, left


def load_exclusions(conn: sqlite3.Connection) -> set[Pair]:
    rows = conn.execute(
        """
        SELECT provider_a, catalog_id_a, provider_b, catalog_id_b
        FROM manual_exclusions
        """
    )
    found: set[Pair] = set()
    for row in rows:
        found.add(
            canonical_pair(
                str(row["provider_a"]),
                str(row["catalog_id_a"]),
                str(row["provider_b"]),
                str(row["catalog_id_b"]),
            )
        )
    # A match against the writable primary must also respect decisions made
    # against one of its alias recordings. Keep original pairs for direct reads.
    if found:
        primaries = {
            (provider, alias): (provider, primary)
            for provider, alias, primary in conn.execute(
                "SELECT a.provider, a.catalog_id, m.catalog_id FROM track_provider_aliases a "
                "JOIN track_provider_map m USING (canonical_id,provider) "
                "WHERE m.status='active' AND m.catalog_id IS NOT NULL"
            )
        }
        found.update({
            canonical_pair(*a, *b)
            for left, right in found
            for a in {left, primaries.get(left, left)}
            for b in {right, primaries.get(right, right)}
        })
    return found


def linked_identities(conn: sqlite3.Connection) -> dict[str, set[tuple[str, str]]]:
    """Share an exclusion-only set per recording group, including new matches in this pass."""
    groups = defaultdict(set)
    members = {}
    for cid, gid in conn.execute("SELECT canonical_id, group_id FROM recording_group_members"):
        members[cid] = groups[gid]
    if members:
        for table in ("track_provider_map", "track_provider_aliases"):
            active = "AND b.status='active'" if table == "track_provider_map" else ""
            for gid, provider, catalog in conn.execute(f"""
                SELECT m.group_id, b.provider, b.catalog_id FROM recording_group_members m
                CROSS JOIN {table} b USING(canonical_id) WHERE b.catalog_id != '' {active}
            """):
                groups[gid].add((provider, catalog))
    return members


def pair_excluded(
    exclusions: set[Pair],
    provider_a: str,
    catalog_a: str,
    provider_b: str,
    catalog_b: str,
) -> bool:
    if not catalog_a or not catalog_b:
        return False
    if provider_a == provider_b and catalog_a == catalog_b:
        return False
    return canonical_pair(provider_a, catalog_a, provider_b, catalog_b) in exclusions


def insert_exclusion(
    conn: sqlite3.Connection,
    provider_a: str,
    catalog_a: str,
    provider_b: str,
    catalog_b: str,
    created_at: str,
) -> Pair:
    left, right = canonical_pair(provider_a, catalog_a, provider_b, catalog_b)
    conn.execute(
        """
        INSERT INTO manual_exclusions (
            provider_a, catalog_id_a, provider_b, catalog_id_b, created_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (provider_a, catalog_id_a, provider_b, catalog_id_b) DO NOTHING
        """,
        (left[0], left[1], right[0], right[1], created_at),
    )
    return left, right


def exclusion_id(conn: sqlite3.Connection, pair: Pair) -> int | None:
    left, right = pair
    row = conn.execute(
        """
        SELECT id FROM manual_exclusions
        WHERE provider_a = ? AND catalog_id_a = ? AND provider_b = ? AND catalog_id_b = ?
        """,
        (left[0], left[1], right[0], right[1]),
    ).fetchone()
    if row is None:
        return None
    return int(row["id"])


def link_exclusion_review(
    conn: sqlite3.Connection, exclusion: int, review_id: str, created_at: str
) -> None:
    conn.execute(
        """
        INSERT INTO manual_exclusion_reviews (exclusion_id, review_id, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT (exclusion_id, review_id) DO NOTHING
        """,
        (exclusion, review_id, created_at),
    )


def unlink_exclusion_review(conn: sqlite3.Connection, pair: Pair, review_id: str) -> None:
    """Drop this review's support. Keep the pair while another review still links it."""
    found = exclusion_id(conn, pair)
    if found is None:
        return
    conn.execute(
        """
        DELETE FROM manual_exclusion_reviews
        WHERE exclusion_id = ? AND review_id = ?
        """,
        (found, review_id),
    )
    remaining = conn.execute(
        "SELECT COUNT(*) FROM manual_exclusion_reviews WHERE exclusion_id = ?",
        (found,),
    ).fetchone()
    if remaining is not None and int(remaining[0]) == 0:
        conn.execute("DELETE FROM manual_exclusions WHERE id = ?", (found,))
