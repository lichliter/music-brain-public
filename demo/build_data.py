"""Rebuild the browser fixture with uv run demo/build_data.py. No provider clients or live data."""

import json
import socket
from contextlib import chdir
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from music_brain import sync_status
from music_brain.concerts import service
from music_brain.config import Settings
from music_brain.matching import review_pairs
from music_brain.matching.normalize import normalize_text
from music_brain.playlist_sync import double_cards, engine, likes, vibes
from music_brain.playlist_sync.identity import Identity
from music_brain.playlist_sync.model import (
    PROVIDERS,
    CopyRead,
    CopyState,
    Entry,
    Want,
    plan_playlist,
)

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "frontend/src/demo/library.json"
NOW = datetime(2030, 4, 10, 18, tzinfo=UTC)
RECORDS = [line.split("|") for line in (HERE / "records.txt").read_text().splitlines()]
LISTS = [
    "Sunday in Socks",
    "Ferry After Midnight",
    "Kitchen Windows",
    "Night Bus Beats",
    "Disco Breakfast",
    "Long Way to the Pier",
    "Poolside Polaroids",
    "Autumn in Stereo",
]
SWIPE = [1, 15, 6, 20, 29, 22, 54, 37, 84, 66, 71, 95]
REVIEWS = {
    2: "multiple_candidates",
    12: "album",
    25: "album_mismatch",
    34: "missing_metadata",
    49: "duration_mismatch",
    58: "version_mismatch",
}
UPLOADS = {34, 89, 90, 133, 134, 155}


def stamp(minutes=0):
    return (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def catalog(i):
    # One sound per recording. The number also identifies the sound in browser previews.
    return str(80000000000 + i)


def song(i):
    artist, album, *rest = RECORDS[(i - 1) // 4]
    slot = (i - 1) % 4
    if slot == 3:
        album = rest[3]
    return dict(
        artist=artist,
        album=album,
        title=rest[slot if slot < 3 else 4],
        duration_ms=(153 + i * 43 % 136) * 1000,
        isrc=f"QZDMB300{i:04}",
        source_type="upload" if i in UPLOADS else "catalog",
        artwork_url=f"https://i.scdn.co/demo/{(i - 1) // 4 * 2 + (slot == 3)}",
    )


def available(i):
    if i in UPLOADS:
        return ["ytm"]
    if i in REVIEWS:
        return ["spotify" if i % 2 == 0 else "apple"]
    if i in (40, 161):
        return ["spotify", "apple"] if i == 40 else ["ytm"]
    if i % 13 == 0:
        return [PROVIDERS[i % 3]]
    return [p for k, p in enumerate(PROVIDERS) if i % 8 != k]


def tracks(db):
    db.execute(
        "UPDATE provider_accounts SET auth_status='connected',updated_at=?,last_verified_at=?",
        (stamp(17), stamp(17)),
    )
    db.execute("UPDATE sync_settings SET updated_at=?", (stamp(5400),))
    for i in range(1, 162):
        s = (
            song(i)
            if i != 161
            else dict(
                song(40), album="A Tiny Parade · Expanded", artwork_url="https://i.scdn.co/demo/83"
            )
        )
        cid = f"s{i}"
        fields = [s[key] for key in ("artist", "title", "album")]
        db.execute(
            """INSERT INTO tracks(canonical_id, display_artist, display_title, display_album,
            norm_artist, norm_title, norm_album, isrc, duration_ms, source_type, artwork_url)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                *fields,
                *map(normalize_text, fields),
                s["isrc"],
                s["duration_ms"],
                s["source_type"],
                s["artwork_url"],
            ),
        )
        if i % 5 not in (2, 3) or i in SWIPE or i in (2, 161):
            db.execute(
                "INSERT INTO likes(canonical_id,liked_at) VALUES (?,?)", (cid, stamp(i * 39))
            )
        for p in available(i):
            raw = dict(s, catalog_id=catalog(i), provider=p)
            db.execute(
                """INSERT INTO track_provider_map
                (canonical_id,provider,catalog_id,match_tier,raw_json,updated_at)
                VALUES (?,?,?,?,?,?)""",
                (
                    cid,
                    p,
                    catalog(i),
                    "strict_meta" if p == "ytm" else "isrc",
                    json.dumps(raw),
                    stamp(17),
                ),
            )
        if i in REVIEWS:
            review(db, i, raw)


def review(db, i, source):
    p = "apple" if source["provider"] == "spotify" else "spotify"
    other = dict(song(i), provider=p, catalog_id=catalog(i), source_type="catalog")
    choices = [other]
    if i in (2, 25, 34, 49):
        # The same code on both services would have matched by itself.
        other["isrc"] = f"QZDMB400{i:04}"
    if i == 2:
        choices.append(
            dict(
                other,
                album="Live at the Marigold Lift",
                duration_ms=329000,
                isrc=None,
                catalog_id=catalog(202),
                artwork_url="https://i.scdn.co/demo/80",
            )
        )
    if i == 12:
        other["album"] += " - Single"
    if i == 25:
        other.update(
            album=other["album"] + " · Silver Edition (Remastered)",
            artwork_url="https://i.scdn.co/demo/81",
        )
    if i == 49:
        other["duration_ms"] += 6500
    if i == 58:
        other.update(
            title=other["title"] + " (Club Edit)",
            duration_ms=275000,
            isrc=None,
            catalog_id=catalog(258),
            artwork_url="https://i.scdn.co/demo/82",
        )
    db.execute(
        """INSERT INTO review_queue (review_id,source_provider,target_provider,canonical_id,
        source_track_json,candidates_json,reason,created_at) VALUES (?,?,?,?,?,?,?,?)""",
        (
            f"r{i}",
            source["provider"],
            p,
            f"s{i}",
            json.dumps(source),
            json.dumps(choices),
            REVIEWS[i],
            stamp(i * 50),
        ),
    )

    if i == 2:
        note = "The live take runs 90 seconds longer. Check the album before you bind."
        db.execute(
            "UPDATE review_queue SET research_json=? WHERE review_id='r2'",
            (json.dumps(dict(note=note, sources=[], candidate=None)),),
        )


def questions(db, settings):
    # Pinned inventory comparisons. The Apple files have no store numbers.
    items = [
        review_pairs.make_item(
            db,
            ytm_id=catalog(i),
            apple_id=f"i.demo{i}",
            optional=True,
            context="Compare these two private copies.",
            inventory=dict(
                cloud="Uploaded",
                **{k: song(i)[k] for k in ("artist", "album", "title", "duration_ms")},
            ),
        )
        for i in (89, 133, 134)
    ]
    folder = settings.data_dir / "review-questions"
    folder.mkdir(mode=0o700)
    path = folder / "pairs.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"version": 1, "items": items}))

    pairs = []
    for i in (90, 155):
        copy = dict(song(i), seconds=song(i)["duration_ms"] // 1000, apple=False, playlists={})
        pairs.append(
            {"keep": dict(copy, video=catalog(i)), "delete": dict(copy, video=f"extra{i}")}
        )
    double_cards.save_list(settings, {"uploads": pairs})


def shared_like(db):
    db.execute("INSERT INTO recording_groups(group_id) VALUES ('g40')")
    db.execute(
        "INSERT INTO track_provider_fallbacks VALUES ('s161','spotify','s40',?,?)",
        (stamp(90), stamp(90)),
    )
    for cid in ("s40", "s161"):
        db.execute(
            "INSERT INTO recording_group_members(canonical_id,group_id) VALUES (?,'g40')", (cid,)
        )
        db.execute(
            """INSERT INTO like_fallback_claims VALUES
            ('spotify','likes',?,'s40',?,?,'g40',1,NULL,?,?)""",
            (
                catalog(40),
                cid,
                "exact" if cid == "s40" else "recording_fallback",
                stamp(99),
                stamp(99),
            ),
        )
    db.execute(
        "INSERT INTO shared_like_absences VALUES ('spotify','likes',?,?)", (catalog(40), stamp(17))
    )
    for scope in ("likes", "live:likes"):
        rows = [] if scope == "likes" else [{"catalog_id": catalog(40), "canonical_id": "s40"}]
        db.execute(
            """INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json,captured_at)
            VALUES ('spotify',?,'demo',?,?)""",
            (scope, json.dumps(rows), stamp(17)),
        )


def lists(db):
    ident = Identity(db)
    liked = [int(r[0][1:]) for r in db.execute("SELECT canonical_id FROM likes ORDER BY 1")]

    def entries(ids, p):
        return [Entry(catalog(i), catalog(i), f"s{i}") for i in ids if p in available(i)]

    def wants(ids):
        return {f"s{i}": Want(1, available(i)[0], catalog(i)) for i in ids}

    likes.save(
        db,
        {k: v.dump() for k, v in wants(liked).items()},
        {p: CopyState("likes", entries(liked, p)) for p in PROVIDERS},
    )
    pool = [i for i in range(1, 161) if len(available(i)) == 3 and i not in SWIPE]
    for n, name in enumerate(LISTS):
        pid = f"p{n}"
        mode = {6: "ignored", 7: "from_ytm"}.get(n, "two_way")
        db.execute(
            "INSERT INTO playlists(playlist_id,name,sync_mode) VALUES (?,?,?)", (pid, name, mode)
        )
        if n < 5:
            db.execute("INSERT INTO vibes(playlist_id,place) VALUES (?,?)", (pid, n + 1))
        ids = Random(103 + n).sample(pool, [21, 15, 28, 23, 17, 44, 12, 30][n])
        providers = PROVIDERS if n != 6 else ["spotify"]
        states = {p: CopyState(pid + p, entries(ids, p)) for p in providers}
        desired = wants(ids)
        if n == 5:
            reads = {
                p: CopyRead(s.remote_id, "complete", s.entries[18:] if p == "ytm" else s.entries)
                for p, s in states.items()
            }
            plan = plan_playlist(
                pid, mirror=False, desired=desired, states=states, reads=reads, ident=ident
            )
            limits = dict(db.execute("SELECT * FROM sync_settings").fetchone())
            held = engine.apply_limits([plan], limits, ident)
            assert sum(item["count"] for item in held) == 36
            desired, states = plan.desired, plan.states
        db.execute(
            "INSERT INTO playlist_sync_state VALUES (?,?,?,?)",
            (pid, json.dumps({k: v.dump() for k, v in desired.items()}), stamp(999), stamp(17)),
        )
        for p, s in states.items():
            db.execute(
                """INSERT INTO playlist_provider_map
                (playlist_id,provider,provider_playlist_id) VALUES (?,?,?)""",
                (pid, p, s.remote_id),
            )
            db.execute(
                "INSERT INTO playlist_sync_copies VALUES (?,?,?,?,?)",
                (pid, p, s.remote_id, json.dumps(s.dump()), stamp(17)),
            )
        db.executemany(
            "INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES(?,?,?)",
            [(pid, cid, j) for j, cid in enumerate(desired)],
        )
    for j, i in enumerate(SWIPE):
        pick = (i - 1) // 4 % 5
        vibes._save(
            db,
            f"s{i}",
            stamp(135 - j),
            guess=[f"p{pick}"] + (["p2"] if j % 3 == 0 and pick != 2 else []),
        )


def receipts(db, root):
    remaining = {p: [i for i in SWIPE if p in available(i)] for p in PROVIDERS}
    for j in range(12):
        age = 17 + 120 * j
        folder = (
            root
            / "playlist-sync"
            / (NOW - timedelta(minutes=age)).strftime("%Y%m%dT%H%M%S.%fZ-routine")
        )
        folder.mkdir(parents=True)
        p = PROVIDERS[(j + 1) % 3]
        count = [3, 2, 0, 1, 0, 2, 0, 1, 3, 0, 1, 0][j]
        group, remaining[p] = remaining[p][:count], remaining[p][count:]
        changes = [song(i)["artist"] + " — " + song(i)["title"] for i in group]
        receipt = dict(
            status="applied",
            started_at=stamp(age + 2),
            sent={p + "_add": len(group)},
            reads={"statuses": {k + ":complete": 8 for k in PROVIDERS}},
            details=[dict(playlist_id="likes", name=likes.NAME, copies={p: {"add": changes}})],
        )
        (folder / "receipt.json").write_text(json.dumps(receipt))
        for i in group:
            db.execute(
                """INSERT INTO recording_events
                (event_id,recorded_at,canonical_id,artist,title,album,provider,scope,
                 kind,action,run_mode)
                SELECT ?,?,canonical_id,display_artist,display_title,display_album,?,
                'likes','confirmed',
                'add','routine' FROM tracks WHERE canonical_id=?""",
                (f"e{j}-{i}", stamp(age), p, f"s{i}"),
            )


def concerts(db):
    db.execute(
        """UPDATE concert_cities SET name='Briarbell Bay', latitude=30, longitude=-132,
               jambase_metro_id='', last_refresh_at=?""",
        (stamp(1440),),
    )
    venues = [
        "The Marigold Lift",
        "Orchard Glassworks",
        "Lemon Wharf Hall",
        "The Indigo Cable",
        "Tideclock Pavilion",
        "Fern & Piston",
    ]
    for j, d in enumerate([2, 4, 9, 12, 16, 23, 30, 37, 46, 53, 64, 72, 86, 97, 123, 154]):
        day = (NOW.date() + timedelta(days=d)).isoformat()
        artists = [RECORDS[j * 2][0]]
        if j % 3 == 0:
            artists.append(RECORDS[j * 2 + 1][0])
        event = dict(
            source_event_id=f"gig{j}",
            title=" + ".join(artists),
            start_date=day,
            start=day + ("T20:30:00" if j % 2 else "T19:00:00"),
            venue=venues[j % 6],
            latitude=30 + 0.033 * (1 + j % 6),
            longitude=-132,
            city="Briarbell Bay",
            performers=[dict(name=a, key=normalize_text(a)) for a in artists],
            price_min=12 + j,
            price_max=32 + j,
            ticket_links=[
                dict(url=f"https://tickets.invalid/{j}", name="Box office", primary=True)
            ],
        )
        db.execute(
            """INSERT INTO concert_events(city_id,source,source_event_id,start_date,event_json)
            VALUES (1,?,?,?,?)""",
            ("seatgeek" if j % 2 else "jambase", f"gig{j}", day, json.dumps(event)),
        )


def build(root):
    from music_brain.app import create_app

    settings = Settings(data_dir=root, public_url="", read_only=False, _env_file=None)
    app = create_app(settings)
    with TestClient(app) as client:
        with app.state.db.transaction() as db:
            tracks(db)
            shared_like(db)
            lists(db)
            questions(db, settings)
            receipts(db, root)
            concerts(db)

        def get(path):
            result = client.get("/api/" + path)
            result.raise_for_status()
            return result.json()

        paths = (
            "status audit/tracks?limit=200 reviews swipe clean-ups doubles review-questions "
            "likes/holds audit/status audit/playlists settings/reconciliation history report "
            "sync/automatic concerts concerts/cities concerts/settings concerts/sources "
            "concerts/feeds concerts/ignores concerts/refresh/status"
        )
        data = {path.split("?")[0]: get(path) for path in paths.split()}
        assert data["audit/tracks"]["total"] == len(data["audit/tracks"]["tracks"])
        assert data["review-questions"]["optional"] and data["likes/holds"]["total"] == 2
        data["artists"] = {
            a["norm_artist"]: get(f"concerts/artists/{a['norm_artist']}/tracks")
            for show in data["concerts"]
            for a in show["matched_artists"]
        }
        data["sync/automatic"]["next_at"] = stamp(-101)
        data["sync/automatic"]["spotify_requests"] = {"used": 318, "limit": sync_status.TARGET}
        return {"now": stamp(), **data}


if __name__ == "__main__":
    # Import the ASGI app inside the sandbox, so even its default instance sees an empty cwd.
    with (
        TemporaryDirectory() as tmp,
        chdir(tmp),
        patch.dict("os.environ", {}, clear=True),
        patch.object(socket.socket, "connect", side_effect=AssertionError("Offline build")),
        patch.object(sync_status, "_units", return_value={}),
        patch.object(sync_status.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10)),
        patch.object(sync_status, "datetime", wraps=datetime) as clock,
        patch.object(service, "datetime", wraps=datetime) as shows,
    ):
        clock.now.return_value = shows.now.return_value = NOW
        data = build(Path(tmp))
        OUT.write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        )
