"""A library with primary bindings and alternate Apple and YouTube Music copies."""

import json

from music_brain.constants import PROVIDERS
from music_brain.db import init_db, utcnow
from music_brain.ingest.snapshots import _write_snapshot
from tests.playlist_fixtures import _catalog, _seed

PLAYLIST = "playlist:mix"
APPLE = "11002"
VIDEO = "alt00000001"
SONG = dict(
    artist="Band",
    title="Song",
    album="Record",
    duration_ms=180000,
    isrc="USABC1212345",
    explicit=False,
)


def _raw(provider, catalog, **kw):
    return json.dumps(
        dict(SONG, provider=provider, catalog_id=catalog, media="audio", playable=True) | kw
    )


def _library(tmp_path):
    db = init_db(tmp_path / "known.db")
    with db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
        conn.execute("UPDATE sync_settings SET apple_likes_mapping='both'")
        rows = _seed(conn, [(1, ("spotify",))], pid="mix")
        conn.execute(
            """UPDATE tracks SET display_artist=:artist, display_title=:title, display_album=:album,
               duration_ms=:duration_ms, isrc=:isrc""",
            SONG,
        )
        conn.execute("INSERT INTO likes(canonical_id) VALUES('1')")
        for p in PROVIDERS:
            catalog = _catalog(p, 1)
            raw = _raw(p, catalog, audio_traits=["lossless"] if p == "apple" else [])
            conn.execute(
                "UPDATE track_provider_map SET raw_json=?,library_item_id=? WHERE provider=?",
                (raw, "i.primary" if p == "apple" else None, p),
            )
            likes = [
                {k: r[k] for k in ("canonical_id", "catalog_id", "library_item_id")}
                for r in rows[p]
            ]
            for prefix in ("", "live:"):
                _write_snapshot(conn, p, prefix + "likes", likes, utcnow())
                if p == "apple":
                    _write_snapshot(conn, p, prefix + "apple_library", likes, utcnow())
        conn.executemany(
            """INSERT INTO track_provider_aliases
               (canonical_id,provider,catalog_id,library_item_id,raw_json) VALUES('1',?,?,?,?)""",
            (
                ("apple", APPLE, "i.alias", _raw("apple", APPLE, audio_traits=["hi-res-lossless"])),
                ("ytm", VIDEO, "old-set", _raw("ytm", VIDEO)),
            ),
        )
    return db
