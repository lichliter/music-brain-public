"""The limits and the Apple likes list that the user sets on the Playlists page."""

import sqlite3
from typing import Any

from music_brain.db import utcnow

_MAPPINGS = frozenset({"favorites", "library", "both"})


def read_sync_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM sync_settings WHERE id = 1").fetchone()
    if row is None:
        return {
            "initial_drift_policy": "union",
            "apple_likes_mapping": "favorites",
            "max_deletes_per_run": 25,
            "max_delete_ratio": 0.10,
            "updated_at": None,
        }
    mapping = str(row["apple_likes_mapping"])
    return {
        "initial_drift_policy": "union",
        "apple_likes_mapping": mapping if mapping in _MAPPINGS else "favorites",
        "max_deletes_per_run": int(row["max_deletes_per_run"]),
        "max_delete_ratio": float(row["max_delete_ratio"]),
        "updated_at": row["updated_at"],
    }


def write_sync_settings(
    conn: sqlite3.Connection,
    *,
    initial_drift_policy: str,
    apple_likes_mapping: str,
    max_deletes_per_run: int,
    max_delete_ratio: float,
) -> dict[str, Any]:
    now = utcnow()
    conn.execute(
        """
        INSERT INTO sync_settings (
            id, initial_drift_policy, apple_likes_mapping,
            max_deletes_per_run, max_delete_ratio, updated_at
        ) VALUES (1, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            initial_drift_policy = excluded.initial_drift_policy,
            apple_likes_mapping = excluded.apple_likes_mapping,
            max_deletes_per_run = excluded.max_deletes_per_run,
            max_delete_ratio = excluded.max_delete_ratio,
            updated_at = excluded.updated_at
        """,
        (
            initial_drift_policy,
            apple_likes_mapping,
            max_deletes_per_run,
            max_delete_ratio,
            now,
        ),
    )
    conn.execute(
        """
        UPDATE provider_accounts
        SET apple_likes_mapping = ?, updated_at = ?
        WHERE provider = 'apple'
        """,
        (apple_likes_mapping, now),
    )
    return read_sync_settings(conn)
