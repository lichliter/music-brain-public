import argparse
import asyncio
import sqlite3

from music_brain.config import Settings
from music_brain.db import Database, apply_migrations
from music_brain.secrets_store import SecretsStore

from .service import cities, due, run_concert_refresh, settings, status


def main():
    parser = argparse.ArgumentParser(description="Refresh the local concert cache")
    for option in ("scheduled", "full", "force"):
        parser.add_argument("--" + option, action="store_true")
    args = parser.parse_args()
    config = Settings()
    db = Database(config.db_path)
    with db.connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='concert_settings'"
        ).fetchone():
            apply_migrations(conn)
    city_ids = [c["city_id"] for c in cities(db)]
    if args.scheduled and not args.force:
        latest = status(db)
        city_ids = [i for i in city_ids if due(settings(db, i), latest)]
        if not city_ids:
            return 0
    try:
        state = asyncio.run(
            run_concert_refresh(
                db,
                SecretsStore(config.secrets_dir),
                "full" if args.full else "incremental",
                city_ids=city_ids,
            )
        )
    except sqlite3.IntegrityError:
        print("A concert refresh is already running.")
        return 0
    print("Concert refresh", state)
    return int(state == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
