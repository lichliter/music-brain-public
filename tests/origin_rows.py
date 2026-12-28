"""Synthetic rows left by historical Apple origin reviews."""

import json

from music_brain.db import utcnow
from music_brain.history import RecordingEvent, record_events
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.normalize import normalize_album
from music_brain.matching.recording_groups import link_canonical_aliases

NEW = "11111111-1111-4111-8111-111111111111"
IDS = {"apple": "123456789", "spotify": "s" * 22, "ytm": "y" * 11}
APPLE = dict(canonical_id="saved", catalog_id=IDS["apple"], library_item_id="i.saved")


def _bind(conn, provider, **fields):
    handle = APPLE["library_item_id"] if provider == "apple" else None
    raw = dict(provider=provider, catalog_id=IDS[provider], library_item_id=handle,
               artist="Singer", title="Song", album="Album", duration_ms=180000) | fields
    conn.execute("""
        INSERT INTO track_provider_map(canonical_id,provider,catalog_id,library_item_id,
            raw_json,match_tier) VALUES('saved',?,?,?,?,'strict_meta')
    """, (provider, IDS[provider], handle, json.dumps(raw)))


def _rows(conn, table, where="1"):
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY rowid")]


def _playlist(conn, pid, copies, mode="two_way", *, owner="saved"):
    conn.execute(
        "INSERT INTO playlists(playlist_id,name,sync_mode) VALUES(?,?,?)", (pid, pid, mode)
    )
    entries = {}
    ids = []
    for position, providers in enumerate(copies):
        iid = conn.execute("""
            INSERT INTO playlist_items(playlist_id,canonical_id,position)
            VALUES(?,?,?)
        """, (pid, owner, position)).lastrowid
        ids.append(iid)
        for p in providers:
            remote = f"{p}-{pid}"
            handle = {"apple": "i.saved", "ytm": f"set-{position}"}.get(p)
            locator = handle or f"{position}:{IDS[p]}"
            conn.execute("""
                INSERT OR IGNORE INTO playlist_provider_map
                    (playlist_id,provider,provider_playlist_id)
                VALUES(?,?,?)
            """, (pid, p, remote))
            conn.execute("""
                INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
                VALUES(?,?,?)
            """, (iid, p, f"{remote}:{locator}"))
            entries.setdefault(p, []).append(dict(
                item_id=iid, position=position, canonical_id=owner, catalog_id=IDS[p],
                library_item_id=handle,
            ))
    for p, rows in entries.items():
        for prefix in ("", "live:"):
            _write_snapshot(conn, p, f"{prefix}playlist:{pid}", {"items": rows}, utcnow())
    return ids


def _redirect(conn, provider="ytm"):
    conn.execute("INSERT INTO tracks(canonical_id) VALUES('sibling')")
    link_canonical_aliases(conn, "saved", "sibling", auto_fill_unavailable=False)
    conn.execute("""
        INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id)
        VALUES('sibling',?,'saved')
    """, (provider,))


def _hold(conn):
    conn.execute("""
        UPDATE track_provider_map SET raw_json=json_set(raw_json,
            '$.source_type','upload','$.apple_cloud_status','Matched')
        WHERE provider='apple' AND canonical_id='saved'
    """)
    raw = json.loads(conn.execute(
        "SELECT raw_json FROM track_provider_map WHERE provider='apple' AND canonical_id='saved'"
    ).fetchone()[0])
    source = dict(
        canonical_id="saved", provider="apple", catalog_id=IDS["apple"], source_type="upload",
        artist="Singer", title=raw["title"], album="Album", duration_ms=180000,
        isrc=raw.get("isrc"), artwork_url=None, explicit=None, content_rating=None,
        provider_url="https://music.apple.com/us/song/" + IDS["apple"],
        audio_traits=[], apple_cloud_status="Matched", is_alias=False,
    )
    research = dict(note="Apple marks this file as Matched. The earlier split is still in use. "
                         "Keep the Apple file separate from public catalog recordings. Check the "
                         "existing copies and playlist history before splitting.",
                    candidate=None, sources=[])
    conn.execute("""
        INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
            source_track_json,reason,research_json)
        VALUES('origin','saved','apple','apple',?,'binding_conflict',?)
    """, (json.dumps(source), json.dumps(research)))
    return "origin"


def _split_rows(conn, *, veto=False, moved=("spotify",)):
    """Seed a resolved Matched file and its linked catalog release."""
    now = utcnow()
    decision = dict(action="apple_origin_correction", original_canonical_id="saved",
                    new_canonical_id=NEW, cloud_status="Matched", moved_providers=moved)
    conn.execute("""
        UPDATE review_queue SET status='resolved',resolved_at=?,resolution_json=?
        WHERE review_id='origin'
    """, (now, json.dumps(decision)))
    raw = {p: json.loads(data) for p, data in conn.execute(
        "SELECT provider,raw_json FROM track_provider_map WHERE canonical_id='saved'"
    )}
    apple = raw["apple"]
    conn.execute("""
        UPDATE tracks SET source_type='upload',display_title=?,display_artist='Singer',
            display_album='Album',norm_artist='singer',norm_title='song',norm_album='album',
            isrc=?,duration_ms=180000 WHERE canonical_id='saved'
    """, (apple["title"], apple.get("isrc")))
    public = raw[moved[0]]
    conn.execute("""
        INSERT INTO tracks(canonical_id,source_type,display_title,display_artist,display_album,
                           norm_title,norm_artist,norm_album,isrc,duration_ms,artwork_url)
        VALUES(?,'catalog',?,'Singer',?,'song','singer',?,?,180000,?)
    """, (NEW, public["title"], public["album"], normalize_album(public["album"]),
          public.get("isrc"), public.get("artwork_url")))
    link_canonical_aliases(conn, "saved", NEW, auto_fill_unavailable=False)
    for p in moved:
        data = raw[p]
        if data.get("canonical_id") == "saved":
            data["canonical_id"] = NEW
        if veto:
            data.update(catalog_hold="apple_origin_split_veto", copy_conflict=True)
        conn.execute("""
            UPDATE track_provider_map SET canonical_id=?,raw_json=?,updated_at=?
            WHERE canonical_id='saved' AND provider=?
        """, (NEW, json.dumps(data), now, p))
        conn.execute("""
            UPDATE track_provider_fallbacks SET via_canonical_id=?
            WHERE provider=? AND via_canonical_id='saved'
        """, (NEW, p))
    conn.executemany("INSERT OR IGNORE INTO split_guards VALUES(?,?)", [
        (p, owner) for owner, providers in (("saved", raw.keys() - set(moved)), (NEW, moved))
        for p in IDS if p not in providers
    ])
    record_events(conn, [
        RecordingEvent(kind="confirmed", canonical_id="saved", reason="split_release",
                       run_id=NEW, catalog_keys=(("apple", IDS["apple"]),)),
        RecordingEvent(kind="confirmed", canonical_id=NEW, reason="split_release",
                       run_id=NEW, catalog_keys=tuple((p, IDS[p]) for p in moved)),
        RecordingEvent(kind="confirmed", canonical_id="saved", reason="verified",
                       provider="apple", run_id="apple-origin-Matched-" + NEW,
                       catalog_keys=(("apple", IDS["apple"]),)),
    ], recorded_at=now)
