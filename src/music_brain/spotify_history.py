"""Read one consistent snapshot of the independent Spotify request ledger."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path


def read_history[T](data_dir: Path, read: Callable[[sqlite3.Connection | None], T]) -> T:
    """Call read with None on bootstrap. Never initialize or prune request history."""
    path = data_dir / "spotify-requests.db"
    if not path.exists():
        return read(None)
    # SQLite can create -wal and -shm even in mode=ro. For a checkpointed file
    # avoid that and verify it stayed unchanged. Read an active WAL normally
    # so committed attempts are visible and the transaction pins one snapshot.
    wal = path.with_name(path.name + "-wal")
    uri = path.resolve().as_uri() + "?mode=ro"
    for _ in range(2):
        stamp = path.stat().st_mtime_ns
        active = wal.exists()
        with closing(sqlite3.connect(uri if active else uri + "&immutable=1", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            result = read(conn)
        if active or (not wal.exists() and path.stat().st_mtime_ns == stamp):
            return result
    raise sqlite3.OperationalError("Request history changed while reading")
