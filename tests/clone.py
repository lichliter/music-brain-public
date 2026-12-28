"""Disposable databases for testing the separate Spotify request ledger."""

from music_brain.db import Database


def _clone_database(source, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    clone = Database(dest)
    with source.connect() as connection, clone.connect() as target:
        connection.backup(target)
    return clone
