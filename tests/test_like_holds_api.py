"""Read-only Likes holds: current conflicts, interrupted writes, and Spotify vetoes."""

import hashlib
import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from music_brain.ingest.snapshots import _catalog_hash
from tests.assertions import assert_public

_LEAK = "LEAKED-SNAPSHOT-FIELD"
_TOKEN = "FAKE-VALUE"
_RETRY = "HISTORICAL-RETRY-NOT-A-HOLD"
_DISPUTE = "GENERIC-DISPUTE-NOT-A-HOLD"
_ART = "https://i.scdn.co/image/hold-art"
_FAVORITES = "Spotify Liked songs, YouTube Music likes, and Apple Music favorites"
_LIBRARY = "Spotify Liked songs, YouTube Music likes, and the Apple Music library"
_BOTH = (
    "Spotify Liked songs, YouTube Music likes, Apple Music favorites, and the Apple Music library"
)


def test_empty_holds(client: TestClient) -> None:
    body = client.get("/api/likes/holds").json()
    assert body == {
        "total": 0,
        "limit": 50,
        "offset": 0,
        "counts": {
            "songs": 0,
            "routine_conflict": 0,
            "uncertain_write": 0,
            "spotify_save_veto": 0,
            "identity_uncertain": 0,
        },
        "warnings": [],
        "songs": [],
    }
    assert client.post("/api/likes/holds").status_code == 405


def test_holds_and_other_recordings_use_their_own_track_sources(client: TestClient) -> None:
    _seed_current(client)
    with client.app.state.db.transaction() as conn:
        conn.executemany(
            "UPDATE tracks SET source_type = ? WHERE canonical_id = ?",
            [("upload", "overlap"), ("local", "stored-alias"), (None, "catalog-other")],
        )
        conn.execute(
            "INSERT INTO pending_like_aliases (canonical_id, alias_id) VALUES ('overlap', 'lost')"
        )
    body = client.get("/api/likes/holds").json()
    song = _song(body, "overlap")
    assert song["source_type"] == "upload"
    write = next(hold for hold in song["holds"] if hold["kind"] == "uncertain_write")
    expected = {"catalog-other": "catalog", "stored-alias": "local", "lost": None}
    assert {a["canonical_id"]: a["source_type"] for a in write["aliases"]} == expected
    for cid, source in expected.items():
        assert _song(body, cid)["source_type"] == source


def test_current_holds_overlap_without_treating_history_as_blocking(client: TestClient) -> None:
    _seed_current(client)
    before = _fingerprint(client)

    body = client.get("/api/likes/holds", params={"limit": 50}).json()
    assert_public(body, _TOKEN, _RETRY, _DISPUTE, _LEAK)
    raw = json.dumps(body)
    for absent in (
        _TOKEN,
        _RETRY,
        _DISPUTE,
        _LEAK,
        "javascript:",
        "2099-09-09",
        "Dispute Title",
        "Absence Title",
        "Retry Title",
        "Gone Title",
        "receipt-only-song",
        "not-a-veto",
        "string-true",
        "numeric-true",
        "gone-veto",
    ):
        assert absent not in raw
    assert body["warnings"] == []
    assert body["counts"] == {
        "songs": 9,
        "routine_conflict": 3,
        "uncertain_write": 4,
        "spotify_save_veto": 5,
        "identity_uncertain": 3,
    }
    assert [song["canonical_id"] for song in body["songs"]] == [
        "orphan-write",
        "overlap",
        "stored-alias",
        "catalog-other",
        "plain-conflict",
        "provisional-only",
        "live-only",
        "bad-time",
        "returned-veto",
    ]

    overlap = _song(body, "overlap")
    assert overlap["artist"] == "Ada Artist"
    assert overlap["title"] == "Overlap Title"
    assert overlap["album"] == "Overlap Album"
    assert overlap["artwork_url"] == _ART
    assert overlap["in_library"] is True
    assert overlap["liked"] is True
    assert overlap["identity_uncertain"] is True
    assert [hold["kind"] for hold in overlap["holds"]] == [
        "routine_conflict",
        "uncertain_write",
        "spotify_save_veto",
    ]
    conflict, write, veto = overlap["holds"]
    assert conflict["provider"] == "apple"
    assert conflict["scope"] == "likes"
    assert conflict["gain_captured_at"] == "2026-04-01T00:00:00Z"
    assert "Apple Music favorites checkpoint" in conflict["reason"]
    assert "not when the Like was added" in conflict["reason"]
    assert "2026-04-01" not in conflict["reason"]
    assert "fresh read of that list shows the song" in conflict["guidance"]
    assert "read-only preview does not release it either" in conflict["guidance"]
    assert "This page does not release the hold or change any service" in conflict["guidance"]
    assert _FAVORITES in conflict["guidance"]
    assert write["role"] == "requested"
    assert write["provider"] == "spotify"
    assert write["scope"] == "likes"
    assert write["action"] == "add"
    assert write["catalog_id"] == "spot-cat"
    assert write["library_item_id"] == "spot-lib"
    assert write["run_id"] == "run-overlap"
    assert write["unresolved_catalog"] is True
    assert write["identity_uncertain"] is True
    assert [alias["canonical_id"] for alias in write["aliases"]] == [
        "catalog-other",
        "stored-alias",
    ]
    assert "2 other recordings" in write["reason"]
    assert "does not have one unique local recording" in write["reason"]
    _assert_unresolved_group(write["guidance"], linked=True)
    assert "membership can differ" not in write["guidance"]
    assert "2026-06-01" not in json.dumps(overlap)
    assert "2026-06-02" not in veto["reason"]
    assert veto["persistence"] == "provisional_and_live"
    assert veto["saved_at"] == "2026-06-02T00:00:00Z"
    assert veto["save_time_unreadable"] is False
    assert veto["action"] == "remove"
    assert veto["provider"] == "spotify"
    assert "provisional veto" in veto["reason"]
    assert "live Liked songs row" in veto["reason"]
    assert "Only removal from Spotify is blocked" in veto["reason"]
    assert "will not remove this song from Spotify" in veto["guidance"]
    assert "Other services can still change" in veto["guidance"]
    assert "read-only preview does not release it either" in veto["guidance"]
    assert "does not release the hold or contact Spotify" in veto["guidance"]
    assert "unchanged" not in veto["guidance"].casefold()
    assert "retry" not in veto["guidance"].casefold()
    for song in body["songs"]:
        for hold in song["holds"]:
            assert re.search(r"\d{4}-\d{2}-\d{2}T", hold["reason"]) is None
            assert re.search(r"\d{4}-\d{2}-\d{2}T", hold["guidance"]) is None
            assert _ART not in hold["reason"]
            assert _ART not in hold["guidance"]

    alias = _song(body, "stored-alias")
    assert alias["identity_uncertain"] is True
    assert [hold["kind"] for hold in alias["holds"]] == ["routine_conflict", "uncertain_write"]
    assert alias["holds"][0]["provider"] is None
    assert alias["holds"][0]["gain_captured_at"] is None
    assert "No checkpoint is stored" in alias["holds"][0]["reason"]
    assert "no longer" not in alias["holds"][0]["reason"]
    assert "gone" not in alias["holds"][0]["guidance"]
    assert "later read does not end the hold" in alias["holds"][0]["guidance"]
    assert "fresh read of that list shows the song" not in alias["holds"][0]["guidance"]
    linked = alias["holds"][1]
    assert linked["role"] == "alias"
    assert linked["requested_canonical_id"] == "overlap"
    assert linked["unresolved_catalog"] is True
    assert "Overlap Title by Ada Artist" in linked["reason"]
    _assert_unresolved_group(linked["guidance"], linked=True)
    assert "membership can differ" in linked["guidance"]
    assert any(item["canonical_id"] == "catalog-other" for item in linked["aliases"])

    other = _song(body, "catalog-other")
    assert other["holds"][0]["role"] == "alias"
    assert other["holds"][0]["unresolved_catalog"] is True
    assert other["in_library"] is True

    plain = _song(body, "plain-conflict")
    assert plain["artwork_url"] is None
    assert plain["identity_uncertain"] is False
    assert len(plain["holds"]) == 1
    assert plain["holds"][0]["gain_captured_at"] is None
    assert "No checkpoint is stored" in plain["holds"][0]["reason"]
    assert "no longer" not in plain["holds"][0]["reason"]
    assert "later read does not end the hold" in plain["holds"][0]["guidance"]
    assert "fresh read of that list shows the song" not in plain["holds"][0]["guidance"]
    assert "javascript:" not in plain["holds"][0]["reason"]

    provisional = _song(body, "provisional-only")
    assert provisional["liked"] is False
    assert provisional["holds"][0]["persistence"] == "provisional"
    assert provisional["holds"][0]["saved_at"] == "2026-03-03T03:03:03Z"
    assert "2026-03-03" not in provisional["holds"][0]["reason"]
    assert "not yet stored on the live row" in provisional["holds"][0]["reason"]
    assert "Other services can still change" in provisional["holds"][0]["guidance"]

    live = _song(body, "live-only")
    assert live["liked"] is False
    assert live["holds"][0]["persistence"] == "live"
    assert live["holds"][0]["saved_at"] == "2026-05-01T12:30:00Z"
    assert "2026-05-01" not in live["holds"][0]["reason"]
    assert "not yet stored" not in live["holds"][0]["reason"]
    assert "Only removal from Spotify is blocked" in live["holds"][0]["reason"]
    assert "Other services can still change" in live["holds"][0]["guidance"]

    bad = _song(body, "bad-time")
    assert bad["holds"][0]["saved_at"] is None
    assert bad["holds"][0]["save_time_unreadable"] is True
    assert "not a complete instant" in bad["holds"][0]["reason"]
    assert "yesterday" not in json.dumps(bad)

    returned = _song(body, "returned-veto")
    assert returned["holds"][0]["persistence"] == "live"
    assert returned["holds"][0]["saved_at"] == "2026-07-07T07:07:07Z"
    assert "2026-01-01" not in json.dumps(returned)
    assert "provisional" not in returned["holds"][0]["reason"]

    orphan = _song(body, "orphan-write")
    assert orphan["in_library"] is False
    assert orphan["liked"] is None
    assert orphan["title"] == ""
    assert orphan["identity_uncertain"] is False
    removed = orphan["holds"][0]
    assert removed["action"] == "remove"
    assert removed["scope"] == "apple_library"
    assert removed["provider"] == "apple"
    assert removed["library_item_id"] is None
    assert removed["run_id"] == "run-orphan"
    assert "Apple Music library" in removed["reason"]
    assert removed["unresolved_catalog"] is False
    _assert_ordinary_release(removed["guidance"])
    assert "every service and the Apple Music library" in removed["guidance"]
    assert "Agreement alone cannot" not in removed["guidance"]
    assert "one group" not in removed["guidance"]

    filtered = client.get("/api/likes/holds", params={"kind": "spotify_save_veto"}).json()
    assert filtered["total"] == 5
    assert filtered["counts"]["songs"] == 9
    kept = _song(filtered, "overlap")
    assert {hold["kind"] for hold in kept["holds"]} == {
        "routine_conflict",
        "uncertain_write",
        "spotify_save_veto",
    }
    assert "plain-conflict" not in {song["canonical_id"] for song in filtered["songs"]}

    by_alias = client.get("/api/likes/holds", params={"q": "Bea Artist"}).json()
    assert {song["canonical_id"] for song in by_alias["songs"]} == {
        "overlap",
        "stored-alias",
        "catalog-other",
    }
    by_catalog = client.get("/api/likes/holds", params={"q": "SPOT-CAT"}).json()
    assert {song["canonical_id"] for song in by_catalog["songs"]} == {
        "overlap",
        "stored-alias",
        "catalog-other",
    }
    by_album = client.get("/api/likes/holds", params={"q": "  Overlap Album  "}).json()
    assert [song["canonical_id"] for song in by_album["songs"]] == ["overlap"]
    spotify = client.get("/api/likes/holds", params={"q": "spotify"}).json()
    spotify_ids = {song["canonical_id"] for song in spotify["songs"]}
    assert "plain-conflict" not in spotify_ids
    assert "orphan-write" not in spotify_ids
    assert "overlap" in spotify_ids
    assert client.get("/api/likes/holds", params={"q": "Dispute Title"}).json()["total"] == 0

    page = client.get("/api/likes/holds", params={"limit": 1, "offset": 1}).json()
    assert page["total"] == 9
    assert page["limit"] == 1
    assert [song["canonical_id"] for song in page["songs"]] == ["overlap"]
    assert client.get("/api/likes/holds", params={"offset": 50}).json()["songs"] == []
    assert client.get("/api/likes/holds", params={"limit": 500}).json()["limit"] == 200
    rejected = client.get("/api/likes/holds", params={"kind": "removal_retry"})
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "Unknown hold type."
    assert client.post("/api/likes/holds").status_code == 405
    assert _fingerprint(client) == before


def test_stale_provisional_veto_is_not_a_hold(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        _track(conn, "stale-only", "Stale", "Only")
        _track(conn, "live-flag", "Live", "Flag")
        live_id, live_hash, captured = _snapshot(
            conn,
            "spotify",
            "live:likes",
            [
                {
                    "canonical_id": "live-flag",
                    "spotify_unlike_veto": True,
                    "added_at": "2026-05-05T05:05:05Z",
                }
            ],
            "live-hash",
            "2026-05-05T00:00:00Z",
        )
        _snapshot(
            conn,
            "spotify",
            "veto:likes",
            {
                "checkpoint": [0, "nope", "nope"],
                "saves": {
                    "stale-only": "2026-05-05T05:05:05Z",
                    "live-flag": "2026-05-05T05:05:05Z",
                },
                "absent": [],
            },
            "veto-hash",
            "2026-05-05T00:00:01Z",
        )
        assert live_id and live_hash and captured
    body = client.get("/api/likes/holds").json()
    assert body["warnings"] == []
    assert [song["canonical_id"] for song in body["songs"]] == ["live-flag"]
    assert body["songs"][0]["holds"][0]["persistence"] == "live"
    assert "stale-only" not in json.dumps(body)


def test_unreadable_spotify_records_are_omitted_with_a_warning(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        _track(conn, "kept-live", "Kept", "Live")
        _track(conn, "missed-provisional", "Missed", "Provisional")
        live_id, live_hash, captured = _snapshot(
            conn,
            "spotify",
            "live:likes",
            [{"canonical_id": "kept-live", "spotify_unlike_veto": True}],
            "live-hash",
            "2026-05-05T00:00:00Z",
        )
        conn.execute(
            """
            INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json, captured_at)
            VALUES ('spotify', 'veto:likes', 'bad', 'not-json', '2026-05-05T00:00:01Z')
            """
        )
    body = client.get("/api/likes/holds").json()
    assert body["warnings"] == [
        "Spotify's provisional save-time veto could not be read. Other holds are still listed."
    ]
    assert [song["canonical_id"] for song in body["songs"]] == ["kept-live"]
    assert "missed-provisional" not in json.dumps(body)
    assert live_id and live_hash and captured

    with client.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM sync_snapshots")
        conn.execute("DELETE FROM tracks")
        _track(conn, "kept-provisional", "Kept", "Provisional")
        live_id, live_hash, captured = _snapshot(
            conn, "spotify", "live:likes", "not-json", "live-hash", "2026-08-08T00:00:00Z"
        )
        _snapshot(
            conn,
            "spotify",
            "veto:likes",
            {
                "checkpoint": [live_id, live_hash, captured],
                "saves": {"kept-provisional": "2026-08-08T08:08:08Z"},
                "absent": [],
            },
            "veto-hash",
            "2026-08-08T00:00:01Z",
        )
    body = client.get("/api/likes/holds").json()
    assert body["warnings"] == [
        "The Spotify Liked songs checkpoint could not be read for save-time vetoes. "
        "Other holds are still listed."
    ]
    song = body["songs"][0]
    assert song["canonical_id"] == "kept-provisional"
    assert song["holds"][0]["persistence"] == "provisional"
    assert song["holds"][0]["saved_at"] == "2026-08-08T08:08:08Z"


def test_omitted_and_invalid_checkpoints_stay_distinct_from_an_unanchored_conflict(
    client: TestClient,
) -> None:
    with client.app.state.db.transaction() as conn:
        _track(conn, "anchored-blank", "Ann Artist", "Blank Checkpoint", artwork=_ART)
        _track(conn, "anchored-bad", "Bea Artist", "Bad Checkpoint")
        _track(conn, "unanchored", "Cora Artist", "Missing Checkpoint")
        _track(conn, "spotify-quiet", "Dee Artist", "Quiet Save")
        _track(conn, "spotify-bad", "Eve Artist", "Bad Save")
        blank_id, _, _ = _snapshot(conn, "ytm", "live:likes", [], "blank-hash", "")
        bad_id, _, _ = _snapshot(conn, "apple", "live:likes", [], "bad-hash", "not-a-time")
        _snapshot(
            conn,
            "spotify",
            "live:likes",
            [
                {"canonical_id": "spotify-quiet", "spotify_unlike_veto": True},
                {
                    "canonical_id": "spotify-bad",
                    "spotify_unlike_veto": True,
                    "added_at": "yesterday",
                },
            ],
            "live-hash",
            "2026-05-05T00:00:00Z",
        )
        conn.execute(
            """
            INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id)
            VALUES ('anchored-blank', ?), ('anchored-bad', ?), ('unanchored', NULL)
            """,
            (blank_id, bad_id),
        )
    body = client.get("/api/likes/holds").json()
    assert body["warnings"] == []
    blank = _song(body, "anchored-blank")
    assert blank["artwork_url"] == _ART
    blank_hold = blank["holds"][0]
    assert blank_hold["provider"] == "ytm"
    assert blank_hold["scope"] == "likes"
    assert blank_hold["gain_captured_at"] is None
    assert "YouTube Music likes checkpoint" in blank_hold["reason"]
    assert "not a complete instant" not in blank_hold["reason"]
    assert "no longer available" not in blank_hold["reason"]
    assert "fresh read of that list shows the song" in blank_hold["guidance"]
    assert _ART not in blank_hold["reason"]
    assert _ART not in blank_hold["guidance"]

    bad = _song(body, "anchored-bad")["holds"][0]
    assert bad["provider"] == "apple"
    assert bad["gain_captured_at"] is None
    assert "not-a-time" not in json.dumps(bad)
    assert "not a complete instant" in bad["reason"]
    assert "no longer available" not in bad["reason"]
    assert "fresh read of that list shows the song" in bad["guidance"]
    assert "later read does not end the hold" not in bad["guidance"]

    missing = _song(body, "unanchored")["holds"][0]
    assert missing["provider"] is None
    assert missing["gain_captured_at"] is None
    assert "No checkpoint is stored" in missing["reason"]
    assert "no longer" not in missing["reason"]
    assert "gone" not in missing["guidance"]
    assert "later read does not end the hold" in missing["guidance"]
    assert "fresh read of that list shows the song" not in missing["guidance"]

    quiet = _song(body, "spotify-quiet")["holds"][0]
    assert quiet["saved_at"] is None
    assert quiet["save_time_unreadable"] is False
    assert "not a complete instant" not in quiet["reason"]
    assert "Only removal from Spotify is blocked" in quiet["reason"]
    assert "Other services can still change" in quiet["guidance"]
    assert "read-only preview does not release it either" in quiet["guidance"]

    broken = _song(body, "spotify-bad")["holds"][0]
    assert broken["saved_at"] is None
    assert broken["save_time_unreadable"] is True
    assert "yesterday" not in json.dumps(broken)
    assert "not a complete instant" in broken["reason"]
    assert "Other services can still change" in broken["guidance"]


def test_unreadable_spotify_records_with_no_other_holds_are_not_an_empty_catalog(
    client: TestClient,
) -> None:
    with client.app.state.db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO sync_snapshots (
                provider, scope, snapshot_hash, snapshot_json, captured_at
            ) VALUES
                ('spotify', 'live:likes', 'bad-live', 'not-json', '2026-01-01T00:00:00Z'),
                ('spotify', 'veto:likes', 'bad-veto', 'not-json', '2026-01-01T00:00:01Z')
            """
        )
    body = client.get("/api/likes/holds").json()
    assert body["songs"] == []
    assert body["total"] == 0
    assert body["counts"]["songs"] == 0
    assert body["warnings"] == [
        "Spotify's provisional save-time veto could not be read. Other holds are still listed.",
        "The Spotify Liked songs checkpoint could not be read for save-time vetoes. "
        "Other holds are still listed.",
    ]


def test_guidance_follows_the_configured_apple_lists(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        _track(conn, "held", "Held", "Song")
        conn.execute(
            """
            INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id)
            VALUES ('held', NULL)
            """
        )
    guidance = client.get("/api/likes/holds").json()["songs"][0]["holds"][0]["guidance"]
    assert _FAVORITES in guidance
    for mapping, phrase in (("library", _LIBRARY), ("both", _BOTH)):
        with client.app.state.db.transaction() as conn:
            conn.execute("UPDATE sync_settings SET apple_likes_mapping = ?", (mapping,))
        text = client.get("/api/likes/holds").json()["songs"][0]["holds"][0]["guidance"]
        assert phrase in text


def test_holds_connection_rejects_writes(client: TestClient, monkeypatch) -> None:
    from music_brain.matching import like_holds

    def collect(conn):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE holds_probe (id INTEGER)")
        return {
            "conflicts": {},
            "writes": {},
            "groups": {},
            "unresolved": set(),
            "provisional": {},
            "live": {},
            "tracks": {},
            "lists": _FAVORITES,
            "warnings": [],
        }

    monkeypatch.setattr(like_holds, "_collect", collect)
    body = client.get("/api/likes/holds").json()
    assert body["songs"] == []
    with client.app.state.db.connect() as conn:
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'holds_probe'").fetchone()
            is None
        )


def test_badge_read_skips_unused_map_and_owner_lookups(client: TestClient, monkeypatch) -> None:
    from music_brain.matching import like_holds

    calls = {"maps": 0, "owners": []}
    original_maps = like_holds.provider_maps
    original_owners = like_holds._spotify_catalog_owners

    def maps(conn, provider=None):
        calls["maps"] += 1
        return original_maps(conn, provider)

    def owners(conn, catalogs):
        calls["owners"].append(set(catalogs))
        return original_owners(conn, catalogs)

    monkeypatch.setattr(like_holds, "provider_maps", maps)
    monkeypatch.setattr(like_holds, "_spotify_catalog_owners", owners)
    with client.app.state.db.transaction() as conn:
        _track(conn, "quiet-conflict", "Ada", "Quiet")
        _track(conn, "idle-song", "Bee", "Idle")
        conn.execute(
            """
            INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id)
            VALUES ('quiet-conflict', NULL)
            """
        )
        conn.execute(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id)
            VALUES ('idle-song', 'spotify', 'idle-cat')
            """
        )
        _snapshot(
            conn,
            "spotify",
            "live:likes",
            [{"canonical_id": "idle-song", "catalog_id": "idle-cat"}],
            "idle-live",
            "2026-01-01T00:00:00Z",
        )
    before = _fingerprint(client)
    quiet = client.get("/api/likes/holds", params={"limit": 1}).json()
    assert _fingerprint(client) == before
    assert calls == {"maps": 0, "owners": []}
    assert quiet["counts"]["songs"] == 1
    assert quiet["songs"][0]["canonical_id"] == "quiet-conflict"

    with client.app.state.db.transaction() as conn:
        live_id, live_hash, live_at = _snapshot_replace(
            conn,
            "spotify",
            "live:likes",
            [
                {"canonical_id": "idle-song", "catalog_id": "idle-cat"},
                {
                    "canonical_id": "veto-song",
                    "catalog_id": "veto-cat",
                    "spotify_unlike_veto": True,
                    "added_at": "2026-05-01T00:00:00Z",
                },
                {"canonical_id": "prov-song", "catalog_id": "prov-cat"},
            ],
            "veto-live",
            "2026-02-02T00:00:00Z",
        )
        _snapshot(
            conn,
            "spotify",
            "veto:likes",
            {
                "checkpoint": [live_id, live_hash, live_at],
                "saves": {"prov-song": "2026-03-03T03:03:03Z"},
            },
            "prov-veto",
            "2026-02-02T00:00:01Z",
        )
    before = _fingerprint(client)
    narrowed = client.get("/api/likes/holds", params={"limit": 1}).json()
    assert _fingerprint(client) == before
    assert calls["maps"] == 0
    assert calls["owners"] == [{"veto-cat", "prov-cat"}]
    assert narrowed["counts"]["spotify_save_veto"] == 2
    assert {song["canonical_id"] for song in client.get("/api/likes/holds").json()["songs"]} >= {
        "quiet-conflict",
        "veto-song",
        "prov-song",
    }
    assert calls["maps"] == 0
    assert calls["owners"] == [{"veto-cat", "prov-cat"}, {"veto-cat", "prov-cat"}]

    with client.app.state.db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO pending_like_writes (
                canonical_id, provider, scope, action, catalog_id, library_item_id, run_id
            ) VALUES ('quiet-conflict', 'apple', 'likes', 'add', 'apple-cat', NULL, 'run-quiet')
            """
        )
    client.get("/api/likes/holds", params={"limit": 1})
    assert calls["maps"] == 1


def _assert_unresolved_group(guidance: str, *, linked: bool) -> None:
    assert "Agreement alone cannot clear this group." in guidance
    assert "Resolve the identities first." in guidance
    assert "exactly one local owner" in guidance
    assert "different recording from the interrupted request" in guidance
    _assert_release_requirements(guidance, linked=linked)


def _assert_ordinary_release(guidance: str) -> None:
    assert "Agreement alone cannot" not in guidance
    _assert_release_requirements(guidance, linked=False)


def _assert_release_requirements(guidance: str, *, linked: bool) -> None:
    assert "write-enabled sync" in guidance
    assert "complete fresh reads" in guidance
    assert "must agree across its configured lists" in guidance
    assert "changed identity" in guidance
    assert "missing provider match" in guidance
    assert "does not send this request" in guidance
    assert "does not send the request again" in guidance
    assert "This page does not send, cancel, or override it." in guidance
    assert "read-only preview does not release the hold" in guidance
    assert "retry" not in guidance.casefold()
    if linked:
        assert "one group" in guidance
        assert "different membership" in guidance
    else:
        assert "different membership" not in guidance


def _seed_current(client: TestClient) -> None:
    digest = _catalog_hash("apple", "shared-cat")
    assert digest == hashlib.sha256(b"apple:shared-cat").hexdigest()
    with client.app.state.db.transaction() as conn:
        _track(conn, "overlap", "Ada Artist", "Overlap Title", "Overlap Album", _ART)
        _track(conn, "stored-alias", "Bea Artist", "Alias Title")
        _track(conn, "catalog-other", "Cat Artist", "Other Title")
        _track(conn, "plain-conflict", "Dee Artist", "Plain Title", artwork="javascript:alert(1)")
        _track(conn, "provisional-only", "Eve Artist", "Provisional Title")
        _track(conn, "live-only", "Fay Artist", "Live Title")
        _track(conn, "bad-time", "Gus Artist", "Bad Time Title")
        _track(conn, "returned-veto", "Hex Artist", "Returned Title")
        _track(conn, "review-only", "Ivy Artist", "Dispute Title")
        _track(conn, "absence-only", "Jay Artist", "Absence Title")
        _track(conn, "retry-only", "Kay Artist", "Retry Title")
        _track(conn, "gone-veto", "Lee Artist", "Gone Title")
        conn.execute("INSERT INTO likes (canonical_id, is_liked) VALUES ('overlap', 1)")
        conn.execute(
            """
            INSERT INTO likes (canonical_id, is_liked, deleted_at)
            VALUES ('provisional-only', 1, '2020-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id)
            VALUES ('catalog-other', 'apple', 'shared-cat')
            """
        )
        live_rows = [
            {
                "canonical_id": "overlap",
                "spotify_unlike_veto": True,
                "added_at": "2026-06-01T00:00:00Z",
                "note": _LEAK,
                "access_token": _TOKEN,
            },
            {"canonical_id": "live-only", "spotify_unlike_veto": True},
            {
                "canonical_id": "live-only",
                "spotify_unlike_veto": True,
                "added_at": "2026-05-01T12:30:00Z",
            },
            {
                "canonical_id": "returned-veto",
                "spotify_unlike_veto": True,
                "added_at": "2026-07-07T07:07:07Z",
                "like_receipt_unverified": True,
            },
            {"canonical_id": "not-a-veto", "spotify_unlike_veto": False},
            {"canonical_id": "string-true", "spotify_unlike_veto": "true"},
            {"canonical_id": "numeric-true", "spotify_unlike_veto": 1},
            "not-a-row",
        ]
        live_id, live_hash, live_at = _snapshot(
            conn, "spotify", "live:likes", live_rows, "live-hash", "2026-02-02T02:02:02Z"
        )
        apple_id, _, _ = _snapshot(
            conn, "apple", "live:likes", [], "gain-hash", "2026-04-01T00:00:00Z"
        )
        veto = {
            "checkpoint": [live_id, live_hash, live_at],
            "saves": {
                "overlap": "2026-06-02T00:00:00Z",
                "provisional-only": "2026-03-03T03:03:03Z",
                "bad-time": "yesterday",
                "gone-veto": "2099-09-09T09:09:09Z",
                "returned-veto": "2026-01-01T01:01:01Z",
            },
            "absent": ["gone-veto", "returned-veto"],
        }
        _snapshot(conn, "spotify", "veto:likes", veto, "veto-hash", "2026-02-02T02:02:03Z")
        conn.execute(
            """
            INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id)
            VALUES ('overlap', ?)
            """,
            (apple_id,),
        )
        conn.execute(
            """
            INSERT INTO routine_like_conflicts (canonical_id, gain_snapshot_id)
            VALUES ('plain-conflict', NULL), ('stored-alias', NULL)
            """
        )
        conn.execute(
            """
            INSERT INTO pending_like_writes (
                canonical_id, provider, scope, action, catalog_id, library_item_id, run_id
            ) VALUES
                ('overlap', 'spotify', 'likes', 'add', 'spot-cat', 'spot-lib', 'run-overlap'),
                ('orphan-write', 'apple', 'apple_library', 'remove', 'apple-cat', NULL,
                 'run-orphan')
            """
        )
        conn.execute(
            """
            INSERT INTO pending_like_aliases (canonical_id, alias_id)
            VALUES ('overlap', 'stored-alias')
            """
        )
        conn.executemany(
            "INSERT INTO pending_like_catalogs (canonical_id, catalog_hash) VALUES (?, ?)",
            (("overlap", digest), ("overlap", "unresolved-hash")),
        )
        conn.executemany(
            """
            INSERT INTO pending_removal_evidence (
                source, source_scope, destination, destination_scope, canonical_id,
                prior_json, observed_key, target_key
            ) VALUES ('spotify', 'likes', 'apple', 'likes', ?, ?, 'observed', ?)
            """,
            (
                ("retry-only", json.dumps({"note": _RETRY}), "retry-target"),
                ("overlap", json.dumps({"note": _RETRY}), "overlap-target"),
            ),
        )
        conn.execute(
            """
            INSERT INTO routine_like_absences (snapshot_id, canonical_id)
            VALUES (?, 'absence-only')
            """,
            (live_id,),
        )
        conn.execute(
            """
            INSERT INTO contradicted_like_receipts (snapshot_id, canonical_id, observed_absent)
            VALUES (?, 'receipt-only-song', 0)
            """,
            (live_id,),
        )
        conn.execute(
            """
            INSERT INTO review_queue (
                review_id, source_provider, target_provider, canonical_id,
                source_track_json, reason, status
            ) VALUES ('rev-hold', 'spotify', 'apple', 'review-only', ?, 'ambiguous', 'pending')
            """,
            (json.dumps({"note": _DISPUTE}),),
        )


def _track(
    conn,
    canonical_id: str,
    artist: str,
    title: str,
    album: str = "",
    artwork: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO tracks (
            canonical_id, display_artist, display_title, display_album, artwork_url
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (canonical_id, artist, title, album, artwork),
    )


def _snapshot(conn, provider: str, scope: str, payload, digest: str, captured_at: str):
    encoded = payload if isinstance(payload, str) else json.dumps(payload)
    conn.execute(
        """
        INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json, captured_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (provider, scope, digest, encoded, captured_at),
    )
    row = conn.execute(
        """
        SELECT id, snapshot_hash, captured_at FROM sync_snapshots
        WHERE provider = ? AND scope = ?
        """,
        (provider, scope),
    ).fetchone()
    return row["id"], row["snapshot_hash"], row["captured_at"]


def _snapshot_replace(conn, provider: str, scope: str, payload, digest: str, captured_at: str):
    conn.execute(
        """
        UPDATE sync_snapshots
        SET snapshot_hash = ?, snapshot_json = ?, captured_at = ?
        WHERE provider = ? AND scope = ?
        """,
        (digest, json.dumps(payload), captured_at, provider, scope),
    )
    row = conn.execute(
        """
        SELECT id, snapshot_hash, captured_at FROM sync_snapshots
        WHERE provider = ? AND scope = ?
        """,
        (provider, scope),
    ).fetchone()
    return row["id"], row["snapshot_hash"], row["captured_at"]


def _song(body: dict, canonical_id: str) -> dict:
    return next(song for song in body["songs"] if song["canonical_id"] == canonical_id)


def _fingerprint(client: TestClient):
    with client.app.state.db.connect() as conn:
        names = [
            row[0]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY 1
                """
            )
        ]
        counts = {}
        for name in names:
            quoted = name.replace('"', '""')
            counts[name] = conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
        blobs = [
            tuple(row)
            for row in conn.execute(
                """
                SELECT provider, scope, snapshot_hash, snapshot_json, captured_at
                FROM sync_snapshots ORDER BY provider, scope
                """
            )
        ]
    return counts, blobs
