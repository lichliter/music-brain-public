"""Local review triage, faceted paging, and independent batch transactions."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from music_brain.matching import reviews


def candidate(delta=0, **fields):
    return {
        "provider": "apple",
        "artist": "Tivra",
        "title": "Tides",
        "album": "Another release",
        "duration_ms": None if delta is None else 180_000 + delta,
        "catalog_id": "123",
        **fields,
    }


def review(conn, key, candidates, reason="album_mismatch", *, status="pending", **source):
    conn.execute("INSERT INTO tracks (canonical_id) VALUES (?)", (key,))
    source = {
        "provider": "spotify",
        "artist": "Tívra",
        "title": "Tides",
        "album": "63",
        "duration_ms": 180_000,
        "catalog_id": key,
        **source,
    }
    conn.execute(
        "INSERT INTO track_provider_map (canonical_id, provider, catalog_id) VALUES (?, ?, ?)",
        (key, source["provider"], source["catalog_id"]),
    )
    conn.execute(
        """
        INSERT INTO review_queue (
            review_id, source_provider, target_provider, canonical_id, source_track_json,
            candidates_json, reason, status, created_at
        ) VALUES (?, ?, 'apple', ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            source["provider"],
            key,
            json.dumps(source),
            json.dumps(candidates),
            reason,
            status,
            "2026-01-01",
        ),
    )


@pytest.mark.parametrize(
    "reason,candidates,tier,delta",
    [
        ("album_mismatch", [candidate(-1500)], "high", 1500),
        ("album_mismatch", [candidate(2001, provider="ytm")], "medium", 2001),
        ("multiple_candidates", [candidate(None), candidate(500)], "medium", 500),
        ("album_mismatch", [candidate(0, title="Goodbye")], "medium", 0),
    ],
)
def test_review_confidence(client, reason, candidates, tier, delta):
    with client.app.state.db.transaction() as conn:
        review(conn, "source", candidates, reason)
    item = client.get("/api/reviews").json()["reviews"][0]
    assert (item["confidence_tier"], item["best_delta_ms"]) == (tier, delta)
    assert abs(item["candidates"][0]["duration_ms"] - 180_000) == delta


def test_filter_sort_facet_counts_before_paging(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "a", [candidate(0)], "version_mismatch")
        review(conn, "b", [candidate(3000)], title="Tides 100%")
        review(conn, "c", [candidate(1500)])
        review(conn, "d", [candidate(0)])
        review(conn, "e", [candidate(1000)], status="skipped")
        conn.execute("UPDATE review_queue SET created_at='2025-01-01' WHERE review_id='c'")
    report = client.get("/api/reviews").json()
    assert report == client.get("/api/audit/reviews").json()
    assert [r["review_id"] for r in report["reviews"]] == ["d", "c", "b", "a"]
    scores = [r["confidence_score"] for r in report["reviews"]]
    assert scores == sorted(scores, reverse=True)
    filters = {"reason": "album_mismatch", "confidence": "high", "limit": 1, "offset": 1}
    page = client.get("/api/reviews", params=filters).json()
    assert page["total"] == 2
    assert page["reviews"][0]["review_id"] == "c"
    assert page["counts_by_status"] == {"pending": 2, "skipped": 1}
    assert page["counts_by_confidence"] == {"high": 2, "medium": 1, "low": 0}
    assert page["counts_by_reason"] == {"album_mismatch": 2}
    for sort, expected in [("reason", "cbda"), ("created_asc", "cabd")]:
        rows = client.get("/api/reviews", params={"sort": sort}).json()["reviews"]
        assert [r["review_id"] for r in rows] == list(expected)
    assert client.get("/api/reviews", params={"q": "%"}).json()["total"] == 1
    for name in ["sort", "scope", "confidence"]:
        res = client.get("/api/reviews", params={name: "do-not-echo"})
        assert res.status_code == 422
        assert "do-not-echo" not in res.text


def test_settled_questions_are_only_counted(client, monkeypatch):
    with client.app.state.db.transaction() as conn:
        review(conn, "a", [candidate(0)])
        for n in range(3):
            review(conn, f"done{n}", [candidate(0)], status="resolved")
        review(conn, "later", [candidate(0)], status="skipped")
    described, real = [], reviews._review_row
    monkeypatch.setattr(
        reviews, "_review_row", lambda row, *a: described.append(row["review_id"]) or real(row, *a)
    )
    page = client.get("/api/reviews").json()
    assert page["counts_by_status"] == {"pending": 1, "resolved": 3, "skipped": 1}
    assert [r["review_id"] for r in page["reviews"]] == described == ["a"]
    # A filter still has to look at them, to count only the ones it fits.
    page = client.get("/api/reviews", params={"confidence": "high"}).json()
    assert page["counts_by_status"] == {"pending": 1, "resolved": 3, "skipped": 1}
    page = client.get("/api/reviews", params={"confidence": "low"}).json()
    assert page["counts_by_status"] == {}


def test_scope_uses_both_sides_live_membership_and_paired_providers(client):
    with client.app.state.db.transaction() as conn:
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('target')")
        conn.execute(
            "INSERT INTO track_provider_map (provider, catalog_id, canonical_id)"
            " VALUES ('apple', '987', 'target')"
        )
        review(conn, "liked", [candidate()])
        review(conn, "paired", [candidate(catalog_id="987", canonical_id=None)])
        review(conn, "single", [candidate()])
        review(conn, "removed", [candidate()])
        review(conn, "candidateLike", [candidate(canonical_id="liked")])
        conn.execute("INSERT INTO likes (canonical_id) VALUES ('liked')")
        conn.execute("INSERT INTO likes (canonical_id, deleted_at) VALUES ('removed', 'today')")
        for name in ("B", "C", "D", "E", "F", "G", "a", "solo", "readonly", "deleted"):
            conn.execute(
                "INSERT INTO playlists (playlist_id, name, sync_mode, deleted_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    name,
                    name,
                    "ignored" if name == "readonly" else "two_way",
                    "today" if name == "deleted" else None,
                ),
            )
            for provider in ["apple"] if name == "solo" else ["spotify", "apple"]:
                conn.execute(
                    "INSERT INTO playlist_provider_map "
                    "(provider, provider_playlist_id, playlist_id)"
                    " VALUES (?, ?, ?)",
                    (provider, name, name),
                )
            track = {"solo": "single", "readonly": "removed", "deleted": "removed"}.get(
                name, "target"
            )
            conn.execute(
                "INSERT INTO playlist_items (playlist_id, canonical_id, position) VALUES (?, ?, 0)",
                (name, track),
            )
        conn.execute(
            "INSERT INTO playlist_items (playlist_id, canonical_id, position, deleted_at)"
            " VALUES ('a', 'removed', 0, 'today')"
        )
    all_rows = client.get("/api/reviews?scope=all").json()["reviews"]
    rows = {r["review_id"]: r for r in all_rows}
    assert set(rows) == {"liked", "candidateLike", "paired", "single", "removed"}
    assert rows["liked"]["in_likes"] and rows["candidateLike"]["in_likes"]
    assert rows["paired"]["in_sync_scope"] and not rows["paired"]["in_likes"]
    assert rows["paired"]["affected_playlists"] == ["a", "B", "C", "D", "E"]
    assert not rows["single"]["in_sync_scope"] and rows["single"]["affected_playlists"] == ["solo"]
    assert not rows["removed"]["in_sync_scope"] and rows["removed"]["affected_playlists"] == []
    for scope, ids in [
        ("likes_only", {"liked", "candidateLike"}),
        ("likes_and_paired", {"liked", "candidateLike", "paired"}),
    ]:
        page = client.get("/api/reviews", params={"scope": scope}).json()
        assert page["counts_by_decision"]["link_group"] == 2
        assert page["counts_by_decision"]["bind_release"] == len(ids) - 2
        assert page["counts_by_confidence"] == {"high": len(ids), "medium": 0, "low": 0}
        assert {r["review_id"] for r in page["reviews"]} == ids


BATCH = "/api/reviews/batch-resolve"


def test_mixed_batch_local_effects_partial_failures_and_redaction(client):
    db = client.app.state.db
    secret = "test-only"
    client.app.state.secrets.write("spotify", {"access_token": secret})
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('dest')")
        review(conn, "merge", [candidate(canonical_id="dest")])
        conn.execute("INSERT INTO likes (canonical_id, deleted_at) VALUES ('merge', '2026')")
        review(conn, "separate", [candidate()])
        review(conn, "skip", [])
        review(conn, "bind", [candidate(catalog_id="321", album="63")])
        review(conn, "conflict", [candidate(canonical_id="separate")])
    result = client.post(
        BATCH,
        json={
            "items": [
                {"review_id": "merge", "action": "merge", "target_canonical_id": "dest"},
                {"review_id": "conflict", "action": "merge", "target_canonical_id": "separate"},
                {"review_id": secret, "action": "skip"},
                {"review_id": "separate", "action": "keep_separate"},
                {"review_id": "skip", "action": "skip"},
                {"review_id": "skip", "action": "skip"},
                {
                    "review_id": "bind",
                    "action": "merge",
                    "target_provider": "apple",
                    "target_catalog_id": "321",
                },
            ]
        },
    )
    assert result.status_code == 200
    assert secret not in result.text
    data = result.json()
    assert [(s["review_id"], s["status"]) for s in data["succeeded"]] == [
        ("merge", "resolved"),
        ("separate", "resolved"),
        ("skip", "skipped"),
        ("bind", "resolved"),
    ]
    assert [(f["review_id"], f["status_code"]) for f in data["failed"]] == [
        ("conflict", 409),
        ("[redacted]", 404),
        ("skip", 409),
    ]
    assert data["failed"][1]["detail"] == "Review not found."
    with db.connect() as conn:
        assert conn.execute("SELECT deleted_at FROM likes WHERE canonical_id='dest'").fetchone()[0]
        assert (
            conn.execute("SELECT status FROM review_queue WHERE review_id='conflict'").fetchone()[0]
            == "pending"
        )
        assert (
            conn.execute(
                "SELECT canonical_id FROM track_provider_map "
                "WHERE provider='apple' AND catalog_id='321'"
            ).fetchone()[0]
            == "bind"
        )
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 1


def test_batch_size_and_validation_precede_all_writes(client):
    item = {"review_id": "valid", "action": "skip"}
    with client.app.state.db.transaction() as conn:
        review(conn, "valid", [])
    for items in [
        [],
        [item] + [{"review_id": "secret-canary", "action": "skip"}] * 100,
        [item, {"review_id": "valid", "action": "secret-canary"}],
    ]:
        response = client.post(BATCH, json={"items": items})
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid request.", "fields": []}
    response = client.post(BATCH, json={"items": [item] * 100})
    assert response.status_code == 200
    assert len(response.json()["succeeded"]) == 1
    assert len(response.json()["failed"]) == 99


def test_concurrent_batches_claim_each_row_once(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "race", [])
    barrier = Barrier(2)

    def resolve(action):
        barrier.wait(timeout=5)
        return client.post(BATCH, json={"items": [{"review_id": "race", "action": action}]}).json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(resolve, ["skip", "keep_separate"]))
    assert sum(len(result["succeeded"]) for result in results) == 1
    assert [f["status_code"] for result in results for f in result["failed"]] == [409]


def test_review_track_exposes_explicit_and_apple_audio_traits(client) -> None:
    from music_brain.ingest.apple import _library_track
    from music_brain.ingest.spotify import _track_from_saved
    from music_brain.ingest.ytm import _ytm_track
    from music_brain.sync.catalog_lookup import _apple_song, _public_remote, _spotify_track

    apple_song = _apple_song(
        {
            "id": "123",
            "attributes": {
                "name": "Track",
                "artistName": "Artist",
                "albumName": "Album",
                "durationInMillis": 180000,
                "contentRating": "explicit",
                "audioTraits": ["lossless", "hi-res-lossless", "atmos", "lossy-stereo"],
                "isAppleDigitalMaster": True,
            },
        }
    )
    assert apple_song is not None
    assert apple_song.explicit is True
    assert apple_song.content_rating == "explicit"
    expected_traits = ["lossless", "hi-res-lossless", "atmos", "apple-digital-master"]
    assert apple_song.audio_traits == expected_traits
    pub = _public_remote(apple_song, None)
    assert pub["content_rating"] == "explicit"
    assert pub["audio_traits"] == expected_traits

    skipped = {"local_uploads": 0, "unavailable": 0}
    lib = _library_track(
        {
            "id": "i.1",
            "attributes": {"name": "Track", "artistName": "Artist"},
            "relationships": {
                "catalog": {
                    "data": [
                        {
                            "id": "123",
                            "attributes": {
                                "name": "Track",
                                "artistName": "Artist",
                                "contentRating": "clean",
                                "audioTraits": ["lossless"],
                            },
                        }
                    ]
                }
            },
        },
        skipped,
    )
    assert lib is not None and lib.content_rating == "clean" and lib.audio_traits == ["lossless"]

    sp = _spotify_track(
        {
            "id": "sp1",
            "name": "Track",
            "explicit": True,
            "duration_ms": 180000,
            "artists": [{"name": "Artist"}],
            "album": {"name": "Album"},
        }
    )
    assert sp is not None and sp.explicit is True and sp.content_rating == "explicit"

    sp_saved = _track_from_saved(
        {
            "track": {
                "id": "sp1",
                "type": "track",
                "name": "Track",
                "explicit": True,
                "artists": [{"name": "Artist"}],
                "album": {"name": "Album"},
            }
        },
        {"null_tracks": 0, "local_uploads": 0, "non_tracks": 0, "unavailable": 0},
    )
    assert sp_saved is not None and sp_saved.explicit is True

    yt = _ytm_track(
        {"videoId": "v1", "title": "Track", "artists": [{"name": "Artist"}], "isExplicit": True},
        {"uploads_skipped": 0, "unavailable_skipped": 0},
    )
    assert yt is not None and yt.explicit is True and yt.content_rating == "explicit"


def test_decision_facets_before_paging(client):
    path = "/api/audit/reviews"
    assert client.get(path, params={"decision": "unknown"}).status_code == 400
    with client.app.state.db.transaction() as conn:
        review(conn, "mixed", [candidate(), candidate(album="63")], "multiple_candidates")
        review(conn, "different", [candidate()])
        review(conn, "upload", [candidate(album="63")])
        conn.execute("UPDATE tracks SET source_type='upload' WHERE canonical_id='upload'")
        review(conn, "conflict", [], "binding_conflict")
        review(conn, "skipped", [candidate()], status="skipped")

    page = client.get(path, params={"decision": "link_group", "limit": 1, "offset": 1}).json()
    assert page["counts_by_decision"] == {
        "bind_release": 1, "link_group": 2, "binding_conflict": 1,
    }
    assert page["counts_by_status"] == {"pending": 2, "skipped": 1}
    assert page["counts_by_reason"] == {"album_mismatch": 2}
    assert page["counts_by_confidence"] == {"high": 2, "medium": 0, "low": 0}
    assert page["total"] == 2
    upload, = page["reviews"]
    assert upload["decision_kind"] == "link_group"
    assert upload["candidates"][0]["requires_alias_link"]
    assert not upload["candidates"][0]["distinct_album"]
    mixed = client.get(path, params={"decision": "bind_release", "confidence": "medium"}).json()
    assert mixed["counts_by_decision"] == {
        "bind_release": 1, "link_group": 0, "binding_conflict": 0,
    }
    assert mixed["reviews"][0]["review_id"] == "mixed"
    assert client.get(path + "?decision=binding_conflict").json()["total"] == 1


def test_decision_includes_research_and_projected_binding_albums(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "research", [candidate()])
        review(conn, "owner", [], status="skipped")
        review(conn, "stale", [candidate(provider="spotify", catalog_id="owner", album="63")])
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id='owner'",
            (json.dumps({"album": "Compilation"}),),
        )
        conn.execute(
            "UPDATE review_queue SET research_json=? WHERE review_id='research'",
            (json.dumps({"candidate": candidate(album="63", catalog_id="456"), "note": "study"}),),
        )
    data = client.get("/api/reviews?with_research=true&q=study").json()
    assert data["counts_by_decision"]["bind_release"] == 1
    assert not data["reviews"][0]["research"]["candidate"]["requires_alias_link"]
    stale, = client.get("/api/reviews?decision=link_group").json()["reviews"]
    assert stale["candidates"][0]["canonical_id"] == "owner"
    assert stale["candidates"][0]["distinct_album"]


@pytest.mark.parametrize("action,kind", [('merge', 'bind_release'), ('link_alias', 'link_group')])
def test_historical_decision(client, action, kind):
    with client.app.state.db.transaction() as conn:
        review(conn, "history", [candidate()], status="resolved")
        conn.execute("UPDATE review_queue SET resolution_json=?", (json.dumps({"action": action}),))
    data = client.get("/api/reviews", params={"status": "resolved", "decision": kind}).json()
    assert data["reviews"][0]["decision_kind"] == kind


def test_decision_scan_query_count_is_independent_of_queue_size(client, monkeypatch):
    from contextlib import contextmanager

    from music_brain.matching.reviews import list_review_page

    db = client.app.state.db
    connect = db.connect
    statements = []

    @contextmanager
    def traced():
        with connect() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(db, "connect", traced)

    def scan(size):
        statements.clear()
        # No visible rows: isolate the scan from the page's resolution previews.
        page = list_review_page(db, decision="binding_conflict", status="skipped")
        assert page["counts_by_decision"]["link_group"] == size
        assert page["total"] == 0
        return len(statements)

    with db.transaction() as conn:
        review(conn, "one", [candidate()], status="skipped")
    baseline = scan(1)
    with db.transaction() as conn:
        for i in range(100):
            review(conn, f"other-{i}", [candidate()], status="skipped")
    assert scan(101) == baseline

    # Populated page of fixed size also stays O(1) with respect to total queue size.
    def populated_scan():
        statements.clear()
        page = list_review_page(db, decision="link_group", status="skipped", limit=5)
        assert len(page["reviews"]) == 5
        return len(statements)

    pop_101 = populated_scan()
    with db.transaction() as conn:
        for i in range(100, 200):
            review(conn, f"other-{i}", [candidate()], status="skipped")
    assert populated_scan() == pop_101


def test_stale_batch_link_rejected_when_source_album_changes(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "stale-rev", [candidate(album="Another release", catalog_id="999")])
        # Keep display_album and active binding blank so source_track_json is the sole evidence.
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='stale-rev'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id='stale-rev'",
            (json.dumps({"album": ""}),),
        )
    first = client.get("/api/reviews?decision=link_group").json()["reviews"][0]
    old_rev = first["choice_revision"]

    # Change ONLY source_track_json album so candidate now matches the same release.
    with client.app.state.db.transaction() as conn:
        row = conn.execute(
            "SELECT source_track_json FROM review_queue WHERE review_id='stale-rev'"
        ).fetchone()
        src = json.loads(row["source_track_json"])
        src["album"] = "Another release"
        conn.execute(
            "UPDATE review_queue SET source_track_json=? WHERE review_id='stale-rev'",
            (json.dumps(src),),
        )

    reloaded = client.get("/api/reviews?decision=bind_release").json()["reviews"][0]
    assert reloaded["choice_revision"] != old_rev
    assert reloaded["decision_kind"] == "bind_release"

    # Submitting the stale batch link must fail (revision mismatch), and even with
    # the fresh revision a remote-only same-release link is rejected in favor of binding.
    for rev in (old_rev, reloaded["choice_revision"]):
        resp = client.post(
            "/api/reviews/batch-resolve",
            json={"items": [{
                "review_id": "stale-rev",
                "action": "link_alias",
                "target_provider": "apple",
                "target_catalog_id": "999",
                "expected_choice_revision": rev,
            }]},
        ).json()
        assert len(resp["succeeded"]) == 0
        assert resp["failed"][0]["status_code"] == 409


def test_remote_link_ignores_stale_candidate_canonical_id(client):
    with client.app.state.db.transaction() as conn:
        # Former owner with album '63', while unowned remote candidate has 'Another release'.
        review(conn, "former-same", [], status="skipped")
        cand_diff = candidate(album="Another release", catalog_id="801")
        cand_diff["canonical_id"] = "former-same"
        review(conn, "remote-diff", [cand_diff])

        # Former owner with album 'Compilation', while unowned remote candidate has '63'.
        review(conn, "former-comp", [], status="skipped")
        conn.execute(
            "UPDATE tracks SET display_album='Compilation' WHERE canonical_id='former-comp'"
        )
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id='former-comp'",
            (json.dumps({"album": "Compilation"}),),
        )
        cand_same = candidate(album="63", catalog_id="802")
        cand_same["canonical_id"] = "former-comp"
        review(conn, "remote-same", [cand_same])

    rows = {r["review_id"]: r for r in client.get("/api/reviews").json()["reviews"]}
    assert rows["remote-diff"]["decision_kind"] == "link_group"
    assert rows["remote-same"]["decision_kind"] == "bind_release"

    ok = client.post(
        "/api/reviews/remote-diff/resolve",
        json={
            "action": "link_alias",
            "target_provider": "apple",
            "target_catalog_id": "801",
            "expected_choice_revision": rows["remote-diff"]["choice_revision"],
        },
    )
    assert ok.status_code == 200

    rejected = client.post(
        "/api/reviews/remote-same/resolve",
        json={
            "action": "link_alias",
            "target_provider": "apple",
            "target_catalog_id": "802",
            "expected_choice_revision": rows["remote-same"]["choice_revision"],
        },
    )
    assert rejected.status_code == 409


def test_effective_decision_kind_and_album_match_unknown(client):
    with client.app.state.db.transaction() as conn:
        # Original candidate matches album '63', but research on same catalog_id says 'Compilation'.
        review(conn, "disagree", [candidate(album="63", catalog_id="123")])
        research_payload = {
            "candidate": candidate(album="Compilation", catalog_id="123"),
            "note": "checked",
        }
        conn.execute(
            "UPDATE review_queue SET research_json=? WHERE review_id='disagree'",
            (json.dumps(research_payload),),
        )
        # Owned candidate whose canonical track has blank album metadata -> album_match='unknown'.
        review(conn, "blank-owner", [], status="skipped")
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='blank-owner'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=? WHERE canonical_id='blank-owner'",
            (json.dumps({"album": ""}),),
        )
        review(
            conn,
            "unknown-alb",
            [candidate(provider="spotify", catalog_id="blank-owner", album="Stored")],
        )

    rows = {r["review_id"]: r for r in client.get("/api/reviews").json()["reviews"]}
    assert rows["disagree"]["decision_kind"] == "link_group"
    assert rows["disagree"]["research"]["candidate"]["album_match"] == "different"
    assert rows["unknown-alb"]["candidates"][0]["album_match"] == "unknown"
    assert rows["unknown-alb"]["candidates"][0]["distinct_album"] is False


def test_overlapping_provider_same_album_routes_to_link_group(client):
    with client.app.state.db.transaction() as conn:
        # Both canonicals share album '63' AND both already own an active Spotify track.
        review(conn, "other-sp", [], status="skipped")
        conn.execute("UPDATE tracks SET display_album='63' WHERE canonical_id='other-sp'")
        review(
            conn,
            "overlap-sp",
            [candidate(provider="spotify", catalog_id="other-sp", album="63")],
        )
        # Disjoint-provider same-album remote candidate stays bind_release.
        review(conn, "clean-ap", [candidate(provider="apple", catalog_id="555", album="63")])
    link_rows = client.get("/api/reviews?decision=link_group").json()["reviews"]
    assert [r["review_id"] for r in link_rows] == ["overlap-sp"]
    assert link_rows[0]["decision_kind"] == "link_group"
    assert link_rows[0]["candidates"][0]["album_match"] == "same"
    bind_rows = client.get("/api/reviews?decision=bind_release").json()["reviews"]
    assert [r["review_id"] for r in bind_rows] == ["clean-ap"]


def test_linked_source_routes_owned_choices_to_group_and_marks_existing_link(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "source", [candidate(album="63"), candidate(album="63",catalog_id="456")])
        for cid, key in (("sibling","123"),("other","456")):
            conn.execute("INSERT INTO tracks(canonical_id) VALUES (?)",(cid,))
            conn.execute("INSERT INTO track_provider_map(canonical_id,provider,catalog_id) "
                         "VALUES (?,'apple',?)",(cid,key))
        conn.execute("INSERT INTO recording_groups(group_id) VALUES ('linked')")
        conn.execute("INSERT INTO recording_group_members(canonical_id,group_id) "
                     "VALUES ('source','linked'),('sibling','linked')")
    item = client.get("/api/reviews").json()["reviews"][0]
    assert item["decision_kind"] == "link_group"
    choices = {c["canonical_id"]:c for c in item["candidates"]}
    assert all(c["requires_alias_link"] for c in choices.values())
    assert choices["sibling"]["comparison_reason"] == "These releases are already linked."
    assert not choices["other"].get("comparison_reason")
