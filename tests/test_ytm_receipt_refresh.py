"""Full YTM audits must retain only independently identified private occurrences."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import ProviderDump, RemotePlaylist
from music_brain.ingest.snapshots import _write_snapshot, provider_maps
from music_brain.ingest.ytm import _ytm_track
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.uploads import (
    disputed_private_videos,
    private_video_owners,
    remember_private_videos,
    restricted_video_owners,
)
from music_brain.playlist_sync.identity import Identity
from music_brain.sync.live_plan import index_fresh_tracks
from music_brain.sync.ytm_private import playlist_uploads
from tests.test_playlist_removal_holds import _seed, _snapshot_items, _track
from tests.test_ytm_private_playlists import (
    REMOTE,
    SCOPE,
    _playlist_state,
    _seed_private,
    _upload,
)


def _case(tmp_path, *, live=False):
    db = init_db(tmp_path / "audit.db")
    _seed(db, jazz_tombstone=False)
    with db.transaction() as conn:
        fallback, exact = _seed_private(conn, "live" if live else "public")
        if not live:
            conn.execute("DELETE FROM sync_snapshots WHERE scope LIKE 'live:%'")
        # Three occurrences of one private video, with two different logical owners.
        rows = [dict(fallback, position=0), dict(exact, position=1)]
        for handle, owner in [("second", "logical"), ("third", "physical")]:
            key = REMOTE + ":" + handle
            meta = {"live": True} if live else {"provider": "ytm", "catalog_id": key}
            item = conn.execute(
                """INSERT INTO playlist_items(playlist_id,canonical_id,position,
                   provider_item_meta_json) VALUES('pl_jazz',?,?,?)""",
                (owner, len(rows), json.dumps(meta)),
            ).lastrowid
            conn.execute(
                """INSERT INTO playlist_item_provider_map(playlist_item_id,provider,
                   provider_item_id) VALUES(?,'ytm',?)""",
                (item, key),
            )
            fields = fallback if owner == "logical" else {"canonical_id": owner}
            rows.append(
                dict(
                    fields,
                    item_id=item,
                    library_item_id=handle,
                    catalog_id=fallback["catalog_id"],
                    position=len(rows),
                )
            )
        rows.append(_snapshot_items(conn, "ytm", SCOPE)[0])
        for name in [SCOPE, "live:" + SCOPE] if live else [SCOPE]:
            _write_snapshot(conn, "ytm", name, {"items": rows}, utcnow())
    tracks = []
    for row in rows[:-1]:
        track = _upload(row["catalog_id"][3:])
        track.library_item_id = track.raw_metadata["setVideoId"] = row["library_item_id"]
        tracks.append(track)
    tracks.append(_track("ytm", "A"))
    playlist = RemotePlaylist(
        provider="ytm", provider_playlist_id=REMOTE, name="Jazz", is_owner=True, tracks=tracks
    )
    return db, playlist, rows


def _audit(db, playlist):
    apply_dumps(db, {"ytm": ProviderDump(provider="ytm", playlists=[playlist])})
    with db.connect() as conn:
        return _snapshot_items(conn, "ytm", SCOPE)


@pytest.mark.parametrize("live", [False, True])
def test_refresh_keeps_exact_and_historical_receipts_by_occurrence(tmp_path, live):
    db, playlist, rows = _case(tmp_path, live=live)
    if not live:
        # The earlier audit captured only the item ID. The scoped setVideoId
        # map independently verifies which occurrence the fresh read names.
        legacy = [{k: v for k, v in row.items() if k != "library_item_id"} for row in rows]
        with db.transaction() as conn:
            _write_snapshot(conn, "ytm", SCOPE, {"items": legacy}, utcnow())
    # The historical group has no current pointer. Its receipt remains exact.
    baseline = None
    for order in ([0, 1, 2, 3, 4], [3, 2, 0, 1, 4], [3, 2, 0, 1, 4]):
        tracks = [playlist.tracks[i] for i in order]
        tracks[0].title = "Updated title"
        actual = _audit(db, playlist.model_copy(update={"tracks": tracks}))
        if live and order[0] != 0:
            assert actual == baseline
            with db.connect() as conn:
                proof = playlist_uploads(conn, {SCOPE: tracks}, private_video_owners(conn))
                assert len(proof[SCOPE]) == 4
                assert _snapshot_items(conn, "ytm", "live:" + SCOPE) == rows
            continue
        baseline = actual
        assert actual[0]["title"] == "Updated title"
        assert "item_id" not in actual[-1]  # Public tracks retain the ordinary audit format.
        with db.connect() as conn:
            for pos, i in enumerate(order[:-1]):
                expected = dict(rows[i], position=pos)
                assert actual[pos] == dict(
                    expected, title=tracks[pos].title, artist=tracks[pos].artist
                )
                item = conn.execute(
                    "SELECT canonical_id,position,deleted_at FROM playlist_items WHERE id=?",
                    (expected["item_id"],),
                ).fetchone()
                assert item["canonical_id"] == expected["canonical_id"]
                assert item["deleted_at"] is None
                if not live:
                    assert item["position"] == pos
            if live:
                assert _snapshot_items(conn, "ytm", "live:" + SCOPE) == rows
            vetoes = {}
            proof = playlist_uploads(
                conn, {SCOPE: tracks}, private_video_owners(conn), vetoes=vetoes
            )
            assert len(proof[SCOPE]) == 4, vetoes


@pytest.mark.parametrize(
    "fault",
    ["wrong_logical", "duplicate_handle", "conflicting_live", "deleted", "reused_handle", "swap"],
)
def test_refresh_rejects_disputed_claim(tmp_path, fault):
    db, playlist, rows = _case(tmp_path, live=fault == "conflicting_live")
    row = rows[0]
    old_id = row["item_id"]
    row.update(
        {
            "wrong_id": {"item_id": rows[2]["item_id"]},
            "wrong_handle": {"library_item_id": "third"},
            "wrong_logical": {"canonical_id": "physical"},
            "wrong_binding": {"binding_canonical_id": "logical"},
            "wrong_position": {"position": False},
            "detached": {"representation": "detached"},
            "unverified": {"removal_unverified": True},
            "invalid_revision": {"group_revision": True},
            "conflicting_live": {"group_revision": 78},
        }.get(fault, {})
    )
    if fault == "duplicate_handle":
        rows[-1]["library_item_id"] = row["library_item_id"]
    with db.transaction() as conn:
        _write_snapshot(conn, "ytm", SCOPE, {"items": rows}, utcnow())
        if fault == "deleted":
            conn.execute("UPDATE playlist_items SET deleted_at='then' WHERE id=?", (old_id,))
    first = playlist.tracks[0]
    if fault == "reused_handle":
        playlist.tracks[-1].library_item_id = first.library_item_id
    if fault == "swap":
        first.raw_metadata["ytm_swap_projected"] = True
    before = _playlist_state(db)
    assert _audit(db, playlist) == rows
    assert _playlist_state(db) == before
    if fault == "deleted":
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT deleted_at FROM playlist_items WHERE id=?", (old_id,)
                ).fetchone()[0]
                == "then"
            )


def test_partial_read_and_removal_do_not_replay_receipts(tmp_path):
    db, playlist, saved = _case(tmp_path)
    playlist.tracks.clear()
    playlist.tracks_complete = False
    assert _audit(db, playlist) == saved
    playlist.tracks_complete = True
    # An empty read cannot authorize deletion of an existing private copy.
    assert _audit(db, playlist) == saved


def test_repeated_audits_cannot_turn_an_unverified_owner_into_proof(tmp_path):
    db, playlist, rows = _case(tmp_path)
    playlist.tracks = playlist.tracks[:1]
    missing = dict(rows[0])
    del missing["item_id"]
    with db.transaction() as conn:
        _write_snapshot(conn, "ytm", SCOPE, {"items": [missing]}, utcnow())
    for _ in range(2):
        (observed,) = _audit(db, playlist)
        assert observed == missing
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT canonical_id FROM playlist_items WHERE id=?", (rows[0]["item_id"],)
                ).fetchone()[0]
                == "logical"
            )
            proof = playlist_uploads(conn, {SCOPE: playlist.tracks}, private_video_owners(conn))
            assert proof == {SCOPE: None}


def _private_like(video):
    track = _ytm_track(
        {"videoId": video, "album": {"id": "FEmusic_library_privately_owned_album_1"}}, {}
    )
    assert track.raw_metadata["source_type"] == "upload"
    return track


def _weaken_exact_binding(conn, state):
    if state == "absent":
        conn.execute(
            "DELETE FROM track_provider_map WHERE provider='ytm' AND catalog_id='yt-exact'"
        )
        return
    raw = json.dumps(dict(source_type="catalog", catalog_id="yt-exact"))
    conn.execute(
        """UPDATE track_provider_map SET raw_json=?, status=?
           WHERE provider='ytm' AND catalog_id='yt-exact'""",
        (raw if state == "catalog" else None, "unavailable" if state == "inactive" else "active"),
    )


@pytest.mark.parametrize("bound", [False, True])
def test_audit_consumers_only_get_a_veto_even_after_rediscovery(tmp_path, bound):
    db, playlist, rows = _case(tmp_path, live=True)
    with db.transaction() as conn:
        _weaken_exact_binding(conn, "null" if bound else "absent")
        if bound:
            conn.execute("INSERT INTO recording_groups(group_id) VALUES('g')")
            conn.execute(
                """INSERT INTO recording_group_members(group_id,canonical_id)
                   VALUES('g','logical'),('g','exact')"""
            )
            conn.execute(
                """INSERT INTO track_provider_fallbacks(canonical_id,provider,via_canonical_id)
                   VALUES('logical','ytm','exact')"""
            )
            assert Identity(conn).target("ytm", ["logical"]) == ("yt-exact", "exact")
    video = "yt-exact"
    dump = ProviderDump(provider="ytm", playlists=[playlist])

    def check(conn, _result):
        assert disputed_private_videos(conn) == {video}
        assert _snapshot_items(conn, "ytm", SCOPE) == rows
        for track in (_private_like(video), _track("ytm", "exact")):
            fresh = {"ytm": {"likes": [track]}}
            index_fresh_tracks(conn, fresh, routine=True)
        assert video not in private_video_owners(conn)
        maps = provider_maps(conn)
        assert (("ytm", "exact") in maps) == bound
        assert restricted_video_owners(conn).get(video) == ("exact" if bound else None)
        identity = Identity(conn)
        assert identity.target("ytm", ["exact"]) is None
        assert identity.target("ytm", ["logical"]) is None
        assert identity.target("ytm", ["A"]) == ("yt-A", "A")

    for _ in range(2):
        apply_dumps(db, {"ytm": dump}, before_commit=check)
        playlist.tracks[1] = _track("ytm", "exact")
        dump.liked_tracks = [playlist.tracks[1]]


def test_later_upload_classification_cannot_validate_a_disputed_occurrence(tmp_path):
    db, playlist, rows = _case(tmp_path, live=True)
    with db.transaction() as conn:
        conn.execute("""UPDATE track_provider_map SET raw_json=NULL
                        WHERE provider='ytm' AND catalog_id='yt-exact'""")
    assert _audit(db, playlist) == rows
    with db.transaction() as conn:
        # Discovery in another scope can identify the video as a private
        # upload. It cannot retroactively certify the old playlist receipt.
        remember_private_videos(conn, {"yt-exact"})
        assert private_video_owners(conn)["yt-exact"] == "exact"
    assert _audit(db, playlist) == rows
    with db.connect() as conn:
        proof = playlist_uploads(conn, {SCOPE: playlist.tracks}, private_video_owners(conn))
        assert proof == {SCOPE: None}


@pytest.mark.parametrize("raw", ['{"canonical_id":"prior","title":"Prior title"}', "{"])
def test_disputed_alias_retains_its_original_evidence(tmp_path, raw):
    db, playlist, rows = _case(tmp_path, live=True)
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM track_provider_map WHERE provider='ytm' AND catalog_id='yt-exact'"
        )
        conn.execute(
            """INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
               VALUES('exact','ytm','yt-exact',?)""",
            (raw,),
        )
    for _ in range(2):
        assert _audit(db, playlist) == rows
        with db.connect() as conn:
            saved = conn.execute(
                """SELECT raw_json FROM track_provider_aliases
                   WHERE provider='ytm' AND catalog_id='yt-exact'"""
            ).fetchone()[0]
            prior = {"prior_raw_json": raw} if raw == "{" else json.loads(raw)
            assert json.loads(saved) == dict(prior, ytm_private_disputed=True)
            proof = playlist_uploads(conn, {SCOPE: None}, private_video_owners(conn))
            assert proof == {SCOPE: None}


@pytest.mark.parametrize("bound", [False, True])
def test_frozen_video_retains_matcher_generated_peer_before_live(tmp_path, bound):
    db = init_db(tmp_path / "audit.db")
    playlist = RemotePlaylist(
        provider="ytm", provider_playlist_id=REMOTE, name="Jazz", is_owner=True,
        tracks=[_track("ytm", "exact")],
    )
    dumps = {
        "spotify": ProviderDump(provider="spotify", liked_tracks=[_track("spotify", "exact")]),
        "ytm": ProviderDump(provider="ytm", playlists=[playlist]),
    }
    apply_dumps(db, dumps)
    query = """SELECT provider,catalog_id,canonical_id,match_tier FROM track_provider_map
               WHERE status='active' ORDER BY provider"""
    with db.connect() as conn:
        original = list(conn.execute(query))
        assert len(original) == 2 and original[0]["canonical_id"] == original[1]["canonical_id"]
        assert not conn.execute("SELECT 1 FROM sync_snapshots WHERE scope LIKE 'live:%'").fetchone()
    if not bound:
        with db.transaction() as conn:
            conn.execute("DELETE FROM track_provider_map WHERE provider='ytm'")
            original = list(conn.execute(query))
    dumps["spotify"] = ProviderDump(provider="spotify")
    for tracks in ([_upload("exact")], [_track("ytm", "exact")], []):
        playlist.tracks = tracks
        apply_dumps(db, dumps)
        with db.connect() as conn:
            assert list(conn.execute(query)) == original


def test_private_like_holds_a_missing_occurrence_even_without_other_uploads(tmp_path):
    db, playlist, rows = _case(tmp_path)
    saved = [dict(rows[1], position=0), dict(rows[-1], position=1)]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE track_provider_map SET raw_json=NULL WHERE provider='ytm' AND catalog_id=?",
            (rows[1]["catalog_id"],),
        )
        conn.execute(
            "DELETE FROM playlist_items WHERE canonical_id IN ('logical', 'physical')"
        )
        _write_snapshot(conn, "ytm", SCOPE, {"items": saved}, utcnow())
    # No private labels in the playlist itself. The only warning is in Likes.
    dump = ProviderDump(
        provider="ytm",
        liked_tracks=[_private_like("yt-exact")],
        playlists=[playlist.model_copy(update={"tracks": playlist.tracks[-1:]})],
    )
    before = _playlist_state(db)
    apply_dumps(db, {"ytm": dump})
    assert _playlist_state(db) == before
    with db.connect() as conn:
        assert "yt-exact" not in private_video_owners(conn)


@pytest.mark.parametrize("history", ["audit", "pin"])
def test_unread_history_reserves_only_the_previously_claimed_video(tmp_path, history):
    db, playlist, rows = _case(tmp_path, live=True)
    exact = rows[1]
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM track_provider_map WHERE provider='ytm' AND catalog_id='yt-exact'"
        )
        for kind, scope in [("audit", SCOPE), ("live", "live:" + SCOPE)]:
            if kind != history:
                _write_snapshot(conn, "ytm", scope, {"items": []}, utcnow())
        if history == "pin":
            pin = dict(
                catalog_id="yt-exact", provider_item_id=REMOTE + ":setexact",
                canonical_id="exact", binding_canonical_id="exact",
            )
            conn.execute(
                "UPDATE playlist_items SET provider_item_meta_json=? WHERE id=?",
                (json.dumps({"live": True, "ytm_private": pin}), exact["item_id"]),
            )
    before = _playlist_state(db)
    dump = ProviderDump(
        provider="ytm",
        liked_tracks=[_private_like(video) for video in ("yt-exact", "yt-D", "yt-new")],
        playlists=[playlist.model_copy(update={"tracks_complete": False, "tracks": []})],
    )
    for _ in range(2):
        result = apply_dumps(db, {"ytm": dump})
        assert _playlist_state(db) == before
        with db.connect() as conn:
            assert not conn.execute(
                """SELECT 1 FROM track_provider_bindings
                   WHERE provider='ytm' AND catalog_id='yt-exact'"""
            ).fetchone()
            # The known, unclaimed D can still gain a privacy label, and a
            # genuinely new upload can still be discovered in the same read.
            owners = private_video_owners(conn)
            assert owners["yt-D"] == "D"
            assert result.likes["ytm"] == {"D", owners["yt-new"]}


def test_unread_playlist_keeps_split_conflict_when_the_video_is_seen_elsewhere(tmp_path):
    db, playlist, _ = _case(tmp_path, live=True)
    with db.transaction() as conn:
        conn.execute("""UPDATE track_provider_map
                        SET raw_json=json_set(raw_json,'$.canonical_id','logical')
                        WHERE provider='ytm' AND catalog_id='yt-physical'""")
    dump = ProviderDump(
        provider="ytm",
        liked_tracks=[_upload("physical")],
        playlists=[playlist.model_copy(update={"tracks_complete": False, "tracks": []})],
    )
    apply_dumps(db, {"ytm": dump})
    with db.connect() as conn:
        assert (
            conn.execute(
                """SELECT json_extract(raw_json,'$.canonical_id') FROM track_provider_map
               WHERE provider='ytm' AND catalog_id='yt-physical'"""
            ).fetchone()[0]
            == "logical"
        )
        proof = playlist_uploads(conn, {SCOPE: playlist.tracks}, private_video_owners(conn))
        assert proof == {SCOPE: None}


@pytest.mark.parametrize(
    "conflict", [None, "legacy", "nested_wrong_owner", "competing_alias", "primary_conflict"]
)
def test_private_alias_does_not_dispute_an_unlabeled_public_primary(tmp_path, conflict):
    db, playlist, rows = _case(tmp_path, live=True)
    alias = {"catalog_id": "yt-shelf", "source_type": "upload"}
    if conflict == "nested_wrong_owner":
        alias["raw_metadata"] = {"canonical_id": "other"}
    payload = json.dumps(alias)
    with db.transaction() as conn:
        conn.execute("UPDATE tracks SET source_type='upload' WHERE canonical_id='A'")
        conn.execute(
            """INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
               VALUES('A','ytm','yt-shelf',?)""", (payload,),
        )
        if conflict == "competing_alias":
            conn.execute(
                """INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
                   VALUES('A','ytm','yt-shelf-2',?)""",
                (json.dumps({"source_type": "upload", "video_id": "yt-A"}),),
            )
        if conflict in ("primary_conflict", "primary_owner", "nested_legacy_primary"):
            detail = {
                "primary_conflict": {"raw_metadata": {"video_id": "yt-shelf"}},
                "primary_owner": {"logical_canonical_id": "other"},
                "nested_legacy_primary": {"attributes": {"isPrivate": True}},
            }[conflict]
            conn.execute(
                """UPDATE track_provider_map SET raw_json=?
                   WHERE provider='ytm' AND catalog_id='yt-A'""",
                (json.dumps(detail),),
            )
        if conflict == "legacy":
            conn.execute(
                """UPDATE track_provider_map SET raw_json=?
                   WHERE provider='ytm' AND catalog_id='yt-A'""",
                (json.dumps({"raw_metadata": {"source_type": "upload"}}),),
            )
    for attempt in range(2):
        likes = [_private_like("yt-A")] if conflict == "like" and not attempt else []
        dump = ProviderDump(provider="ytm", playlists=[playlist], liked_tracks=likes)
        apply_dumps(db, {"ytm": dump})
        with db.connect() as conn:
            assert _snapshot_items(conn, "ytm", SCOPE) == rows
            assert ("yt-A" in disputed_private_videos(conn)) == bool(conflict)
            target = Identity(conn).target("ytm", ["A"])
            assert target == (None if conflict else ("yt-A", "A"))
            assert private_video_owners(conn)["yt-shelf"] == "A"


def test_audits_keep_personal_playlist_target_without_a_public_catalog_peer(tmp_path):
    db, playlist, _ = _case(tmp_path, live=True)
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM track_provider_map WHERE canonical_id='physical' AND provider='spotify'"
        )
        conn.execute(
            """UPDATE track_provider_map SET catalog_id='i.physical',library_item_id='i.physical'
               WHERE provider='apple' AND canonical_id='physical'"""
        )
    for _ in range(2):
        _audit(db, playlist)
        with db.connect() as conn:
            assert Identity(conn).target("ytm", ["physical"]) == ("yt-physical", "physical")
