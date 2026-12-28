"""Paired playlist rows and their saved snapshots."""

from music_brain.constants import PROVIDERS
from music_brain.db import utcnow
from music_brain.ingest.snapshots import _write_snapshot


def _catalog(p, song):
    return {"spotify": f"{song:022d}", "apple": str(10000 + song), "ytm": f"yt{song:09d}"}[p]


def _handle(p, item):
    return {"spotify": None, "apple": f"i.song{item}", "ytm": f"set{item}"}[p]


def _seed(conn, copies, pid):
    """One tuple per existing occurrence, including separate owners of the same song."""
    conn.execute("INSERT INTO playlists(playlist_id,name) VALUES (?,?)", (pid, pid))
    members = {p: [] for p in PROVIDERS}
    for p in PROVIDERS:
        conn.execute(
            "INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id) "
            "VALUES (?,?,?)",
            (pid, p, p + pid),
        )
    for pos, (song, providers) in enumerate(copies):
        cid = str(song)
        conn.execute("INSERT OR IGNORE INTO tracks(canonical_id) VALUES (?)", (cid,))
        item = conn.execute(
            """INSERT INTO playlist_items(playlist_id,canonical_id,position,provider_item_meta_json)
               VALUES (?,?,?,'{"live":true}')""",
            (pid, cid, pos),
        ).lastrowid
        for p in PROVIDERS:
            catalog = _catalog(p, song)
            conn.execute(
                "INSERT OR IGNORE INTO track_provider_map(canonical_id,provider,catalog_id) "
                "VALUES (?,?,?)",
                (cid, p, catalog),
            )
            if p not in providers:
                continue
            handle = _handle(p, item)
            index = len(members[p])
            key = handle or f"{index}:{catalog}"
            conn.execute(
                """INSERT INTO playlist_item_provider_map
                   (playlist_item_id,provider,provider_item_id) VALUES (?,?,?)""",
                (item, p, f"{p}{pid}:{key}"),
            )
            members[p].append(
                dict(
                    item_id=item,
                    canonical_id=cid,
                    catalog_id=catalog,
                    library_item_id=handle,
                    position=index,
                )
            )
    for p, rows in members.items():
        _save(conn, p, rows, pid)
    return members


def _save(conn, p, rows, pid):
    for name in ("playlist:" + pid, "live:playlist:" + pid):
        _write_snapshot(conn, p, name, {"items": rows}, utcnow())
