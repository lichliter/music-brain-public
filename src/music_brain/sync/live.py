"""Private database snapshots before catalog changes."""

import os
import sqlite3
import uuid
from contextlib import closing

from music_brain.config import Settings
from music_brain.db import Database
from music_brain.ingest.backup import prepare_run_directory
from music_brain.ingest.sanitize import assert_clean, collect_secret_strings
from music_brain.secrets_store import SecretsStore
from music_brain.sync.writers import WRITERS


def snapshot_database(settings: Settings, db: Database, store: SecretsStore):
    """Write a private SQLite snapshot before a caller mutates the catalog."""
    secrets = collect_secret_strings([store.read(provider) or {} for provider in WRITERS])
    return _backup(settings, db, str(uuid.uuid4()), secrets)


def _backup(settings, db, run_id, secrets):
    destination = prepare_run_directory(settings.backups_dir, run_id)
    path = destination / "music_brain.db"
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with db.connect() as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
            # Secrets live outside SQLite. Fail closed on legacy free-text
            # metadata containing a credential, and eliminate stale free pages.
            for line in target.iterdump():
                assert_clean(line, secrets)
            target.execute("PRAGMA journal_mode=DELETE")
            target.execute("VACUUM")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return destination
