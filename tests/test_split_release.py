"""Historical releases, all provider transports are in-memory."""

import json
import subprocess
import sys

import pytest

from music_brain.constants import PROVIDERS
from music_brain.db import utcnow
from music_brain.ingest.snapshots import _write_snapshot, spotify_time_vetoes
from music_brain.matching.merge_state import _rewrite_spotify_veto
from music_brain.matching.recording_groups import link_canonical_aliases
from music_brain.matching.split_release import (
    execute_split_release,
    list_split_release_candidates,
    preview_split_release,
)
from tests.claim_rows import store_claims
from tests.test_phase3_live_sync import snap
from tests.test_playlist_fallback_receipts import CAT

PATH = "/api/tracks/old/split-release"
ALBUM = {"A": "Wind Chime - Single", "B": "Orchard Signals"}


def seed(db, *, missing=False, liked="AB"):
    selected = []
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tracks(canonical_id,display_artist,display_title,display_album)
            VALUES('old',"Wind Lamps",'Wind Chime',?)
        """,
            (ALBUM["A"],),
        )
        if liked:
            conn.execute("INSERT INTO likes(canonical_id) VALUES('old')")
        for p in PROVIDERS:
            rows = []
            for release in "A" if missing and p == "spotify" else "AB":
                catalog = CAT[p][release]
                raw = dict(
                    artist="Wind Lamps",
                    title="Wind Chime",
                    album=ALBUM[release],
                    duration_ms=120000,
                    isrc="KRABC1234567",
                )
                table = "track_provider_map" if release == "A" else "track_provider_aliases"
                conn.execute(
                    f"INSERT INTO {table}(canonical_id,provider,catalog_id,raw_json) "
                    "VALUES('old',?,?,?)",
                    (p, catalog, json.dumps(raw)),
                )
                if release == "B":
                    selected.append((p, catalog))
                if release in liked:
                    rows.append(dict(canonical_id="old", catalog_id=catalog))
            for prefix in ("", "live:"):
                _write_snapshot(conn, p, prefix + "likes", rows, utcnow())
    return selected


def split(db, selected, *, allow_remote_changes=False, **opts):
    with db.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        preview = preview_split_release(conn, "old", selected, **opts)
    result = execute_split_release(
        db,
        "old",
        selected,
        expected_split_revision=preview["split_revision"],
        allow_remote_changes=allow_remote_changes,
        **opts,
    )
    with db.connect() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert (
            conn.execute(
                "SELECT count(*) FROM recording_events WHERE reason='split_release'"
            ).fetchone()[0]
            == 2
        )
    return preview, result


def test_release_history_standalone_import():
    subprocess.run(
        [sys.executable, "-c", "import music_brain.matching.release_history"], check=True
    )


@pytest.fixture
def release_catalog(client):
    with client.app.state.db.transaction() as conn:
        conn.execute("""
            INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) VALUES
            ('blue','DJ Ivalo','Arcwing Story','River'),
            ('merged','DJ Ivalo','Moth Dance','Original'),
            ('noise','DJ Ivalo','Ordinary','Spelling'),
            ('same','DJ Ivalo','Regional','Original')
        """)
        conn.execute("INSERT INTO likes(canonical_id) VALUES('blue')")
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json) VALUES
            ('blue','spotify','s1',json_object('album','River')),
            ('blue','apple','101',json_object('album','Prism')),
            ('blue','ytm','y1',json_object('album','Prism')),
            ('merged','spotify','s2',json_object('album','Original')),
            ('merged','apple','102',json_object('album','Anthology')),
            ('noise','spotify','s3',json_object('album','Spelling')),
            ('noise','apple','103',json_object('album','Speling')),
            ('same','spotify','s4',json_object('album','Original'))
        """)
        conn.execute("""
            INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) VALUES
            ('blue','ytm','y1-alt',json_object('album','River')),
            ('same','spotify','s4-alt',json_object('album','Original'))
        """)
        conn.execute("""
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason,status,resolution_json)
            VALUES('r','merged','apple','spotify',json_object('catalog_id','102'),
                json_array(json_object('catalog_id','s2')), 'duplicate_recording','resolved',
                json_object('action','merge'))
        """)
    return client


def test_inventory_sources(release_catalog):
    client = release_catalog
    path = "/api/audit/split-release-candidates?classification=cross_release"
    default = client.get(path).json()
    assert default == client.get(path + "&source=all").json()
    assert default["total"] == 3
    assert {
        c["canonical_id"]: (c["has_aliases"], c["has_merge_history"]) for c in default["candidates"]
    } == {"blue": (True, False), "merged": (False, True), "noise": (False, False)}
    for source, expected in [
        ("aliased", ["blue"]),
        ("merged", ["merged"]),
        ("actionable", ["blue", "merged"]),
    ]:
        page = client.get(path + "&source=" + source).json()
        assert page["total"] == len(expected)
        assert [c["canonical_id"] for c in page["candidates"]] == expected
    blue = default["candidates"][0]
    assert [g["album"] for g in blue["clusters"]] == ["Prism"]
    assert all(not b["is_alias"] for b in blue["clusters"][0]["bindings"])
    assert client.get(path + "&source=actionable&q=y1-alt").json()["candidates"] == [blue]
    assert client.get(path + "&source=bad").status_code == 400


def test_split_page_pairs_live_bindings_from_related_review(release_catalog):
    client = release_catalog
    db = client.app.state.db
    path = "/api/audit/tracks?release_state=split_candidates&q=Arcwing"
    with db.transaction() as conn:
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
            VALUES('noise','ytm','otherVideo1',json_object('album','Compilation',
                'duration_ms',203000,'provider_url','https://unsafe.example/'))
        """)
        conn.execute("""
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason,research_json)
            VALUES('listen','noise','ytm','apple',json_object('catalog_id','otherVideo1'),
                json_array(json_object('catalog_id','101','canonical_id','stale')),
                'duration_mismatch',json_object('note','Compare from 3:08',
                'candidate',json_object('catalog_id','101','provider','apple')))
        """)
    (track,) = client.get(path).json()["tracks"]
    (comparison,) = track["listening_comparisons"]
    assert comparison["review_id"] == "listen"
    assert comparison["note"] == "Compare from 3:08"
    videos = [r for r in comparison["recordings"] if r["provider"] == "ytm"]
    assert [v["catalog_id"] for v in videos] == ["otherVideo1", "y1", "y1-alt"]
    assert videos[0] == dict(
        provider="ytm", catalog_id="otherVideo1", title="", album="Compilation",
        duration_ms=203000, provider_url="https://music.youtube.com/watch?v=otherVideo1",
    )
    normal = client.get("/api/audit/tracks?q=Arcwing").json()["tracks"][0]
    assert "listening_comparisons" not in normal
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET raw_json=? WHERE catalog_id='otherVideo1'",
                     (json.dumps(dict(source_type="upload")),))
    assert "otherVideo1" not in client.get(path).text
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET status='unavailable' WHERE catalog_id='otherVideo1'"
        )
    assert "listening_comparisons" not in client.get(path).json()["tracks"][0]
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET status='active' WHERE catalog_id='otherVideo1'")
        conn.execute("UPDATE review_queue SET status='resolved' WHERE review_id='listen'")
    assert "listening_comparisons" not in client.get(path).json()["tracks"][0]


def test_review_id_limits_page_to_requested_decision(release_catalog):
    client = release_catalog
    url = "/api/reviews?status=all&review_id="
    assert client.get(url + "unknown").json()["total"] == 0
    assert client.get(url + "r").json()["reviews"][0]["review_id"] == "r"
    assert client.get("/api/reviews?review_id=r").json()["total"] == 0


def test_library_split_candidates(release_catalog):
    client = release_catalog
    path = "/api/audit/tracks?release_state=split_candidates"
    result = client.get(path).json()
    assert result["total"] == 2
    assert [t["canonical_id"] for t in result["tracks"]] == ["blue", "merged"]
    assert all(t["can_split_release"] for t in result["tracks"])
    page = client.get(path + "&limit=1&offset=1").json()
    assert page["total"] == 2
    assert page["tracks"] == result["tracks"][1:]
    combined = path + "&q=Ivalo&provider=apple&overlap=all_three&liked_only=true"
    assert client.get(combined).json()["tracks"] == result["tracks"][:1]
    for query in ["q=y1-alt", "provider=ytm", "overlap=all_three", "liked_only=true"]:
        assert client.get(path + "&" + query).json()["tracks"] == result["tracks"][:1]
    # A surviving source alone is insufficient after the recorded destination disappears.
    with client.app.state.db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET catalog_id='replacement' WHERE catalog_id='s2'")
    assert client.get(path).json()["tracks"] == result["tracks"][:1]
    bad = client.get("/api/audit/tracks?release_state=bad")
    assert bad.status_code == 400
    assert bad.json()["detail"] == "Unknown release filter."


def test_split_filter_pages_beyond_inventory_limit_and_requires_multiple_bindings(client):
    with client.app.state.db.transaction() as conn:
        conn.executemany(
            "INSERT INTO tracks(canonical_id,display_album) VALUES(?,'Original')",
            [(f"track-{n:03}",) for n in range(202)],
        )
        conn.execute("""
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status)
            SELECT canonical_id,'spotify',canonical_id,json_object('album','Original'),
                   CASE WHEN canonical_id='track-000' THEN 'unavailable' ELSE 'active' END
            FROM tracks
        """)
        conn.execute("""
            INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
            SELECT canonical_id,'spotify',canonical_id||'-alt',json_object('album','Other')
            FROM tracks
        """)
    inventory = client.get(
        "/api/audit/split-release-candidates?source=actionable&classification=cross_release"
        "&offset=200&limit=1"
    ).json()
    assert inventory["total"] == 202
    assert [c["canonical_id"] for c in inventory["candidates"]] == ["track-200"]
    page = client.get("/api/audit/tracks?release_state=split_candidates&offset=200").json()
    assert page["total"] == 201
    assert [t["canonical_id"] for t in page["tracks"]] == ["track-201"]


def test_library_linked_and_fill_ins(client):
    db = client.app.state.db
    _, result = split(db, seed(db, missing=True))
    new = result["new_canonical_id"]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('unlinked')")
    path = "/api/audit/tracks?release_state="
    assert client.get(path + "all").json()["total"] == 3
    linked = client.get(path + "linked").json()
    assert linked["total"] == 2
    assert {t["canonical_id"] for t in linked["tracks"]} == {"old", new}
    fills = client.get(path + "fallbacks").json()
    assert fills["total"] == 1
    assert fills["tracks"][0]["canonical_id"] == new
    assert fills["tracks"][0]["provider_fallbacks"]["spotify"]["via_canonical_id"] == "old"
    assert client.get(path + "fallbacks&provider=spotify").json()["total"] == 0
    exact = client.get(path + "linked&overlap=all_three").json()
    assert [t["canonical_id"] for t in exact["tracks"]] == ["old"]
    assert client.get(path + "split_candidates").json()["total"] == 0


def test_inventory(client):
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        for catalog, album in [("regional", "Wind Chime"), ("unknown", None)]:
            conn.execute(
                "INSERT INTO track_provider_aliases "
                "(canonical_id,provider,catalog_id,raw_json) VALUES('old','apple',?,?)",
                (catalog, json.dumps({"album": album})),
            )
        conn.execute("PRAGMA query_only=ON")
        page = list_split_release_candidates(conn, q="wind lamps")
        assert page["total"] == 1
        groups = {g["classification"]: g for g in page["candidates"][0]["clusters"]}
        assert groups["cross_release"]["provider_count"] == 3
        assert groups["ambiguous"]["bindings"][0]["catalog_id"] == "unknown"
        assert groups["same_release"]["bindings"][0]["catalog_id"] == "regional"
    path = "/api/audit/split-release-candidates"
    assert client.get(path + "?offset=1").json()["candidates"] == []
    assert client.get(path + "?classification=bad").status_code == 400
    assert client.get(path + "?classification=same_release").json()["candidates"][0][
        "clusters"
    ] == [groups["same_release"]]


def test_playlist_replay(client):
    missing = True
    db = client.app.state.db
    selected = seed(db, missing=missing)
    with db.transaction() as conn:
        conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','p')")
        for i in range(2):
            conn.execute(
                "INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES('p','old',?)",
                (i,),
            )
        for p in PROVIDERS:
            releases = "AA" if missing and p == "spotify" else "AB"
            conn.execute(
                "INSERT INTO playlist_provider_map(playlist_id,provider,provider_playlist_id) "
                "VALUES('p',?,'p')", (p,),
            )
            entries = []
            for pos, release in enumerate(releases):
                catalog = CAT[p][release]
                item = {"apple": "i." + catalog, "ytm": f"set-{pos}"}.get(p)
                handle = item or f"{pos}:{catalog}"
                conn.execute(
                    "INSERT INTO playlist_item_provider_map "
                    "(playlist_item_id,provider,provider_item_id) VALUES(?,?,?)",
                    (pos + 1, p, "p:" + handle),
                )
                entries.append(
                    dict(
                        item_id=pos + 1,
                        canonical_id="old",
                        catalog_id=catalog,
                        library_item_id=item,
                    )
                )
            _write_snapshot(conn, p, "live:playlist:p", entries, utcnow())
            _write_snapshot(
                conn,
                p,
                "playlist:p",
                {"items": [{**e, "item_id": None} for e in entries]},
                utcnow(),
            )
    preview, result = split(db, selected)
    new = result["new_canonical_id"]
    assert len(preview["extracted_bindings"]) == len(selected)
    assert len(preview["remaining_bindings"]) == 3
    assert len(preview["split_revision"]) == 64
    assert preview["likes_effect"]["extracted_liked"]
    occurrence = preview["playlists_effect"][0]["occurrences"][1]
    assert occurrence["ambiguous"] == missing
    assert occurrence["move"] != missing
    assert result["group_revision"] == 1
    with db.connect() as conn:
        assert dict(conn.execute("SELECT canonical_id,display_album FROM tracks")) == {
            "old": ALBUM["A"],
            new: ALBUM["B"],
        }
        assert conn.execute("SELECT count(*) FROM track_provider_aliases").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM track_provider_map WHERE status='active'"
        ).fetchone()[0] == 3 + len(selected)
        assert dict(conn.execute("SELECT id,canonical_id FROM playlist_items")) == {
            1: "old",
            2: "old" if missing else new,
        }
        assert dict(conn.execute("SELECT canonical_id,provider FROM track_provider_fallbacks")) == (
            {new: "spotify"} if missing else {}
        )
        assert dict(conn.execute("SELECT canonical_id,provider FROM split_guards")) == (
            {new: "spotify"} if missing else {}
        )
    for p in ("apple", "ytm"):
        entry = snap(db, p, "live:playlist:p")[1]
        assert entry["canonical_id"] == "old" and entry["binding_canonical_id"] == new
        assert entry["representation"] == "recording_fallback"
        assert entry["group_id"] == result["group_id"]


@pytest.mark.parametrize("missing,liked", [(True, 'AB'), (False, 'A')])
def test_like_replay(client, missing, liked):
    db = client.app.state.db
    selected = seed(db, missing=missing, liked=liked)
    preview, result = split(db, selected)
    new = result["new_canonical_id"]
    with db.connect() as conn:
        likes = dict(conn.execute("SELECT canonical_id,is_liked AND deleted_at IS NULL FROM likes"))
    assert bool(likes.get(new)) == ("B" in liked)
    assert bool(likes.get("old")) == ("A" in liked)
    assert result["likes_split"] == preview["likes_effect"]
    for p, _catalog in selected:
        for scope in ("likes", "live:likes"):
            assert {r["catalog_id"]: r["canonical_id"] for r in snap(db, p, scope)} == {
                CAT[p][r]: "old" if r == "A" else new for r in liked
            }


def test_promote_and_repin(client):
    db = client.app.state.db
    seed(db)
    selected = [(p, CAT[p]["A"]) for p in PROVIDERS]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('C')")
        _write_snapshot(conn, "spotify", "veto:likes", {}, utcnow())
        _rewrite_spotify_veto(conn, {"C": "2026-01-01T00:00:00Z"}, set())
        conn.execute("UPDATE sync_snapshots SET latest_read_complete=0 WHERE scope='likes'")
    preview, result = split(db, selected, link_as_alias=False)
    assert not result["group_id"]
    assert all(b["promoted"] for b in preview["remaining_bindings"])
    with db.connect() as conn:
        assert spotify_time_vetoes(conn) == {"C": "2026-01-01T00:00:00Z"}
        assert dict(
            conn.execute(
                "SELECT provider,catalog_id FROM track_provider_map WHERE canonical_id='old'"
            )
        ) == {p: CAT[p]["B"] for p in PROVIDERS}
        assert not conn.execute(
            "SELECT 1 FROM sync_snapshots WHERE scope='likes' AND latest_read_complete"
        ).fetchone()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO sync_runs(run_id,mode,status) VALUES('r','audit','running')",
        (
            "INSERT INTO pending_playlist_writes VALUES('apple','playlist:p','p',"
            '\n       \'[{"canonical_id":"old"}]\')'
        ),
        "UPDATE sync_snapshots SET snapshot_json='[]' WHERE scope='live:likes'",
    ],
)
def test_conflict_on_confirm(client, sql):
    db = client.app.state.db
    body = {"bindings": seed(db)}
    revision = client.post(PATH + "/preview", json=body).json()["split_revision"]
    with db.transaction() as conn:
        conn.executescript(sql)
    response = client.post(PATH, json={**body, "expected_split_revision": revision})
    assert response.status_code == 409, response.text
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM track_provider_aliases").fetchone()[0] == 3


def test_validation_and_api(client):
    db = client.app.state.db
    body = {"bindings": [("apple", "22002")]}
    assert client.post(PATH + "/preview", json=body).status_code == 404
    selected = seed(db)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE provider='apple'",
            (json.dumps({"album": ALBUM["B"]}),),
        )
        assert list_split_release_candidates(conn)["total"] == 1
    all_keys = [(p, CAT[p]["A"]) for p in PROVIDERS]
    for invalid in [[], all_keys, [all_keys[0], selected[0]]]:
        assert client.post(PATH + "/preview", json={"bindings": invalid}).status_code == 400
    body = {"bindings": all_keys[:1], "auto_fill_unavailable": False}
    preview = client.post(PATH + "/preview", json=body).json()
    confirmed = {
        **body,
        "expected_split_revision": preview["split_revision"],
        "auto_fill_unavailable": False,
    }
    assert client.post(PATH, json=confirmed).status_code == 200
    assert client.post(PATH, json=confirmed).status_code == 409
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM track_provider_fallbacks").fetchone()


@pytest.mark.parametrize(
    "mode,old_liked,new_liked", [("both", True, True), ("move_to_extracted", False, True)]
)
def test_explicit_like_choices(client, mode, old_liked, new_liked):
    db = client.app.state.db
    selected = seed(db)
    preview, result = split(db, selected, like_mode=mode, allow_remote_changes=True)
    assert preview["likes_effect"]["original_liked"] == old_liked
    assert preview["likes_effect"]["extracted_liked"] == new_liked
    with db.connect() as conn:
        assert dict(
            conn.execute("SELECT canonical_id,is_liked AND deleted_at IS NULL FROM likes")
        ) == {
            "old": old_liked,
            result["new_canonical_id"]: new_liked,
        }


def test_apple_evidence(client):
    scope, complete, verified, liked = ("live:apple_library", False, True, False)
    db = client.app.state.db
    selected = seed(db, liked="A")
    with db.transaction() as conn:
        conn.execute("UPDATE sync_settings SET apple_likes_mapping='both'")
        item = dict(canonical_id="old", catalog_id=CAT["apple"]["B"], library_item_id="i.apple")
        _write_snapshot(conn, "apple", "apple_library", [item], utcnow())
        item["like_receipt_unverified"] = not verified
        _write_snapshot(conn, "apple", scope, [item], utcnow())
        conn.execute(
            "UPDATE sync_snapshots SET latest_read_complete=? WHERE scope=?", (complete, scope)
        )
    preview, result = split(db, selected, allow_remote_changes=True)
    assert preview["likes_effect"]["extracted_liked"] == liked
    assert snap(db, "apple", scope)[0]["canonical_id"] == result["new_canonical_id"]
    assert snap(db, "apple", "apple_library")[0]["canonical_id"] == result["new_canonical_id"]


def test_group_revision_and_fill_directions(client):
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases WHERE provider='spotify'")
    options = {"bindings": [["spotify", CAT["spotify"]["A"]]]}
    preview = client.post(PATH + "/preview", json=options).json()
    fills = preview["recording_group_effect"]["auto_fallbacks"]
    assert {f["provider"]: f["canonical_id"] for f in fills} == {
        "spotify": "old",
        "apple": None,
        "ytm": None,
    }
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('sibling')")
    response = client.post("/api/tracks/old/alias-links", json={"target_canonical_id": "sibling"})
    assert response.status_code == 200
    stale = {**options, "expected_split_revision": preview["split_revision"]}
    assert client.post(PATH, json=stale).status_code == 409
    preview, result = split(db, options["bindings"])
    new = result["new_canonical_id"]
    assert result["group_id"] == response.json()["group_id"]
    assert result["group_revision"] > 1
    with db.connect() as conn:
        assert dict(
            conn.execute(
                "SELECT canonical_id,via_canonical_id FROM track_provider_fallbacks "
                "WHERE provider='spotify'"
            )
        ) == {"old": new, "sibling": new}


def test_conflicting_album_cluster_and_legacy_handle(client):
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET library_item_id='i.abc' WHERE provider='apple'")
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('old','apple','i.abc')"
        )
        conn.execute(
            "UPDATE track_provider_aliases SET raw_json=json_set(raw_json, "
            "'$.duration_ms',210000) WHERE provider='spotify'"
        )
        page = list_split_release_candidates(conn)
        groups = {g["classification"]: g for g in page["candidates"][0]["clusters"]}
        assert groups["ambiguous"]["provider_count"] == 3
        assert groups["same_release"]["bindings"][0]["catalog_id"] == "i.abc"
    assert (
        client.post(PATH + "/preview", json={"bindings": [["apple", "i.abc"]]}).status_code == 409
    )


def test_transaction_rolls_back_on_late_failure(client, monkeypatch):
    from music_brain.matching import split_release

    db = client.app.state.db
    selected = seed(db)
    with db.connect() as conn:
        before = list(conn.iterdump())
        preview = preview_split_release(conn, "old", selected)

    def fail(*args, **kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(split_release, "record_events", fail)
    with pytest.raises(RuntimeError, match="audit failure"):
        execute_split_release(
            db, "old", selected, expected_split_revision=preview["split_revision"]
        )
    with db.connect() as conn:
        assert list(conn.iterdump()) == before


def test_evidence_preserves_explicit_unlike(client):
    db = client.app.state.db
    selected = seed(db, liked="B")
    with db.transaction() as conn:
        conn.execute("UPDATE likes SET is_liked=0, deleted_at='then', updated_at='later'")
        conn.execute("UPDATE sync_settings SET max_delete_ratio=1,initial_drift_policy='union'")
    preview, result = split(db, selected, link_as_alias=True, allow_remote_changes=True)
    new = result["new_canonical_id"]
    effect = preview["likes_effect"]
    assert not effect["extracted_liked"] and not effect["projected_adds"]
    assert {(r["provider"], r["catalog_id"]) for r in effect["projected_removes"]} == set(selected)
    with db.connect() as conn:
        assert tuple(
            conn.execute(
                "SELECT is_liked,deleted_at,updated_at FROM likes WHERE canonical_id=?", (new,)
            ).fetchone()
        ) == (0, "then", "later")
        assert dict(conn.execute("SELECT canonical_id, is_liked FROM likes")) == {"old": 0, new: 0}


def test_unlike_follows_even_incomplete_single_snapshot(client):
    scope = "live:likes"
    db = client.app.state.db
    selected = seed(db, liked="B")
    with db.transaction() as conn:
        conn.execute("UPDATE likes SET is_liked=0,deleted_at='then'")
        conn.execute("DELETE FROM sync_snapshots WHERE scope!=?", (scope,))
        conn.execute("UPDATE sync_snapshots SET latest_read_complete=0")
    _, result = split(db, selected, allow_remote_changes=True)
    with db.connect() as conn:
        assert dict(conn.execute("SELECT canonical_id,deleted_at FROM likes")) == {
            "old": "then",
            result["new_canonical_id"]: "then",
        }


def test_asymmetric_likes_require_acknowledgment(client):
    db = client.app.state.db
    selected = seed(db)
    with db.transaction() as conn:
        for p, releases in [("spotify", "A"), ("apple", "B"), ("ytm", "AB")]:
            entries = [dict(canonical_id="old", catalog_id=CAT[p][r]) for r in releases]
            for scope in ("live:likes", "likes"):
                _write_snapshot(conn, p, scope, entries, utcnow())
    body = {"bindings": selected}
    preview = client.post(PATH + "/preview", json=body).json()
    effect = preview["likes_effect"]
    assert effect["original_liked"] and effect["extracted_liked"]
    assert not effect["projected_removes"]
    expected = {("spotify", CAT["spotify"]["B"]), ("apple", CAT["apple"]["A"])}
    assert {(r["provider"], r["catalog_id"]) for r in effect["projected_adds"]} == expected
    assert all(any(catalog in w and p in w for w in preview["warnings"]) for p, catalog in expected)
    body["expected_split_revision"] = preview["split_revision"]
    assert client.post(PATH, json=body).status_code == 409
    assert client.post(PATH, json={**body, "allow_remote_changes": "true"}).status_code == 422
    assert client.post(PATH, json={**body, "allow_remote_changes": True}).status_code == 200


def test_removals_also_require_acknowledgment(client):
    body = {"bindings": seed(client.app.state.db), "like_mode": "keep_original"}
    preview = client.post(PATH + "/preview", json=body).json()
    assert len(preview["likes_effect"]["projected_removes"]) == 3
    assert not preview["likes_effect"]["projected_adds"]
    body["expected_split_revision"] = preview["split_revision"]
    assert client.post(PATH, json=body).status_code == 409
    assert client.post(PATH, json={**body, "allow_remote_changes": True}).status_code == 200


def test_fill_choice_is_part_of_revision(client):
    body = {"bindings": seed(client.app.state.db, missing=True)}
    preview = client.post(PATH + "/preview", json=body).json()
    body["auto_fill_unavailable"] = False
    second = client.post(PATH + "/preview", json=body).json()
    assert preview["recording_group_effect"]["auto_fallbacks"]
    assert not second["recording_group_effect"]["auto_fallbacks"]
    assert (
        client.post(
            PATH, json={**body, "expected_split_revision": preview["split_revision"]}
        ).status_code
        == 409
    )
    assert (
        client.post(
            PATH, json={**body, "expected_split_revision": second["split_revision"]}
        ).status_code
        == 200
    )


def test_split_does_not_invent_mirror_item_ids(client):
    db = client.app.state.db
    selected = seed(db)
    with db.transaction() as conn:
        conn.execute("INSERT INTO playlists(playlist_id,name,sync_mode) VALUES('p','P','from_ytm')")
        conn.execute(
            "INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES('p','old',0)"
        )
        for p in PROVIDERS:
            entry = dict(canonical_id="old", catalog_id=CAT[p]["B"])
            if p == "ytm":
                entry["item_id"] = 1
            _write_snapshot(conn, p, "live:playlist:p", [entry], utcnow())
    preview, result = split(db, selected)
    assert preview["playlists_effect"][0]["occurrences"][0]["move"]
    new = result["new_canonical_id"]
    assert snap(db, "ytm", "live:playlist:p")[0]["canonical_id"] == new
    assert snap(db, "ytm", "live:playlist:p")[0]["item_id"] == 1
    assert "item_id" not in snap(db, "apple", "live:playlist:p")[0]
    assert "item_id" not in snap(db, "spotify", "live:playlist:p")[0]


def test_split_sibling_claim_and_pointer(client):
    linked, release = (True, "B")
    db = client.app.state.db
    seed(db, liked="")
    catalog = CAT["spotify"][release]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('sibling')")
        conn.execute("INSERT INTO likes(canonical_id) VALUES('sibling')")
        conn.execute("INSERT INTO likes(canonical_id,is_liked,deleted_at) VALUES('old',0,'prior')")
        group = link_canonical_aliases(conn, "old", "sibling")
        entry = dict(
            canonical_id="sibling",
            binding_canonical_id="old",
            catalog_id=catalog,
            group_id=group["group_id"],
            group_revision=group["group_revision"],
            representation="recording_fallback",
        )
        store_claims(conn, "spotify", "likes", [entry])
        for scope in ("live:likes", "likes"):
            _write_snapshot(conn, "spotify", scope, [entry], utcnow())
    _, result = split(
        db,
        [("spotify", catalog)],
        link_as_alias=linked,
        auto_fill_unavailable=False,
    )
    new = result["new_canonical_id"]
    assert not result["likes_split"]["projected_adds"]
    assert not result["likes_split"]["projected_removes"]
    with db.connect() as conn:
        assert (
            conn.execute("SELECT deleted_at FROM likes WHERE canonical_id=?", (new,)).fetchone()[0]
            == "prior"
        )
        claim = dict(conn.execute("SELECT * FROM like_fallback_claims").fetchone())
        assert claim["logical_canonical_id"] == "sibling"
        if linked:
            assert (
                conn.execute(
                    "SELECT via_canonical_id FROM track_provider_fallbacks "
                    "WHERE canonical_id='sibling' AND provider='spotify'"
                ).fetchone()[0]
                == new
            )
    for row in [claim, snap(db, "spotify", "live:likes")[0], snap(db, "spotify")[0]]:
        assert row["representation"] == ("recording_fallback" if linked else "detached")
        assert row["binding_canonical_id"] == new
        assert row["group_id"] == group["group_id"]
        assert row["group_revision"] == result["group_revision"] > group["group_revision"]


@pytest.mark.parametrize("liked,absent", [('A', True), ('AB', False)])
def test_spotify_veto_tracks_physical_copy(client, liked, absent):
    db = client.app.state.db
    selected = seed(db, liked=liked)
    stamp = "2026-01-01T00:00:00Z"
    with db.transaction() as conn:
        _write_snapshot(conn, "spotify", "veto:likes", {}, utcnow())
        _rewrite_spotify_veto(conn, {"old": stamp}, {"old"} if absent else set())
    if liked == "AB":
        assert client.post(PATH + "/preview", json={"bindings": selected}).status_code == 409
        return
    _, result = split(db, selected)
    owner = result["new_canonical_id"] if liked == "B" else "old"
    with db.connect() as conn:
        assert spotify_time_vetoes(conn) == {owner: stamp}
        assert spotify_time_vetoes(conn, present_only=True) == ({} if absent else {owner: stamp})


def pending_pair(conn, source="old", target="peer"):
    conn.execute(
        """INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
             source_track_json,candidates_json,reason)
           VALUES(?,?,'apple','ytm','{}',?,'duplicate_recording')""",
        (source, source, json.dumps([dict(canonical_id=target)])),
    )


@pytest.mark.parametrize("change", ['reverse_review', 'guard', 'observed'])
def test_revision_pins_unselected_and_revocation_state(client, change):
    db = client.app.state.db
    seed(db)
    body = {"bindings": [("spotify", CAT["spotify"]["B"])]}
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('peer')")
        conn.execute("""INSERT INTO contradicted_like_receipts
            SELECT id,'old',0 FROM sync_snapshots WHERE provider='apple' AND scope='live:likes'""")
    preview = client.post(PATH + "/preview", json=body).json()
    with db.transaction() as conn:
        if change == "reverse_review":
            pending_pair(conn, "peer", "old")
        elif change == "guard":
            conn.execute("INSERT INTO split_guards VALUES('apple','old')")
        else:
            conn.execute("INSERT INTO routine_observed_work VALUES('old','apple','likes','now')")
    new = client.post(PATH + "/preview", json=body).json()
    assert new["split_revision"] != preview["split_revision"]
    if "review" in change:
        assert not new["reviews_effect"][0]["will_resolve"]
    response = client.post(
        PATH, json={**body, "expected_split_revision": preview["split_revision"]}
    )
    assert response.status_code == 409


def test_link_previews_reciprocal_reviews_and_pins_full_rows(client):
    db = client.app.state.db
    seed(db)
    body = {"bindings": [("spotify", CAT["spotify"]["B"])]}
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('peer'),('third')")
        link_canonical_aliases(conn, "old", "peer")
        link_canonical_aliases(conn, "old", "third")
        pending_pair(conn, "peer", "third")
        pending_pair(conn, "third", "peer")
    preview = client.post(PATH + "/preview", json=body).json()
    assert {r["review_id"] for r in preview["reviews_effect"] if r["will_resolve"]} == {
        "peer",
        "third",
    }
    with db.transaction() as conn:
        conn.execute("""UPDATE review_queue SET source_track_json='{"title":"new"}'""")
    assert (
        client.post(
            PATH, json={**body, "expected_split_revision": preview["split_revision"]}
        ).status_code
        == 409
    )
    split(db, body["bindings"])
    with db.connect() as conn:
        assert dict(conn.execute("SELECT review_id,status FROM review_queue")) == {
            "peer": "resolved",
            "third": "resolved",
        }


def test_shared_resolution_blocks_physical_source_with_no_logical_ownership(client):
    db = client.app.state.db
    selected = seed(db, liked="")
    body = {"bindings": selected}
    preview = client.post(PATH + "/preview", json=body).json()
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('first'),('second')")
        conn.execute(
            """INSERT INTO shared_like_resolutions VALUES
          ('spotify','likes',?,'["first","second"]','unlike_all',NULL,'first','now','apple','likes',NULL)
        """,
            (CAT["spotify"]["B"],),
        )
    assert client.post(PATH + "/preview", json=body).status_code == 409
    assert (
        client.post(
            PATH, json={**body, "expected_split_revision": preview["split_revision"]}
        ).status_code
        == 409
    )


def test_inventory_surviving_disjoint_merge(client):
    album = ALBUM["A"]
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute("DELETE FROM track_provider_map WHERE provider='ytm'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE provider='apple'",
            (json.dumps(dict(album=album)),),
        )
        source = dict(canonical_id="gone", provider="apple", catalog_id=CAT["apple"]["A"])
        other = dict(canonical_id="old", provider="spotify", catalog_id=CAT["spotify"]["A"])
        decision = dict(action="merge", target_canonical_id="old", previous_canonical_id="gone")
        decision.update(source_provider="apple", source_catalog_id=source["catalog_id"])
        source = {}
        conn.execute(
            """INSERT INTO review_queue(review_id,canonical_id,source_provider,
          target_provider,source_track_json,candidates_json,reason,status,resolution_json)
          VALUES('r','old','apple','spotify',?,?,'duplicate_recording','resolved',?)""",
            (json.dumps(source), json.dumps([other]), json.dumps(decision)),
        )
        conn.execute("UPDATE review_queue SET resolution_json=json_set(resolution_json,'$.bind',1)")
        assert list_split_release_candidates(conn)["total"] == 0
        conn.execute("UPDATE review_queue SET resolution_json=?", (json.dumps(decision),))
        page = list_split_release_candidates(conn, classification="ambiguous")
        assert page["total"] == 1
        assert (
            page["candidates"][0]["clusters"][0]["bindings"][0]["catalog_id"] == CAT["apple"]["A"]
        )
    path = "/api/audit/tracks"
    assert client.get(path).json()["tracks"][0]["can_split_release"]
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET catalog_id='other' WHERE provider='spotify'")
        assert list_split_release_candidates(conn)["total"] == 0
    assert not client.get(path).json()["tracks"][0]["can_split_release"]


@pytest.mark.parametrize(
    "field,value,expected",
    [("isrc", "USABC1234567", "ambiguous"), ("duration_ms", 123500, "same_release")],
)
def test_regional_alias_compared_with_primary(client, field, value, expected):
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('old','apple','alternate',?)",
            (json.dumps({"album": ALBUM["A"], field: value}),),
        )
        page = list_split_release_candidates(conn)
        assert page["candidates"][0]["clusters"][0]["classification"] == expected


def test_divergent_public_like_audit_requires_remote_consent(client):
    db = client.app.state.db
    selected = seed(db, liked="A")
    with db.transaction() as conn:
        # Live checkpoints only contain A, while a newer public YTM audit contains A + B.
        _write_snapshot(
            conn,
            "ytm",
            "likes",
            [
                {"canonical_id": "old", "catalog_id": CAT["ytm"]["A"]},
                {"canonical_id": "old", "catalog_id": CAT["ytm"]["B"]},
            ],
            utcnow(),
        )
    body = {"bindings": selected}
    preview = client.post(PATH + "/preview", json=body).json()
    adds = preview["likes_effect"]["projected_adds"]
    assert {(c["provider"], c["catalog_id"]) for c in adds} == {
        ("spotify", CAT["spotify"]["B"]),
        ("apple", CAT["apple"]["B"]),
    }
    assert (
        client.post(
            PATH, json={**body, "expected_split_revision": preview["split_revision"]}
        ).status_code
        == 409
    )
    ok = client.post(
        PATH,
        json={
            **body,
            "expected_split_revision": preview["split_revision"],
            "allow_remote_changes": True,
        },
    )
    assert ok.status_code == 200


def test_unverified_extracted_like_receipt_writes_tombstone_preventing_seed(client):
    db = client.app.state.db
    selected = seed(db, liked="A")
    with db.transaction() as conn:
        _write_snapshot(
            conn,
            "spotify",
            "live:likes",
            [
                {"canonical_id": "old", "catalog_id": CAT["spotify"]["A"]},
                {
                    "canonical_id": "old",
                    "catalog_id": CAT["spotify"]["B"],
                    "like_receipt_unverified": True,
                },
            ],
            utcnow(),
        )
    body = {"bindings": selected}
    preview = client.post(PATH + "/preview", json=body).json()
    assert not preview["likes_effect"]["extracted_liked"]
    res = client.post(
        PATH,
        json={
            **body,
            "expected_split_revision": preview["split_revision"],
            "allow_remote_changes": True,
        },
    )
    assert res.status_code == 200
    new_id = res.json()["new_canonical_id"]
    with db.connect() as conn:
        row = conn.execute(
            "SELECT is_liked, deleted_at FROM likes WHERE canonical_id=?", (new_id,)
        ).fetchone()
        assert row is not None
        assert row["is_liked"] == 0 and row["deleted_at"] is not None


def test_split_generated_reciprocal_link_cannot_be_undone_to_orphan_fallbacks(client):
    from music_brain.matching.reviews import ReviewConflict, undo_review

    db = client.app.state.db
    seed(db, liked="")
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('sib')")
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status) "
            "VALUES('sib','apple',?, 'active'), ('sib','spotify',NULL,'unavailable')",
            ("99999",),
        )
        link_canonical_aliases(conn, "sib", "old")
        cand = {"canonical_id": "old", "provider": "apple", "catalog_id": CAT["apple"]["A"]}
        conn.execute(
            """INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
               source_track_json,candidates_json,reason,status)
               VALUES('dup_sib','sib','apple','apple',?,?,'duplicate_recording','pending')""",
            (
                json.dumps({"canonical_id": "sib", "provider": "apple", "catalog_id": "99999"}),
                json.dumps([cand]),
            ),
        )
    # Extract old's primary spotify binding so sib's fallback redirects to the new split release.
    body = {"bindings": [["spotify", CAT["spotify"]["A"]]]}
    preview = client.post(PATH + "/preview", json=body).json()
    res = client.post(
        PATH,
        json={**body, "expected_split_revision": preview["split_revision"]},
    )
    assert res.status_code == 200
    with pytest.raises(ReviewConflict, match="release split"):
        undo_review(db, "dup_sib")


def test_blank_canonical_album_matches_between_inventory_and_library(client):
    db = client.app.state.db
    seed(db)
    with db.transaction() as conn:
        conn.execute("DELETE FROM track_provider_aliases")
        conn.execute("DELETE FROM track_provider_map WHERE provider='ytm'")
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='old'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? "
            "WHERE canonical_id='old' AND provider='apple'",
            (json.dumps({"album": ALBUM["B"]}),),
        )
        assert list_split_release_candidates(conn)["total"] == 1
    track = client.get("/api/audit/tracks").json()["tracks"][0]
    assert track["can_split_release"]
    apple = next(p for p in track["providers"] if p["provider"] == "apple")
    assert apple["distinct_album"]


def test_split_filter_excludes_hidden_and_unpromotable_aliases(client):
    db = client.app.state.db
    with db.transaction() as conn:
        # Track 1: Spotify active primary + Apple unavailable primary + Apple alias.
        # The Apple alias is hidden in Library, so splitting is impossible.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('hidden-alias','A','Hidden','Original')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('hidden-alias','spotify','sp-h',?,'active'),"
            "('hidden-alias','apple','ap-h',?,'unavailable')",
            (json.dumps({"album": "Original"}), json.dumps({"album": "Original"})),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('hidden-alias','apple','ap-h-alt',?)",
            (json.dumps({"album": "Compilation"}),),
        )
        # Track 2: Spotify active primary on distinct album + Apple active blank primary + Apple
        # alias on original album. Extracting Spotify would leave only Apple's unpromotable alias.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('no-retained','A','NoRetained','Original')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('no-retained','spotify','sp-nr',?,'active'),"
            "('no-retained','apple','',?,'active')",
            (json.dumps({"album": "Compilation"}), json.dumps({"album": "Original"})),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('no-retained','apple','ap-nr-alt',?)",
            (json.dumps({"album": "Original"}),),
        )
        # Track 3: Valid split with normalized "- Single" same-album primary + distinct album pick.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('valid-pick','A','Valid','Original')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('valid-pick','spotify','sp-v',?,'active'),"
            "('valid-pick','apple','ap-v',?,'active')",
            (json.dumps({"album": "Original"}), json.dumps({"album": "Original - Single"})),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('valid-pick','apple','ap-v-alt',?)",
            (json.dumps({"album": "Compilation"}),),
        )

    page = client.get("/api/audit/tracks?release_state=split_candidates").json()
    assert page["total"] == 1
    assert [t["canonical_id"] for t in page["tracks"]] == ["valid-pick"]
    valid = page["tracks"][0]
    assert valid["can_split_release"]
    # "Original - Single" normalizes to primary "Original" and is NOT suggested as a split pick.
    assert valid["split_picks"] == [
        {"album": "Compilation", "bindings": [["apple", "ap-v-alt"]]}
    ]
    # Also verify no-retained does not expose an invalid pick in normal Library listing.
    all_tracks = {t["canonical_id"]: t for t in client.get("/api/audit/tracks").json()["tracks"]}
    assert not all_tracks["hidden-alias"]["can_split_release"]
    assert all_tracks["no-retained"]["split_picks"] == []


def test_fallbacks_filter_excludes_inactive_pointers(client):
    db = client.app.state.db
    _, result = split(db, seed(db, missing=True))
    new = result["new_canonical_id"]
    path = "/api/audit/tracks?release_state=fallbacks"
    assert [t["canonical_id"] for t in client.get(path).json()["tracks"]] == [new]

    # Case 1: Target loses its exact binding -> fallback becomes inactive.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET status='unavailable' "
            "WHERE canonical_id='old' AND provider='spotify'"
        )
    assert client.get(path).json()["total"] == 0

    # Restore target, then verify Case 2: group blocked by manual exclusion -> inactive.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET status='active' "
            "WHERE canonical_id='old' AND provider='spotify'"
        )
        conn.execute(
            "INSERT INTO manual_exclusions"
            "(provider_a,catalog_id_a,provider_b,catalog_id_b,created_at) "
            "VALUES('apple',?,'apple',?,?)",
            (CAT["apple"]["A"], CAT["apple"]["B"], utcnow()),
        )
    assert client.get(path).json()["total"] == 0

    # Remove exclusion, then verify Case 3: source gains exact binding -> inactive.
    with db.transaction() as conn:
        conn.execute("DELETE FROM manual_exclusions")
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status) "
            "VALUES(?,'spotify','sp-exact','active') "
            "ON CONFLICT(canonical_id,provider) DO UPDATE SET "
            "catalog_id='sp-exact',status='active'",
            (new,),
        )
    assert client.get(path).json()["total"] == 0


def test_split_candidates_scales_past_sqlite_variable_limit(client):
    # SQLite's historical default SQLITE_MAX_VARIABLE_NUMBER is 999; verify 1,050 owners work.
    db = client.app.state.db
    with db.transaction() as conn:
        conn.executemany(
            "INSERT INTO tracks(canonical_id,display_album) VALUES(?,'Original')",
            [(f"bulk-{n:04}",) for n in range(1050)],
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json) "
            "SELECT canonical_id,'spotify',canonical_id,json_object('album','Original') FROM tracks"
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "SELECT canonical_id,'spotify',canonical_id||'-alt',json_object('album','Other') "
            "FROM tracks"
        )
    inv = client.get(
        "/api/audit/split-release-candidates?source=actionable&classification=cross_release&limit=5"
    ).json()
    assert inv["total"] == 1050
    lib = client.get("/api/audit/tracks?release_state=split_candidates&limit=5").json()
    assert lib["total"] == 1050


def test_split_filter_and_picks_block_shared_apple_dup_owner_and_tab_ids(client):
    db = client.app.state.db
    with db.transaction() as conn:
        # 1. Shared Apple library song ID: neither binding can be extracted without colliding.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('shared-apple','A','SharedApple','Original')"
        )
        conn.execute(
            "INSERT INTO track_provider_map"
            "(canonical_id,provider,catalog_id,library_item_id,raw_json,status) "
            "VALUES('shared-apple','apple','12345','i.shared',?,'active')",
            (json.dumps({"album": "Original"}),),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases"
            "(canonical_id,provider,catalog_id,library_item_id,raw_json) "
            "VALUES('shared-apple','apple','i.shared','i.shared',?)",
            (json.dumps({"album": "Compilation"}),),
        )
        # 2. Duplicate catalog ownership: primary catalog ID is also owned by another track.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('dup-owner','A','DupOwner','Original'),"
            "('other-owner','A','OtherOwner','Compilation')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('dup-owner','spotify','sp-dup-main',?,'active'),"
            "('dup-owner','apple','ap-shared-cat',?,'active'),"
            "('other-owner','apple','ap-shared-cat',?,'active')",
            (
                json.dumps({"album": "Original"}),
                json.dumps({"album": "Compilation"}),
                json.dumps({"album": "Compilation"}),
            ),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('dup-owner','spotify','sp-dup-same',?)",
            (json.dumps({"album": "Original"}),),
        )
        # 3. Tab-only primary ID: SQLite trim() leaves tabs intact, Python strip() rejects it.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('tab-id','A','TabId','Original')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('tab-id','spotify','\t',?,'active')",
            (json.dumps({"album": "Original"}),),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('tab-id','spotify','sp-tab-alt',?)",
            (json.dumps({"album": "Compilation"}),),
        )
        # 4. Blank display_album with Apple inserted before Spotify: both inventory and quick
        # picks must deterministically use provider order (Spotify = Original) as primary.
        conn.execute(
            "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album) "
            "VALUES('blank-album','A','BlankAlbum','')"
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('blank-album','apple','ap-ba',?,'active')",
            (json.dumps({"album": "Compilation"}),),
        )
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json,status) "
            "VALUES('blank-album','spotify','sp-ba',?,'active')",
            (json.dumps({"album": "Original"}),),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) "
            "VALUES('blank-album','spotify','sp-ba-alt',?)",
            (json.dumps({"album": "Compilation"}),),
        )

    split_page = client.get("/api/audit/tracks?release_state=split_candidates").json()
    assert [t["canonical_id"] for t in split_page["tracks"]] == ["blank-album"]
    blank = split_page["tracks"][0]
    assert blank["can_split_release"]
    assert blank["split_picks"] == [
        {"album": "Compilation", "bindings": [["spotify", "sp-ba-alt"], ["apple", "ap-ba"]]}
    ]
    inv = client.get(
        "/api/audit/split-release-candidates?source=actionable&classification=cross_release"
        "&q=BlankAlbum"
    ).json()
    assert inv["total"] == 1
    assert inv["candidates"][0]["primary_album"] == "Original"
    assert [c["album"] for c in inv["candidates"][0]["clusters"]] == ["Compilation"]

    all_tracks = {t["canonical_id"]: t for t in client.get("/api/audit/tracks").json()["tracks"]}
    assert not all_tracks["shared-apple"]["can_split_release"]
    assert all_tracks["shared-apple"]["split_picks"] == []
    assert all_tracks["dup-owner"]["split_picks"] == []
    assert not all_tracks["tab-id"]["can_split_release"]
    assert all_tracks["tab-id"]["split_picks"] == []
