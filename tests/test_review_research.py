"""Research is local evidence. Only a current, explicitly chosen catalog ID can resolve it."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from music_brain.db import init_db
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.matcher import apply_dumps
from tests.test_reviews_power_ux import candidate, review

PATH = "/api/reviews/source"
RECORDING = candidate(
    catalog_id="987",
    album="63",
    isrc="USABC1234567",
    artwork_url="https://is1-ssl.mzstatic.com/image/thumb/63.jpg",
    explicit=True,
    content_rating="explicit",
    audio_traits=["lossless", "atmos"],
)
RESEARCH = {
    "note": "The album release has the same take. Compare the piano entrance.",
    "candidate": RECORDING,
    "sources": ["https://music.apple.com/us/song/987"],
}


def put(client, research=RESEARCH, path=PATH):
    response = client.put(path + "/research", json=research)
    assert response.status_code == 200, response.text
    return response.json()["research"]


def listed(client):
    return client.get("/api/reviews").json()["reviews"][0]


def attach(conn, key, provider, catalog, *, status="active", origin=None, library_id=None):
    conn.execute("INSERT OR IGNORE INTO tracks (canonical_id) VALUES (?)", (key,))
    conn.execute(
        "INSERT INTO track_provider_map "
        "(canonical_id, provider, catalog_id, status, raw_json, library_item_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (key, provider, catalog, status, json.dumps({"origin": origin}), library_id),
    )


def test_ranked_choices_stay_intact_and_researched_bind_uses_verified_metadata(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(5000), candidate(1000, catalog_id="321")])
        conn.execute("UPDATE provider_accounts SET storefront='ca' WHERE provider='apple'")
    baseline = listed(client)
    assert not baseline.get("research") and baseline["candidates"][0]["catalog_id"] == "321"
    research = put(client)
    assert research == put(client)
    item = listed(client)
    assert item.pop("research") == research
    assert item.pop("choice_revision") != baseline.pop("choice_revision")
    assert baseline.pop("decision_kind") == "link_group"
    assert item.pop("decision_kind") == "bind_release"
    assert item == baseline
    assert research["candidate"]["provider_url"] == "https://music.apple.com/ca/song/987"
    assert research["sources"] == RESEARCH["sources"]
    assert research["resolution"] == {
        "action": "merge",
        "research_catalog_id": "987",
        "target_canonical_id": None,
        "expected_source_canonical_id": "source",
    }
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM track_provider_map").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 0
    result = client.post(PATH + "/resolve", json=research["resolution"])
    assert result.status_code == 200 and result.json()["canonical_id"] == "source"
    with db.connect() as conn:
        binding = conn.execute("SELECT * FROM track_provider_map WHERE provider='apple'").fetchone()
        assert (binding["catalog_id"], binding["status"], binding["match_tier"]) == (
            "987",
            "active",
            "manual",
        )
        raw = json.loads(binding["raw_json"])
        assert {k: raw[k] for k in RECORDING} == RECORDING
        assert "note" not in raw and raw["origin"] == "manual_review"
        assert conn.execute("SELECT isrc FROM tracks").fetchone()[0] == RECORDING["isrc"]
    assert client.put(PATH + "/research", json=RESEARCH).status_code == 409


def test_matching_candidate_note_and_bulk_keep_original_choices(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(album="63")])
    put(client, {**RESEARCH, "candidate": candidate(album="63")})
    item = listed(client)
    assert len(item["candidates"]) == 1 and item["confidence_tier"] == "high"
    assert item["research"]["candidate"]["catalog_id"] == item["candidates"][0]["catalog_id"]
    note = put(client, {"note": "Listen for the studio ending."})
    assert note == {
        "note": "Listen for the studio ending.",
        "sources": [],
        "candidate": None,
        "resolution": None,
        "comparison_reason": None,
    }
    put(client)
    original = listed(client)["candidates"][0]
    action = {
        "review_id": "source",
        "action": "keep_separate",
        "expected_research_catalog_id": "987",
    }
    assert client.post("/api/reviews/batch-resolve", json={"items": [action]}).json()["succeeded"]
    with db.connect() as conn:
        assert {r[0] for r in conn.execute("SELECT catalog_id_a FROM manual_exclusions")} == {
            "123",
            "987",
        }
    assert client.post(PATH + "/undo").status_code == 200
    assert listed(client)["research"]["candidate"]["catalog_id"] == "987"
    top = {
        **action,
        "action": "merge",
        "target_provider": "apple",
        "target_catalog_id": original["catalog_id"],
    }
    assert client.post("/api/reviews/batch-resolve", json={"items": [top]}).json()["succeeded"]
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT catalog_id FROM track_provider_map WHERE provider='apple'"
            ).fetchone()[0]
            == "123"
        )


def test_owner_merge_retires_only_the_rejected_slot_and_keeps_playlist_handles(client):
    db = client.app.state.db
    with db.transaction() as conn:
        choices = [candidate(5000)]
        choices.insert(0, candidate(catalog_id="987", canonical_id="owner"))
        review(conn, "source", choices, origin="catalog_lookup")
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")
        attach(conn, "source", "ytm", "video")
        attach(conn, "owner", "apple", "987", library_id="i.album")
        conn.execute("INSERT INTO likes (canonical_id) VALUES ('source')")
        conn.execute("INSERT INTO playlists (playlist_id, name) VALUES ('mix', 'Mix')")
        conn.execute(
            "INSERT INTO playlist_items (id, playlist_id, canonical_id, position) "
            "VALUES (7, 'mix', 'source', 0), (8, 'mix', 'source', 1)"
        )
        conn.execute(
            "INSERT INTO playlist_item_provider_map (playlist_item_id, provider, provider_item_id) "
            "VALUES (7, 'ytm', 'handle-A'), (8, 'ytm', 'handle-B')"
        )
    research = put(client)
    assert research["candidate"]["canonical_id"] == "owner"
    assert research["resolution"]["target_canonical_id"] == "owner"
    action = {"action": "merge", "target_canonical_id": "owner"}
    action.update(target_provider="apple", target_catalog_id="987")
    result = client.post(
        "/api/reviews/batch-resolve", json={"items": [{**action, "review_id": "source"}]}
    )
    assert result.json()["succeeded"][0]["canonical_id"] == "owner"
    with db.connect() as conn:
        assert conn.execute("SELECT 1 FROM tracks WHERE canonical_id='source'").fetchone() is None
        assert {
            tuple(r)
            for r in conn.execute(
                "SELECT canonical_id, provider, catalog_id, library_item_id FROM track_provider_map"
            )
        } == {
            ("owner", "apple", "987", "i.album"),
            ("owner", "ytm", "video", None),
            ("owner", "spotify", "source", None),
        }
        assert conn.execute("SELECT canonical_id FROM likes").fetchone()[0] == "owner"
        assert [
            tuple(r)
            for r in conn.execute(
                "SELECT i.id, i.canonical_id, m.provider_item_id FROM playlist_items i "
                "JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id ORDER BY i.position"
            )
        ] == [(7, "owner", "handle-A"), (8, "owner", "handle-B")]
        assert list(conn.execute("PRAGMA foreign_key_check")) == []


@pytest.mark.parametrize("protected", ['origin', 'pending'])
def test_researched_merge_preserves_other_maps_and_dependent_pending_reviews(client, protected):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        catalog = "777" if protected == "different_id" else "123"
        attach(
            conn,
            "source",
            "apple",
            catalog,
            status="needs_review",
            origin="audit" if protected == "origin" else "catalog_lookup",
            library_id="i.keep" if protected == "library" else None,
        )
        attach(conn, "owner", "apple", "987")
        if protected == "pending":
            conn.execute(
                "INSERT INTO review_queue (review_id, canonical_id, target_provider, "
                "source_provider, source_track_json, candidates_json, reason) "
                "VALUES ('other','source','ytm','apple',?,'[]','other')",
                (json.dumps({"provider": "apple", "catalog_id": catalog}),),
            )
    action = put(client)["resolution"]
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.connect() as conn:
        kept = conn.execute("SELECT catalog_id FROM track_provider_map WHERE canonical_id='source'")
        assert [r[0] for r in kept] == [catalog]
        if protected in {"pending", "reference"}:
            assert (
                conn.execute("SELECT status FROM review_queue WHERE review_id='other'").fetchone()[
                    0
                ]
                == "pending"
            )


def test_conflicting_sibling_is_comparison_only_and_forged_actions_leave_maps_intact(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
        attach(conn, "source", "ytm", "first")
        attach(conn, "owner", "apple", "987")
        attach(conn, "owner", "ytm", "other")
    research = put(client)
    assert research["resolution"] is None and "YouTube Music" in research["comparison_reason"]
    assert research["candidate"]["provider_url"].endswith("/987")
    with db.connect() as conn:
        before = list(conn.execute("SELECT * FROM track_provider_map ORDER BY id"))
    for target in (None, "owner", "source"):
        forged = {
            "action": "merge",
            "research_catalog_id": "987",
            "target_canonical_id": target,
            "expected_source_canonical_id": "source",
        }
        assert client.post(PATH + "/resolve", json=forged).status_code == 409
    assert listed(client)["status"] == "pending"
    with db.connect() as conn:
        assert list(conn.execute("SELECT * FROM track_provider_map ORDER BY id")) == before


def test_reread_and_resolve_use_current_owner_and_reject_stale_source_or_candidate(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="987", canonical_id="stale")])
    bind = put(client)["resolution"]
    with db.transaction() as conn:
        attach(conn, "first", "apple", "987")
    first = listed(client)["research"]["resolution"]
    assert first["target_canonical_id"] == "first"
    assert client.post(PATH + "/resolve", json=bind).status_code == 409
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET catalog_id='555' WHERE canonical_id='first'")
        attach(conn, "second", "apple", "987")
    second = listed(client)["research"]["resolution"]
    assert second["target_canonical_id"] == "second"
    assert client.post(PATH + "/resolve", json=first).status_code == 409
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET status='unavailable' WHERE canonical_id='second'"
        )
    assert listed(client)["research"]["resolution"] is None
    assert client.post(PATH + "/resolve", json=second).status_code == 409
    with db.transaction() as conn:
        conn.execute("UPDATE track_provider_map SET status='active' WHERE canonical_id='second'")
        conn.execute("UPDATE track_provider_map SET canonical_id='first' WHERE provider='spotify'")
    assert listed(client)["research"]["resolution"] is None
    assert client.post(PATH + "/resolve", json=second).status_code == 409
    put(client, {"note": "Listen again."})
    assert client.post(PATH + "/resolve", json=second).status_code == 409
    assert listed(client)["status"] == "pending"


def test_excluded_recordings_and_live_job_block_research_actions(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
        attach(conn, "source", "ytm", "video")
        attach(conn, "owner", "apple", "987")
    action = put(client)["resolution"]
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", "video", "apple", "987", "now")
    assert "Keep separate" in listed(client)["research"]["comparison_reason"]
    assert client.post(PATH + "/resolve", json=action).status_code == 409
    with db.transaction() as conn:
        conn.execute("DELETE FROM manual_exclusions")
        conn.execute("INSERT INTO sync_runs (run_id,mode,status) VALUES ('run','live','running')")
    assert client.put(PATH + "/research", json={"note": "changed"}).status_code == 409
    assert client.post(PATH + "/resolve", json=action).status_code == 409
    assert listed(client)["research"]["note"] == RESEARCH["note"]


def test_claiming_last_ranked_choice_elsewhere_preserves_outstanding_research(client):
    payload = {"note": "Listen to the outro."}
    with client.app.state.db.transaction() as conn:
        review(conn, "source", [candidate(album="63")])
        review(conn, "winner", [candidate(album="63")])
    put(client, payload)
    action = {"action": "merge", "target_provider": "apple", "target_catalog_id": "123"}
    assert client.post("/api/reviews/winner/resolve", json=action).status_code == 200
    item = listed(client)
    assert (item["review_id"], item["status"]) == ("source", "pending")
    [choice] = item["candidates"]
    assert choice["canonical_id"] == "winner"
    assert choice["merge_aliases"] == [
        {"provider": "spotify", "catalog_id": "source", "primary_catalog_id": "winner"}
    ]
    assert item["research"]["note"] == payload["note"]
    if payload.get("candidate"):
        assert (
            client.post(PATH + "/resolve", json=item["research"]["resolution"]).status_code == 200
        )


def test_another_review_really_linking_the_researched_pair_completes_it(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "source", [candidate()])
        conn.execute(
            "INSERT INTO review_queue (review_id,canonical_id,source_provider,target_provider,"
            "source_track_json,candidates_json,reason) SELECT 'twin',canonical_id,source_provider,"
            "target_provider,source_track_json,?,reason FROM review_queue WHERE review_id='source'",
            (json.dumps([RECORDING]),),
        )
    put(client)
    action = {"action": "merge", "target_provider": "apple", "target_catalog_id": "987"}
    assert client.post("/api/reviews/twin/resolve", json=action).status_code == 200
    assert client.get("/api/reviews").json()["total"] == 0


@pytest.mark.parametrize("merge,slot_kind", [(True, 'pending'), (False, 'disposable')])
def test_bind_or_merge_rechecks_every_displaced_slot(client, merge, slot_kind):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        if merge:
            attach(conn, "owner", "apple", "987")
    action = put(client)["resolution"]
    canonical, provider, catalog = (
        ("owner", "spotify", None) if merge else ("source", "apple", "123")
    )
    with db.transaction() as conn:
        attach(
            conn,
            canonical,
            provider,
            catalog,
            status="needs_review",
            origin="audit" if slot_kind == "unknown" else "catalog_lookup",
            library_id="i.retain" if slot_kind == "library" else None,
        )
        if slot_kind == "pending":
            conn.execute(
                "INSERT INTO review_queue (review_id,canonical_id,source_provider,target_provider,"
                "source_track_json,candidates_json,reason) "
                "VALUES ('another',?,?,?,'{}','[]','other')",
                (canonical, "ytm", provider),
            )
        before = list(conn.execute("SELECT * FROM track_provider_map ORDER BY id"))
    view = client.get("/api/reviews?with_research=true").json()["reviews"][0]["research"]
    if slot_kind == "disposable":
        assert view["resolution"] == action
        assert client.post(PATH + "/resolve", json=action).status_code == 200
        return
    assert view["resolution"] is None and view["comparison_reason"]
    assert client.post(PATH + "/resolve", json=action).status_code == 409
    if merge:
        assert (
            client.post(
                PATH + "/resolve", json={"action": "merge", "target_canonical_id": "owner"}
            ).status_code
            == 409
        )
    with db.connect() as conn:
        assert list(conn.execute("SELECT * FROM track_provider_map ORDER BY id")) == before
        assert all(r[0] == "pending" for r in conn.execute("SELECT status FROM review_queue"))


def test_source_must_still_be_active_for_bind_and_confirmed_library_source_for_merge(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
    bind = put(client)["resolution"]
    for status in ("unavailable", "needs_review"):
        with db.transaction() as conn:
            conn.execute(
                "UPDATE track_provider_map SET status=? WHERE provider='spotify'", (status,)
            )
        assert listed(client)["research"]["resolution"] is None
        assert client.post(PATH + "/resolve", json=bind).status_code == 409
    with db.transaction() as conn:
        attach(conn, "owner", "apple", "987")
    assert listed(client)["research"]["resolution"] is None
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET library_item_id='saved' WHERE provider='spotify'"
        )
    action = listed(client)["research"]["resolution"]
    assert action["target_canonical_id"] == "owner"
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.connect() as conn:
        assert [
            tuple(r) for r in conn.execute("SELECT canonical_id,status FROM track_provider_map")
        ] == [("owner", "active"), ("owner", "active")]


def test_keep_separate_pins_displayed_evidence_deduplicates_and_undo_keeps_other_support(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
        conn.execute(
            "INSERT INTO review_queue (review_id,canonical_id,source_provider,target_provider,"
            "source_track_json,candidates_json,reason) SELECT 'other',canonical_id,source_provider,"
            "target_provider,source_track_json,candidates_json,reason FROM review_queue"
        )
    legacy = {"action": "keep_separate"}
    assert client.post("/api/reviews/other/resolve", json=legacy).status_code == 200
    put(client)
    for old in (None, "777"):
        action = {**legacy, "expected_research_catalog_id": old}
        assert client.post(PATH + "/resolve", json=action).status_code == 409
        response = client.post(
            "/api/reviews/batch-resolve", json={"items": [{**action, "review_id": "source"}]}
        ).json()
        assert response["failed"][0]["status_code"] == 409
    assert client.post(PATH + "/resolve", json=legacy).status_code == 200
    with db.connect() as conn:
        assert {r[0] for r in conn.execute("SELECT catalog_id_a FROM manual_exclusions")} == {"123"}
    assert client.post(PATH + "/undo").status_code == 200
    put(client, {**RESEARCH, "candidate": candidate()})
    action = {**legacy, "expected_research_catalog_id": "123"}
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.connect() as conn:
        saved = conn.execute("SELECT resolution_json FROM review_queue WHERE review_id='source'")
        assert len(json.loads(saved.fetchone()[0])["excluded_pairs"]) == 1
    assert client.post(PATH + "/undo").status_code == 200
    with db.connect() as conn:
        links = conn.execute("SELECT review_id FROM manual_exclusion_reviews")
        assert [r[0] for r in links] == ["other"]


def test_research_inputs_are_local_scoped_and_links_are_safe(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "source", [candidate()])
    note = put(client, {"note": "Listen."})
    for bad in (
        {"note": " "},
        {**RESEARCH, "status": "resolved"},
        {**RESEARCH, "resolution": {}},
        {**RESEARCH, "candidate": {**RECORDING, "canonical_id": "elsewhere"}},
        {**RESEARCH, "candidate": {**RECORDING, "catalog_id": "../987"}},
        {**RESEARCH, "candidate": {**RECORDING, "artwork_url": "https://example.com/image"}},
        {**RESEARCH, "candidate": {**RECORDING, "provider_url": "javascript:alert(1)"}},
        {**RESEARCH, "candidate": {**RECORDING, "duration_ms": True}},
        {**RESEARCH, "candidate": {**RECORDING, "isrc": "invalid"}},
        *(
            {"note": "Listen.", "sources": [url]}
            for url in (
                "javascript:alert(1)",
                "http://example.com",
                "https://user:pass@example.com/x",
                "https://127.1/songs",
                "https://x.localhost/path",
                "https://[::1]/",
            )
        ),
    ):
        assert client.put(PATH + "/research", json=bad).status_code == 422
    wrong = {**RESEARCH, "candidate": {**RECORDING, "provider": "ytm"}}
    assert client.put(PATH + "/research", json=wrong).status_code == 400
    assert client.put("/api/reviews/missing/research", json=RESEARCH).status_code == 404
    assert listed(client)["research"] == note


def test_research_filter_precedes_search_facets_and_pagination(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "a", [candidate(5000)], reason="version_mismatch")
        review(conn, "b", [candidate()])
        review(conn, "c", [candidate()])
        review(conn, "d", [candidate(5000)])
    put(client, {"note": "Piano ending"}, "/api/reviews/b")
    put(client, {"note": "Outro"}, "/api/reviews/d")
    assert client.post("/api/reviews/d/resolve", json={"action": "skip"}).status_code == 200
    assert client.get("/api/reviews").json()["total"] == 3
    page = client.get("/api/reviews?with_research=true&status=all&limit=1&offset=1").json()
    assert page["total"] == 2 and [r["review_id"] for r in page["reviews"]] == ["d"]
    assert page["counts_by_status"] == {"pending": 1, "skipped": 1}
    assert page["counts_by_confidence"] == {"high": 1, "medium": 0, "low": 1}
    assert page["counts_by_reason"] == {"album_mismatch": 2}
    assert client.get("/api/reviews?with_research=true&q=Piano").json()["total"] == 1
    assert client.get("/api/reviews?with_research=true&q=Tides").json()["total"] == 1


def test_upgrade_and_reaudit_preserve_research_for_regenerated_review(client):
    db = client.app.state.db
    dumps = {}
    for provider, catalog, title in [("spotify", "s1", "Tides"), ("apple", "101", "Tides (Live)")]:
        song = RemoteTrack(
            provider=provider,
            catalog_id=catalog,
            artist="Tivra",
            title=title,
            album="63",
            duration_ms=180_000,
        )
        dumps[provider] = ProviderDump(provider=provider, liked_tracks=[song])
    apply_dumps(db, dumps)
    with db.transaction() as conn:
        conn.execute("ALTER TABLE review_queue DROP COLUMN research_json")
        conn.execute("DELETE FROM schema_migrations WHERE version=11")
    init_db(db.db_path)
    old = listed(client)
    assert not old.get("research")
    note = put(client, {"note": "Compare the room ambience."}, "/api/reviews/" + old["review_id"])
    apply_dumps(db, dumps)
    refreshed = listed(client)
    assert refreshed["research"] == note and refreshed["status"] == "pending"
    assert refreshed["review_id"] == old["review_id"]
    assert refreshed["candidates"] == old["candidates"]


def test_racing_research_replacement_and_resolution_commit_one_choice(client):
    with client.app.state.db.transaction() as conn:
        review(conn, "source", [candidate()])
    action = put(client)["resolution"]
    barrier = Barrier(2)

    def run(which):
        barrier.wait(timeout=5)
        if which == "replace":
            return client.put(PATH + "/research", json={"note": "Listen again."}).status_code
        return client.post(PATH + "/resolve", json=action).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        replace, resolve = pool.map(run, ["replace", "resolve"])
    assert sorted([replace, resolve]) == [200, 409]
    with client.app.state.db.connect() as conn:
        row = conn.execute("SELECT * FROM review_queue").fetchone()
        count = conn.execute("SELECT count(*) FROM track_provider_map WHERE provider='apple'")
        assert count.fetchone()[0] == int(resolve == 200)
        assert (row["status"] == "pending") == (replace == 200)
        assert (json.loads(row["research_json"]).get("candidate") is None) == (replace == 200)


def test_partial_merge_retargets_the_moved_source_before_another_bind(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")
        attach(conn, "source", "ytm", "retained", status="needs_review", library_id="library-id")
        attach(conn, "owner", "apple", "987")
        conn.execute(
            "INSERT INTO review_queue (review_id,canonical_id,source_provider,target_provider,"
            "source_track_json,candidates_json,reason) SELECT 'other',canonical_id,source_provider,"
            "'ytm',source_track_json,?,reason FROM review_queue WHERE review_id='source'",
            (json.dumps([candidate(provider="ytm", catalog_id="chosen", album="63")]),),
        )
        conn.execute("INSERT INTO playlists (playlist_id,name) VALUES ('mix','Mix')")
        conn.execute(
            "INSERT INTO playlist_items (id,playlist_id,canonical_id,position) "
            "VALUES (42,'mix','source',0)"
        )
        conn.execute(
            "INSERT INTO playlist_item_provider_map (playlist_item_id,provider,"
            "provider_item_id) VALUES (42,'spotify','keep-occurrence')"
        )
    action = put(client)["resolution"]
    with db.transaction() as conn:
        conn.execute("INSERT INTO playlist_item_provider_map (playlist_item_id,provider,"
                     "provider_item_id) VALUES (42,'ytm','ambiguous')")
    blocked = client.get("/api/reviews?with_research=true").json()["reviews"][0]["research"]
    assert blocked["resolution"] is None and "playlist" in blocked["comparison_reason"]
    assert client.post(PATH + "/resolve", json=action).status_code == 409
    with db.transaction() as conn:
        conn.execute("DELETE FROM playlist_item_provider_map WHERE provider_item_id='ambiguous'")
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    other = listed(client)
    assert other["review_id"] == "other" and other["canonical_id"] == "owner"
    assert other["source_track"]["canonical_id"] == "owner"
    bind = {"action": "merge", "target_provider": "ytm", "target_catalog_id": "chosen"}
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET canonical_id='source' WHERE review_id='other'")
    assert client.post("/api/reviews/other/resolve", json=bind).status_code == 409
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET canonical_id='owner' WHERE review_id='other'")
    assert client.post("/api/reviews/other/resolve", json=bind).status_code == 200
    with db.connect() as conn:
        assert {
            tuple(r)
            for r in conn.execute(
                "SELECT canonical_id,catalog_id,library_item_id FROM track_provider_map "
                "WHERE provider='ytm'"
            )
        } == {("source", "retained", "library-id"), ("owner", "chosen", None)}
        assert tuple(
            conn.execute(
                "SELECT i.id,i.canonical_id,m.provider_item_id FROM playlist_items i JOIN "
                "playlist_item_provider_map m ON m.playlist_item_id=i.id"
            ).fetchone()
        ) == (42, "owner", "keep-occurrence")


def test_stale_bulk_selection_and_legacy_merge_cannot_drop_library_handles(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="987", canonical_id="owner"), candidate(5000)])
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")
        attach(conn, "owner", "apple", "987")
    rendered = put(client)["resolution"]
    put(client, {"note": "Listen again."})
    with db.transaction() as conn:
        attach(conn, "owner", "spotify", "protected", status="needs_review", library_id="saved")
        before = list(conn.execute("SELECT * FROM track_provider_map ORDER BY id"))
    for action in [
        rendered,
        {"action": "merge", "target_canonical_id": "owner"},
        {
            "action": "merge",
            "target_canonical_id": "owner",
            "target_provider": "apple",
            "target_catalog_id": "987",
        },
    ]:
        report = client.post(
            "/api/reviews/batch-resolve", json={"items": [{**action, "review_id": "source"}]}
        ).json()
        assert report["failed"][0]["status_code"] == 409
    with db.connect() as conn:
        assert list(conn.execute("SELECT * FROM track_provider_map ORDER BY id")) == before
        assert conn.execute("SELECT status FROM review_queue").fetchone()[0] == "pending"


def test_keep_separate_and_undo_leave_unrelated_or_library_backed_slots_untouched(client):
    catalog, handle = ("654", None)
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        attach(
            conn,
            "source",
            "apple",
            catalog,
            status="needs_review",
            origin="catalog_lookup",
            library_id=handle,
        )
        before = conn.execute("SELECT * FROM track_provider_map WHERE provider='apple'").fetchone()
    put(client)
    action = {
        "action": "keep_separate",
        "expected_choice_revision": listed(client)["choice_revision"],
    }
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.connect() as conn:
        assert (
            conn.execute("SELECT * FROM track_provider_map WHERE provider='apple'").fetchone()
            == before
        )
        receipt = conn.execute("SELECT resolution_json FROM review_queue").fetchone()[0]
        assert json.loads(receipt)["provisional_slot"] is None
    assert client.post(PATH + "/undo").status_code == 200
    with db.connect() as conn:
        assert (
            conn.execute("SELECT * FROM track_provider_map WHERE provider='apple'").fetchone()
            == before
        )


@pytest.mark.parametrize("superseded", [False, True])
def test_undo_restores_only_the_recorded_lookup_slot(client, superseded):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()], origin="catalog_lookup")
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")
    action = {
        "action": "keep_separate",
        "expected_choice_revision": listed(client)["choice_revision"],
    }
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.transaction() as conn:
        saved = json.loads(conn.execute("SELECT resolution_json FROM review_queue").fetchone()[0])
        assert saved["provisional_slot"]["catalog_id"] == "123"
        if superseded:
            conn.execute("UPDATE track_provider_map SET updated_at='later' WHERE provider='apple'")
    assert client.post(PATH + "/undo").status_code == 200
    with db.connect() as conn:
        restored = tuple(
            conn.execute(
                "SELECT catalog_id,status FROM track_provider_map WHERE provider='apple'"
            ).fetchone()
        )
        assert restored == ((None, "unavailable") if superseded else ("123", "needs_review"))


@pytest.mark.parametrize(
    "initial,with_research,change", [([], False, "candidates"), ([candidate()], True, "source")]
)
def test_keep_separate_rejects_changed_original_or_source_even_with_unchanged_research(
    client, initial, with_research, change
):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", initial)
    if with_research:
        put(client)
    revision = listed(client)["choice_revision"]
    action = {
        "action": "keep_separate",
        "expected_choice_revision": revision,
        "expected_research_catalog_id": "987" if with_research else None,
    }
    with db.transaction() as conn:
        if change == "candidates":
            conn.execute(
                "UPDATE review_queue SET candidates_json=?",
                (json.dumps([candidate(catalog_id="555")]),),
            )
        else:
            conn.execute("UPDATE track_provider_map SET catalog_id='new' WHERE provider='spotify'")
            conn.execute(
                "UPDATE review_queue SET source_track_json=?",
                (json.dumps({"provider": "spotify", "catalog_id": "new"}),),
            )
    assert client.post(PATH + "/resolve", json=action).status_code == 409
    batch = client.post(
        "/api/reviews/batch-resolve", json={"items": [{**action, "review_id": "source"}]}
    )
    assert batch.json()["failed"][0]["status_code"] == 409
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_exclusions").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM review_queue").fetchone()[0] == "pending"


def test_original_selection_cannot_follow_a_canonical_track_to_a_different_recording(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="123", canonical_id="former")])
        attach(conn, "former", "apple", "123")
    put(client)
    old_revision = listed(client)["choice_revision"]
    with db.transaction() as conn:
        conn.execute("INSERT INTO tracks (canonical_id) VALUES ('current')")
        conn.execute("UPDATE track_provider_map SET canonical_id='current' WHERE catalog_id='123'")
        attach(conn, "former", "apple", "987")
    for fields in (
        {},
        {"target_provider": "apple", "target_catalog_id": "123"},
        {
            "target_provider": "apple", "target_catalog_id": "123",
            "expected_choice_revision": old_revision,
        },
    ):
        choice = {"action": "merge", "target_canonical_id": "former", **fields}
        assert client.post(PATH + "/resolve", json=choice).status_code == 409
        batch = client.post(
            "/api/reviews/batch-resolve", json={"items": [{"review_id": "source", **choice}]}
        ).json()
        assert not batch["succeeded"] and batch["failed"][0]["status_code"] == 409
    assert listed(client)["status"] == "pending"
    with db.connect() as conn:
        links = dict(conn.execute(
            "SELECT catalog_id, canonical_id FROM track_provider_map WHERE provider='apple'"
        ))
        assert links == {"123": "current", "987": "former"}
    refreshed = listed(client)
    track = refreshed["candidates"][0]
    assert (track["provider"], track["catalog_id"], track["canonical_id"]) == (
        "apple", "123", "current"
    )
    action = {
        "action": "merge", "target_provider": track["provider"],
        "target_catalog_id": track["catalog_id"], "target_canonical_id": track["canonical_id"],
        "expected_choice_revision": refreshed["choice_revision"],
    }
    result = client.post(
        "/api/reviews/batch-resolve", json={"items": [{"review_id": "source", **action}]}
    ).json()
    assert result["succeeded"][0]["canonical_id"] == "current" and not result["failed"]


def test_original_candidate_inherits_provider_for_display_and_resolution(client):
    owned = True
    db = client.app.state.db
    original = candidate(canonical_id="owner" if owned else None, album="63")
    del original["provider"]
    with db.transaction() as conn:
        review(conn, "source", [original])
        attach(conn, "owner", "apple", "123")
    item = listed(client)
    track = item["candidates"][0]
    assert (track["provider"], track["catalog_id"]) == ("apple", "123")
    action = {
        "action": "merge", "target_provider": track["provider"],
        "target_catalog_id": track["catalog_id"], "target_canonical_id": track["canonical_id"],
        "expected_choice_revision": item["choice_revision"],
    }
    assert client.post(PATH + "/resolve", json=action).status_code == 200
    with db.connect() as conn:
        mappings = list(conn.execute(
            "SELECT DISTINCT canonical_id FROM track_provider_map WHERE status='active'"
        ))
        assert [m[0] for m in mappings] == ["owner" if owned else "source"]


def test_keep_separate_refreshes_when_another_review_claims_the_researched_recording(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate()])
        review(conn, "other", [candidate(catalog_id="987", album="63")])
    put(client)
    url = "/api/reviews?with_research=true"
    before = client.get(url).json()["reviews"][0]
    assert before["research"]["resolution"]["target_canonical_id"] is None
    assert client.post(
        "/api/reviews/other/resolve",
        json={"action": "merge", "target_provider": "apple", "target_catalog_id": "987"},
    ).status_code == 200
    now = client.get(url).json()["reviews"][0]
    assert now["research"]["comparison_reason"] and now["research"]["resolution"] is None
    assert now["choice_revision"] != before["choice_revision"]
    choice = {
        "action": "keep_separate", "expected_choice_revision": before["choice_revision"],
        "expected_research_catalog_id": "987",
    }
    assert client.post(PATH + "/resolve", json=choice).status_code == 409
    batch = client.post(
        "/api/reviews/batch-resolve", json={"items": [{"review_id": "source", **choice}]}
    ).json()
    assert not batch["succeeded"] and batch["failed"][0]["status_code"] == 409
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_exclusions").fetchone()[0] == 0
