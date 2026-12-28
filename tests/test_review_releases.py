"""Local review decisions preserve release identity and protect shared lookup slots."""

import json

import pytest

from music_brain.db import utcnow
from music_brain.ingest.models import RemoteTrack
from music_brain.matching.exclusions import insert_exclusion
from music_brain.matching.recording import recording_conflict
from music_brain.matching.recording_groups import link_canonical_aliases
from tests.test_audit_reviews import enqueue_pair, receipt, resolve
from tests.test_review_research import PATH, RECORDING, attach, put
from tests.test_reviews_power_ux import candidate, review

APPLE = {"target_provider": "apple", "target_catalog_id": "123"}


def lookup(conn, album="Collection", *, provisional=True):
    track = {**RECORDING, "catalog_id": "123", "album": album}
    review(conn, "source", [track], "album", origin="catalog_lookup")
    conn.execute("UPDATE tracks SET display_album='63' WHERE canonical_id='source'")
    if provisional:
        attach(conn, "source", "apple", "123", status="needs_review", origin="catalog_lookup")


def current(client, rid="source"):
    rows = client.get("/api/reviews").json()["reviews"]
    return next(r for r in rows if r["review_id"] == rid)


def decide(client, action="link_alias", **kwargs):
    revision = current(client)["choice_revision"]
    return resolve(client, "source", action, expected_choice_revision=revision, **kwargs)


@pytest.mark.parametrize("action", ['merge', 'keep_separate'])
def test_audit_does_not_claim_lookup_slot(client, action):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn, "63" if action == "merge" else "Collection")
        attach(conn, "keep", "apple", "456")
        audit = enqueue_pair(conn, source="source")
    assert audit
    blocked = current(client, audit)
    assert "provisional" in blocked["candidates"][0]["comparison_reason"]
    choice = current(client)["candidates"][0]
    assert not choice.get("comparison_reason")
    response = decide(client, action, **({} if action == "keep_separate" else APPLE))
    assert response.is_success, response.text
    with db.connect() as conn:
        slot = conn.execute(
            "SELECT catalog_id,status FROM track_provider_map "
            "WHERE canonical_id='source' AND provider='apple'"
        ).fetchone()
        assert tuple(slot) == (("123", "active") if action == "merge" else (None, "unavailable"))
    if action == "keep_separate":
        unblocked = current(client, audit)
        assert not unblocked["candidates"][0].get("comparison_reason")
        response = resolve(
            client,
            audit,
            "merge",
            target_canonical_id="keep",
            expected_choice_revision=unblocked["choice_revision"],
        )
        assert response.is_success, response.text


def test_audit_candidate_only_protects_exact_catalog_reference_when_not_retiring(client):
    exact = True
    with client.app.state.db.transaction() as conn:
        lookup(conn, "63")
        review(
            conn,
            "reverse",
            [candidate(canonical_id="source", catalog_id="123" if exact else "456")],
            reason="duplicate_recording",
        )
    choice = current(client)["candidates"][0]
    assert bool(choice.get("comparison_reason")) == exact
    assert decide(client, "merge", **APPLE).status_code == (409 if exact else 200)


@pytest.mark.parametrize("action", ["link_alias", "merge"])
def test_other_lookup_still_protects_provisional_slot(client, action):
    with client.app.state.db.transaction() as conn:
        lookup(conn, "63" if action == "merge" else "Collection")
        conn.execute("""
            INSERT INTO review_queue(review_id,canonical_id,source_provider,target_provider,
                source_track_json,candidates_json,reason)
            SELECT 'other',canonical_id,source_provider,target_provider,source_track_json,
                '[]',reason FROM review_queue
        """)
    assert "pending" in current(client)["candidates"][0]["comparison_reason"]
    assert decide(client, action, **APPLE).status_code == 409


def test_create_release_and_undo(client):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn)
    selection = APPLE
    catalog = "123"
    catalog = "987"
    suggestion = put(
        client, {"candidate": {**RECORDING, "album": "Collection"}, "note": "Same performance."}
    )
    assert suggestion["candidate"]["distinct_album"] and suggestion["resolution"] is None
    assert not suggestion["comparison_reason"]
    assert decide(client, research_catalog_id=catalog).status_code == 409
    selection = dict(research_catalog_id=catalog, expected_source_canonical_id="source")
    assert resolve(client, "source", "link_alias", **selection).status_code == 409
    item = dict(review_id="source", action="link_alias", **selection,
                expected_choice_revision=current(client)["choice_revision"])
    result = client.post("/api/reviews/batch-resolve", json={"items": [item]})
    assert result.is_success, result.text
    decision, = result.json()["succeeded"]
    saved = receipt(db, "source")
    new = saved["created_canonical_id"]
    assert new == decision["target_canonical_id"] and new != "source"
    assert (saved["target_provider"], saved["target_catalog_id"]) == ("apple", catalog)
    assert saved["provisional_slot"]["catalog_id"] == "123"
    with db.connect() as conn:
        track = conn.execute("SELECT * FROM tracks WHERE canonical_id=?", (new,)).fetchone()
        assert track["source_type"] == "catalog"
        assert (track["display_artist"], track["display_title"], track["display_album"]) == (
            "Tivra",
            "Tides",
            "Collection",
        )
        assert (track["norm_artist"], track["norm_title"], track["norm_album"]) == (
            "tivra",
            "tides",
            "collection",
        )
        for key in ("duration_ms", "isrc", "artwork_url"):
            assert track[key] == RECORDING[key]
        (binding,) = conn.execute("SELECT * FROM track_provider_map WHERE canonical_id=?", (new,))
        assert binding["provider"] == "apple" and binding["catalog_id"] == catalog
        assert (binding["match_tier"], binding["match_confidence"], binding["status"]) == (
            "manual",
            1.0,
            "active",
        )
        assert json.loads(binding["raw_json"])["origin"] == "manual_review"
        assert {
            r[0]
            for r in conn.execute(
                "SELECT canonical_id FROM recording_group_members WHERE group_id=?",
                (saved["group_id"],),
            )
        } == {"source", new}
        assert (
            conn.execute(
                "SELECT via_canonical_id FROM track_provider_fallbacks "
                "WHERE provider='apple' AND canonical_id='source'"
            ).fetchone()[0]
            == new
        )
    assert client.post(PATH + "/undo").is_success
    assert current(client)["status"] == "pending"
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM tracks WHERE canonical_id=?", (new,)).fetchone()
        assert not conn.execute("SELECT 1 FROM recording_groups").fetchone()
        assert not conn.execute("SELECT 1 FROM track_provider_fallbacks").fetchone()
        (slot,) = conn.execute("SELECT * FROM track_provider_map WHERE provider='apple'")
        assert slot["id"] == saved["provisional_slot"]["id"]
        assert (slot["status"], slot["catalog_id"]) == ("needs_review", "123")
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("use", ['playlist', 'review', 'write'])
def test_undo_cannot_delete_used_release(client, use):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn)
    new = decide(client, **APPLE).json()["created_canonical_id"]
    with db.transaction() as conn:
        if use == "playlist":
            conn.execute("INSERT INTO playlists(playlist_id,name) VALUES('p','Mix')")
            conn.execute(
                "INSERT INTO playlist_items(playlist_id,canonical_id,position) VALUES('p',?,0)",
                (new,),
            )
        if use == "review":
            review(conn, "other", [candidate(canonical_id=new)])
        if use == "write":
            conn.execute(
                "INSERT INTO pending_like_writes VALUES(?,'apple','likes','add','123',NULL,'r')",
                (new,),
            )
    assert client.post(PATH + "/undo").status_code == 409
    assert receipt(db, "source")["created_canonical_id"] == new
    with db.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM recording_group_members WHERE canonical_id=?", (new,)
        ).fetchone()


def test_remote_override_covers_siblings_and_undo_restores_exclusions(client):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn)
        attach(conn, "sibling", "ytm", "video")
    link_canonical_aliases(db, "source", "sibling")
    stale = current(client)["choice_revision"]
    with db.transaction() as conn:
        insert_exclusion(conn, "ytm", "video", "apple", "123", utcnow())
    choice = current(client)["candidates"][0]
    assert choice["link_exclusion_blocked"] and len(choice["link_blocking_exclusions"]) == 1
    assert (
        resolve(
            client,
            "source",
            "link_alias",
            expected_choice_revision=stale,
            override_exclusions=True,
            **APPLE,
        ).status_code
        == 409
    )
    assert decide(client, **APPLE).status_code == 409
    assert decide(client, override_exclusions=True, **APPLE).is_success
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM manual_exclusions").fetchone()
    assert client.post(PATH + "/undo").is_success
    assert current(client)["candidates"][0]["link_exclusion_blocked"]


def test_remote_link_rejects_owned_id(client):
    owner = "other"
    with client.app.state.db.transaction() as conn:
        lookup(conn, provisional=False)
        attach(conn, owner, "apple", "123")
    assert decide(client, **APPLE).status_code == 409


def test_new_owner_retargets_pending_choices_and_prevents_unsafe_undo(client):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn, provisional=False)
        review(conn, "other", [candidate()])
    new = decide(client, **APPLE).json()["created_canonical_id"]
    with db.connect() as conn:
        row = conn.execute("SELECT candidates_json FROM review_queue WHERE review_id='other'")
        assert json.loads(row.fetchone()[0])[0]["canonical_id"] == new
    assert client.post(PATH + "/undo").status_code == 409


@pytest.mark.parametrize("owned,album", [(True, 'Collection'), (False, '')])
def test_release_guard_uses_active_bindings_and_tolerates_missing_album(client, owned, album):
    with client.app.state.db.transaction() as conn:
        lookup(conn, album, provisional=False)
        if owned:
            attach(conn, "owner", "apple", "123")
            conn.execute(
                "UPDATE track_provider_map SET raw_json=? WHERE provider='apple'",
                (json.dumps({"album": album}),),
            )
    choice = current(client)["candidates"][0]
    assert choice["distinct_album"] == (album == "Collection")
    options = dict(APPLE)
    if owned:
        options["target_canonical_id"] = "owner"
    result = decide(client, "merge", **options)
    if album == "Collection":
        assert result.status_code == 409 and "Different releases" in result.text
    else:
        assert result.is_success, result.text


def test_same_isrc_explicit_featured_artist():
    artist, title, expected = ("The Oars, Z.o.Z", "Fade Away", None)
    song = RemoteTrack(
        provider="apple",
        catalog_id="123",
        artist="The Oars",
        title="Fade Away (feat. Z.o.Z.)",
        isrc="ZZABC0000006",
    )
    other = song.model_copy(update=dict(provider="spotify", artist=artist, title=title))
    for a, b in ((song, other), (other, song)):
        assert recording_conflict(a, b, same_isrc=True) == expected
        assert recording_conflict(a, b) is None


@pytest.mark.parametrize("state", ['inactive', 'wrong_candidate'])
def test_remote_link_rechecks_source_slot_and_input(client, state):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn)
        if state == "inactive":
            conn.execute(
                "UPDATE track_provider_map SET status='unavailable' WHERE provider='spotify'"
            )
    if state == "wrong_candidate":
        assert decide(client, target_provider="apple", target_catalog_id="456").status_code == 400
    else:
        assert current(client)["candidates"][0]["comparison_reason"]
        assert decide(client, **APPLE).status_code == 409
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM review_queue").fetchone()[0] == "pending"


def test_same_album_exclusion_disables_binding_and_research_link_shows_override(client):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn, "63")
        for catalog_id in ("123", "987"):
            insert_exclusion(conn, "spotify", "source", "apple", catalog_id, utcnow())
    put(client, {"candidate": {**RECORDING, "album": "Collection"}, "note": "Alternate."})
    item = current(client)
    assert "Keep separate" in item["candidates"][0]["comparison_reason"]
    assert decide(client, "merge", **APPLE).status_code == 409
    suggestion = item["research"]
    assert suggestion["candidate"]["link_exclusion_blocked"]
    assert not suggestion["comparison_reason"]
    selection = dict(research_catalog_id="987", expected_source_canonical_id="source")
    assert decide(client, **selection).status_code == 409
    assert decide(client, override_exclusions=True, **selection).is_success
    assert client.post(PATH + "/undo").is_success
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM manual_exclusions").fetchone()[0] == 2
        assert (
            conn.execute(
                "SELECT catalog_id FROM track_provider_map WHERE provider='apple'"
            ).fetchone()[0]
            == "123"
        )


def test_remote_link_undo_without_provisional_slot(client):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn, provisional=False)
    result = decide(client, **APPLE).json()
    assert result["provisional_slot"] is None
    assert client.post(PATH + "/undo").is_success
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM track_provider_map").fetchone()[0] == 1


def test_same_isrc_localized_guest_and_reordered_credits():
    song = RemoteTrack(
        provider="apple", catalog_id="123", artist="Artist", title="Song (feat. A & Z.o.Z.)"
    )
    for artist, title, expected in [
        ("Artist, Z.o.Z, A", "Song", None),
        ("Artist", "Song (ft. Z.o.Z., A)", None),
        ("Artist, ZoZ", "Song", "version"),
        ("Artist", "노래 (feat. ZoZ)", None),
    ]:
        other = song.model_copy(update=dict(provider="spotify", artist=artist, title=title))
        assert recording_conflict(song, other, same_isrc=True) == expected


def test_same_isrc_stylized_conjunction_and_self_titled_guest():
    pink_feat = RemoteTrack(
        provider="apple", catalog_id="1", artist="Lead", title="Song (feat. L!me)"
    )
    pink_artist = pink_feat.model_copy(
        update=dict(provider="spotify", artist="Lead, Lime", title="Song")
    )
    assert recording_conflict(pink_feat, pink_artist, same_isrc=True) is None
    assert recording_conflict(pink_artist, pink_feat, same_isrc=True) is None

    and_feat = RemoteTrack(
        provider="apple", catalog_id="2", artist="Lead", title="Song (feat. Alice and Bob)"
    )
    and_artist = and_feat.model_copy(
        update=dict(provider="spotify", artist="Lead, Alice, Bob", title="Song")
    )
    assert recording_conflict(and_feat, and_artist, same_isrc=True) is None
    assert recording_conflict(and_artist, and_feat, same_isrc=True) is None

    future_feat = RemoteTrack(
        provider="apple", catalog_id="3", artist="Lead", title="Jetwing (feat. Jetwing)"
    )
    future_solo = future_feat.model_copy(
        update=dict(provider="spotify", artist="Lead", title="Jetwing")
    )
    assert recording_conflict(future_feat, future_solo, same_isrc=True) == "version"
    assert recording_conflict(future_solo, future_feat, same_isrc=True) == "version"

    bare_a = RemoteTrack(provider="apple", catalog_id="4", artist="Lead", title="Song feat. Alice")
    bare_solo = bare_a.model_copy(update=dict(provider="spotify", title="Song"))
    bare_b = bare_a.model_copy(update=dict(provider="spotify", title="Song ft. Bob"))
    assert recording_conflict(bare_a, bare_solo, same_isrc=True) == "version"
    assert recording_conflict(bare_a, bare_b, same_isrc=True) == "version"

    bare_live = bare_a.model_copy(update=dict(title="Song feat. Alice (Live)"))
    solo_live = bare_a.model_copy(update=dict(provider="spotify", title="Song (Live)"))
    assert recording_conflict(bare_live, solo_live, same_isrc=True) == "version"

    bare_radio = bare_a.model_copy(update=dict(title="Song feat. Alice - Radio Edit"))
    solo_radio = bare_a.model_copy(update=dict(provider="spotify", title="Song - Radio Edit"))
    assert recording_conflict(bare_radio, solo_radio, same_isrc=True) == "version"

    bare_en_a = bare_a.model_copy(update=dict(title="Song feat. Alice\u2013Live"))
    bare_en_b = bare_a.model_copy(update=dict(provider="spotify", title="Song feat. Bob\u2013Live"))
    assert recording_conflict(bare_en_a, bare_en_b, same_isrc=True) == "version"

    amp_feat = and_feat.model_copy(
        update=dict(provider="spotify", title="Song (feat. Alice & Bob)")
    )
    assert recording_conflict(and_feat, amp_feat, same_isrc=True) is None
    assert recording_conflict(amp_feat, and_feat, same_isrc=True) is None

    wknd_a = RemoteTrack(
        provider="apple", catalog_id="6", artist="Lead", title="Song (feat. Alice & The Rivr)"
    )
    wknd_b = wknd_a.model_copy(
        update=dict(provider="spotify", title="Song (feat. The Rivr & Alice)")
    )
    assert recording_conflict(wknd_a, wknd_b, same_isrc=True) is None
    assert recording_conflict(wknd_b, wknd_a, same_isrc=True) is None

    band_feat = RemoteTrack(
        provider="apple", catalog_id="5", artist="Lead", title="Song (feat. Marlo)"
    )
    band_artist = band_feat.model_copy(
        update=dict(provider="spotify", artist="Lead, Marlo and the Engine", title="Song")
    )
    band_amp = band_feat.model_copy(
        update=dict(provider="spotify", artist="Lead, Marlo & The Engine", title="Song")
    )
    band_full_feat = band_feat.model_copy(
        update=dict(title="Song (feat. Marlo & The Engine)")
    )
    band_self_feat = RemoteTrack(
        provider="apple", catalog_id="7", artist="Marlo & The Engine",
        title="Song (feat. Marlo)",
    )
    band_self_solo = band_self_feat.model_copy(update=dict(provider="spotify", title="Song"))
    assert recording_conflict(band_feat, band_artist, same_isrc=True) == "version"
    assert recording_conflict(band_feat, band_amp, same_isrc=True) == "version"
    assert recording_conflict(band_full_feat, band_artist, same_isrc=True) is None
    assert recording_conflict(band_self_feat, band_self_solo, same_isrc=True) == "version"

    with_a = RemoteTrack(provider="apple", catalog_id="8", artist="Lead", title="Song (with Alice)")
    with_b = with_a.model_copy(update=dict(provider="spotify", title="Song (with Bob)"))
    feat_a = with_a.model_copy(update=dict(provider="spotify", title="Song (feat. Alice)"))
    assert recording_conflict(with_a, with_b, same_isrc=True) == "version"
    assert recording_conflict(with_a, feat_a, same_isrc=True) is None


@pytest.mark.parametrize("usage", ['pending_playlist', 'like_conflict'])
def test_remote_link_undo_blocked_by_receipts_skipped_reviews_and_holds(client, usage):
    db = client.app.state.db
    with db.transaction() as conn:
        lookup(conn)
    created = decide(client, **APPLE).json()["created_canonical_id"]
    with db.transaction() as conn:
        if usage == "pending_playlist":
            entries = [{"canonical_id": "source", "binding_canonical_id": created}]
            conn.execute(
                """
                INSERT INTO pending_playlist_writes(provider, scope, entries_json)
                VALUES('apple', 'playlist:pl1', ?)
                """,
                (json.dumps(entries),),
            )
        else:
            conn.execute(
                "INSERT INTO routine_like_conflicts(canonical_id, gain_snapshot_id) "
                "VALUES(?, NULL)",
                (created,),
            )
    assert client.post(PATH + "/undo").status_code == 409
    with db.connect() as conn:
        assert conn.execute("SELECT 1 FROM tracks WHERE canonical_id=?", (created,)).fetchone()


def test_source_track_json_only_album_enforced_in_bind_and_merge(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(conn, "source", [candidate(catalog_id="a1", album="Collection")], album="63")
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='source'")
        conn.execute(
            "UPDATE track_provider_map SET raw_json=NULL "
            "WHERE canonical_id='source' AND provider='spotify'"
        )
    assert current(client)["candidates"][0]["distinct_album"] is True
    bind_resp = decide(client, "merge", target_provider="apple", target_catalog_id="a1")
    assert bind_resp.status_code == 409
    assert "linked as aliases" in bind_resp.json()["detail"]

    with db.transaction() as conn:
        attach(conn, "other", "apple", "a1")
        conn.execute("UPDATE tracks SET display_album='Collection' WHERE canonical_id='other'")
    assert current(client)["candidates"][0]["distinct_album"] is True
    merge_resp = decide(
        client, "merge", target_canonical_id="other", target_provider="apple",
        target_catalog_id="a1",
    )
    assert merge_resp.status_code == 409
    assert "linked as aliases" in merge_resp.json()["detail"]


def test_allow_aliases_without_provider_collision_cannot_bypass_distinct_album_guard(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(
            conn, "source", [candidate(catalog_id="a1", canonical_id="other", album="Collection")]
        )
        conn.execute("UPDATE tracks SET display_album='63' WHERE canonical_id='source'")
        attach(conn, "other", "apple", "a1")
        conn.execute("UPDATE tracks SET display_album='Collection' WHERE canonical_id='other'")
    response = decide(
        client, "merge", target_canonical_id="other", target_provider="apple",
        target_catalog_id="a1", allow_aliases=True,
    )
    assert response.status_code == 409
    assert "linked as aliases" in response.json()["detail"]


def test_inactive_source_binding_album_enforced_when_display_album_blank(client):
    db = client.app.state.db
    with db.transaction() as conn:
        review(
            conn, "source",
            [candidate(catalog_id="a1", canonical_id="other", album="Collection")],
            album="",
        )
        conn.execute("UPDATE tracks SET display_album='' WHERE canonical_id='source'")
        conn.execute(
            "UPDATE track_provider_map SET status='needs_review', raw_json=? "
            "WHERE canonical_id='source' AND provider='spotify'",
            (json.dumps({"album": "63"}),),
        )
        attach(conn, "other", "apple", "a1")
        conn.execute("UPDATE tracks SET display_album='Collection' WHERE canonical_id='other'")
    item = current(client)
    assert item["candidates"][0]["distinct_album"] is True
    response = decide(
        client, "merge", target_canonical_id="other", target_provider="apple",
        target_catalog_id="a1",
    )
    assert response.status_code == 409
    assert "linked as aliases" in response.json()["detail"]


def test_stale_skip_undo_cannot_reverse_a_later_link(client):
    with client.app.state.db.transaction() as conn:
        lookup(conn)
    assert decide(client, "skip").is_success
    skipped = client.get("/api/reviews?status=skipped").json()["reviews"][0]
    undo = {"expected_choice_revision": skipped["choice_revision"]}
    assert client.post(PATH + "/undo", json=undo).is_success
    assert decide(client, **APPLE).is_success
    assert client.post(PATH + "/undo", json=undo).status_code == 409
    linked = client.get("/api/reviews?status=resolved").json()["reviews"][0]
    assert linked["resolution_action"] == "link_alias"
    assert client.post(
        PATH + "/undo", json={"expected_choice_revision": linked["choice_revision"]}
    ).is_success
