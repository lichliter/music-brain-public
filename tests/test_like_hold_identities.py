"""Held-song identities follow locally knowable planner inputs.

The list reads current provider bindings separately from stored public and live
Like checkpoints. A current alias or catalog claim stays a dispute even when
the fingerprint has one other owner. Checkpoint links and saved links do not.
The read does not invent a provider observation, persist derived aliases, or
move a Spotify save-time veto onto a recording the receipt no longer identifies.
"""

import json

from fastapi.testclient import TestClient

from music_brain.ingest.snapshots import like_write_aliases, match_like_catalogs, provider_maps
from music_brain.models import LikeHoldsOut
from music_brain.sync.snapshots import _like_payload

_SHARED = "shared-spot"
_HANDLE = "set-held"


def test_derived_identities_match_planner_and_do_not_write(client: TestClient) -> None:
    _seed_identities(client)
    before = _fingerprint(client)

    response = client.get("/api/likes/holds")
    assert response.status_code == 200
    body = response.json()
    LikeHoldsOut.model_validate(body)
    assert body["warnings"] == []
    assert _fingerprint(client) == before
    with client.app.state.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_like_aliases").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM pending_like_catalogs").fetchone()[0] == 0
        planner_pairs, planner_unresolved = _planner_local_pairs(conn)

    expected = {
        ("spot-a", "spot-c"),
        ("spot-a", "spot-d"),
        ("spot-a", "spot-saved"),
        ("spot-b", "spot-a"),
        ("spot-b", "spot-c"),
        ("spot-b", "spot-d"),
        ("ytm-requested", "ytm-live-owner"),
    }
    assert _requested_pairs(body) == expected == planner_pairs
    assert planner_unresolved == {"ytm-requested"}
    assert {song["canonical_id"] for song in body["songs"]} == {
        "spot-a",
        "spot-b",
        "spot-c",
        "spot-d",
        "spot-saved",
        "ytm-requested",
        "ytm-live-owner",
    }
    for absent in ("apple-decoy", "ytm-bystander", "spot-noise", "fresh-get-only"):
        assert absent not in json.dumps(body)

    spot_a = _song(body, "spot-a")
    spot_b = _song(body, "spot-b")
    assert _requested(spot_a)["aliases"] == [
        {
            "canonical_id": cid, "artist": artist, "title": title,
            "in_library": True, "source_type": "catalog",
        }
        for cid, artist, title in (
            ("spot-c", "Cee", "Third"),
            ("spot-d", "Dee", "Public"),
            ("spot-saved", "Ess", "Stored"),
        )
    ]
    assert [alias["canonical_id"] for alias in _requested(spot_b)["aliases"]] == [
        "spot-a",
        "spot-c",
        "spot-d",
    ]
    assert _alias_targets(spot_a) == {"spot-b"}
    assert _requested(spot_b)["unresolved_catalog"] is False
    assert spot_b["identity_uncertain"] is True
    _assert_competing(_requested(spot_a))
    _assert_competing(_requested(spot_b))
    assert "membership can differ" not in _requested(spot_b)["guidance"]

    third = _song(body, "spot-c")
    assert third["identity_uncertain"] is True
    assert _alias_targets(third) == {"spot-a", "spot-b"}
    assert all(hold["unresolved_catalog"] is False for hold in third["holds"])
    assert all(_is_competing(hold) for hold in third["holds"])
    public = _song(body, "spot-d")
    assert _alias_targets(public) == {"spot-a", "spot-b"}
    assert all(_is_competing(hold) for hold in public["holds"])
    stored = _song(body, "spot-saved")
    assert all(_is_competing(hold) for hold in stored["holds"])

    ytm = _song(body, "ytm-requested")
    requested = _requested(ytm)
    assert requested["provider"] == "ytm"
    assert requested["catalog_id"] == "ytm-old"
    assert requested["library_item_id"] == _HANDLE
    assert requested["unresolved_catalog"] is True
    assert requested["identity_uncertain"] is True
    assert "Agreement alone cannot clear this group." in requested["guidance"]
    assert "Resolve the identities first." in requested["guidance"]
    assert "exactly one local owner" in requested["guidance"]
    assert "different membership" in requested["guidance"]
    assert "write-enabled sync" in requested["guidance"]
    assert "complete fresh reads" in requested["guidance"]
    assert "before they release together" in requested["guidance"]
    assert "competing binding" not in requested["reason"]
    assert "competing binding" not in requested["guidance"]
    assert "retry" not in requested["guidance"].casefold()
    assert [alias["canonical_id"] for alias in requested["aliases"]] == ["ytm-live-owner"]
    owner = _song(body, "ytm-live-owner")
    assert owner["identity_uncertain"] is True
    linked = owner["holds"][0]
    assert linked["role"] == "alias"
    assert linked["requested_canonical_id"] == "ytm-requested"
    assert linked["unresolved_catalog"] is True
    assert linked["library_item_id"] == _HANDLE
    assert "Agreement alone cannot clear this group." in linked["guidance"]
    assert "competing binding" not in linked["reason"]
    assert "competing binding" not in linked["guidance"]
    assert "membership can differ" in linked["guidance"]
    assert "different membership" in linked["guidance"]
    assert "read-only preview does not release the hold" in linked["guidance"]
    for song in body["songs"]:
        for hold in song["holds"]:
            if hold["kind"] != "uncertain_write":
                continue
            original = (
                song["canonical_id"]
                if hold["role"] == "requested"
                else hold["requested_canonical_id"]
            )
            assert hold["unresolved_catalog"] is (original in planner_unresolved)
            assert hold["identity_uncertain"] is True


def test_current_bindings_block_release_and_checkpoint_links_do_not(
    client: TestClient,
) -> None:
    """Current overlap and a uniquely resolved handle stay disputed.

    A held write linked only through a saved alias inherits that block. A
    checkpoint link with no current binding can still clear by group agreement.
    """
    _seed_binding_split(client)
    before = _fingerprint(client)

    response = client.get("/api/likes/holds")
    assert response.status_code == 200
    body = response.json()
    LikeHoldsOut.model_validate(body)
    assert body["warnings"] == []
    assert _fingerprint(client) == before
    with client.app.state.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_like_aliases").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM pending_like_catalogs").fetchone()[0] == 0
        maps = provider_maps(conn)
        handle_attempts = [
            row
            for row in conn.execute("SELECT * FROM pending_like_writes")
            if row["canonical_id"] == "hand-req"
        ]
        handle_ids = [
            (provider, cid, row["catalog_id"], row["library_item_id"])
            for (provider, cid), row in maps.items()
            if provider == "ytm"
        ]
        aliases, claims = like_write_aliases(handle_attempts, handle_ids)
        bound, unresolved = match_like_catalogs(claims, maps)
    assert aliases == {("hand-req", "hand-owner")}
    assert unresolved == set()
    assert bound == {("hand-req", "hand-owner")}

    overlap = _requested(_song(body, "ov-req"))
    assert overlap["unresolved_catalog"] is False
    assert [alias["canonical_id"] for alias in overlap["aliases"]] == ["ov-member", "ov-rival"]
    _assert_competing(overlap)
    rival = _song(body, "ov-rival")["holds"][0]
    assert rival["role"] == "alias"
    assert rival["unresolved_catalog"] is False
    _assert_competing(rival)
    assert "membership can differ" in rival["guidance"]

    member = _song(body, "ov-member")
    member_request = _requested(member)
    assert member_request["unresolved_catalog"] is False
    assert member_request["aliases"] == []
    _assert_competing(member_request)
    member_link = next(hold for hold in member["holds"] if hold["role"] == "alias")
    assert member_link["requested_canonical_id"] == "ov-req"
    _assert_competing(member_link)

    handle = _requested(_song(body, "hand-req"))
    assert handle["unresolved_catalog"] is False
    assert [alias["canonical_id"] for alias in handle["aliases"]] == ["hand-owner"]
    _assert_competing(handle)
    assert "exactly one local owner" not in handle["guidance"]
    owner = _song(body, "hand-owner")["holds"][0]
    assert owner["role"] == "alias"
    assert owner["unresolved_catalog"] is False
    _assert_competing(owner)

    history = _requested(_song(body, "hist-req"))
    assert history["unresolved_catalog"] is False
    assert [alias["canonical_id"] for alias in history["aliases"]] == ["hist-old", "hist-saved"]
    _assert_checkpoint_agreement(history)
    for canonical_id in ("hist-old", "hist-saved"):
        linked = _song(body, canonical_id)["holds"][0]
        assert linked["role"] == "alias"
        assert linked["unresolved_catalog"] is False
        _assert_checkpoint_agreement(linked)
        assert "membership can differ" in linked["guidance"]

    present = {song["canonical_id"] for song in body["songs"]}
    assert present == {
        "ov-req",
        "ov-rival",
        "ov-member",
        "hand-req",
        "hand-owner",
        "hist-req",
        "hist-old",
        "hist-saved",
    }


def test_rebound_spotify_vetoes_stay_off_both_recordings(client: TestClient) -> None:
    _seed_vetoes(client)
    before = _fingerprint(client)

    response = client.get("/api/likes/holds")
    assert response.status_code == 200
    body = response.json()
    LikeHoldsOut.model_validate(body)
    assert body["warnings"] == []
    assert _fingerprint(client) == before
    assert [song["canonical_id"] for song in body["songs"]] == [
        "veto-ambig",
        "veto-both",
        "veto-dup",
        "veto-kept",
        "veto-open",
        "veto-plain",
        "veto-split",
        "veto-unbound",
        "veto-unreadable",
    ]
    raw = json.dumps(body)
    for absent in (
        "veto-old",
        "veto-new",
        "veto-prov",
        "veto-prov-new",
        "veto-split-other",
        "veto-ambig-other",
        "veto-absent",
        "2026-04-04",
        "2026-09-09",
        "2026-11-11",
        "2026-12-12",
        "2099-01-01",
    ):
        assert absent not in raw

    kept = _song(body, "veto-kept")["holds"][0]
    assert kept["persistence"] == "live"
    assert kept["saved_at"] == "2026-03-03T03:03:03Z"
    assert kept["save_time_unreadable"] is False

    both = _song(body, "veto-both")["holds"][0]
    assert both["persistence"] == "provisional_and_live"
    assert both["saved_at"] == "2026-02-02T00:00:00Z"

    duplicate = _song(body, "veto-dup")["holds"][0]
    assert duplicate["saved_at"] == "2026-08-08T08:08:08Z"
    assert duplicate["save_time_unreadable"] is False

    split = _song(body, "veto-split")["holds"][0]
    assert split["persistence"] == "live"
    assert split["saved_at"] == "2026-02-02T02:02:02Z"

    assert _song(body, "veto-ambig")["holds"][0]["saved_at"] == "2026-04-01T00:00:00Z"
    assert _song(body, "veto-unbound")["holds"][0]["saved_at"] == "2026-04-02T00:00:00Z"
    assert _song(body, "veto-plain")["holds"][0]["persistence"] == "live"

    opened = _song(body, "veto-open")["holds"][0]
    assert opened["persistence"] == "provisional"
    assert opened["saved_at"] == "2026-01-02T03:03:03Z"

    unreadable = _song(body, "veto-unreadable")["holds"][0]
    assert unreadable["saved_at"] is None
    assert unreadable["save_time_unreadable"] is True
    assert body["counts"]["spotify_save_veto"] == 9
    assert body["counts"]["uncertain_write"] == 0


def _assert_competing(hold: dict) -> None:
    assert _is_competing(hold)
    guidance = hold["guidance"]
    assert "one group" in guidance or hold["aliases"] == []
    if hold["aliases"]:
        assert "different membership" in guidance
    assert "membership can differ" not in guidance or hold["role"] == "alias"
    assert "retry" not in guidance.casefold()
    assert "sqlite" not in guidance.casefold()
    assert "delete from" not in guidance.casefold()
    assert "update " not in guidance.casefold()


def _is_competing(hold: dict) -> bool:
    guidance = hold["guidance"]
    return (
        "A present competing binding must be addressed first." in hold["reason"]
        and "A present competing binding must be addressed first." in guidance
        and "Mere membership agreement cannot clear this group." in guidance
        and "does not predict whether a later sync will release the group" in guidance
        and "before they release together" not in guidance
        and "read-only preview does not release the hold" in guidance
    )


def _assert_checkpoint_agreement(hold: dict) -> None:
    guidance = hold["guidance"]
    assert "competing binding" not in hold["reason"]
    assert "competing binding" not in guidance
    assert "Agreement alone cannot" not in guidance
    assert "before they release together" in guidance
    assert "write-enabled sync" in guidance
    assert "complete fresh reads" in guidance
    assert "one group" in guidance
    assert "different membership" in guidance
    assert "retry" not in guidance.casefold()


def _seed_binding_split(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        for cid, artist, title in (
            ("ov-req", "Ova", "Overlap"),
            ("ov-rival", "Riv", "Rival"),
            ("ov-member", "Mem", "Member"),
            ("hand-req", "Han", "Handle"),
            ("hand-owner", "Own", "Owner"),
            ("hist-req", "His", "History"),
            ("hist-old", "Old", "Checkpoint"),
            ("hist-saved", "Sav", "Stored"),
        ):
            _track(conn, cid, artist, title)
        conn.executemany(
            """
            INSERT INTO track_provider_map
                (canonical_id, provider, catalog_id, library_item_id)
            VALUES (?, ?, ?, ?)
            """,
            (
                ("ov-rival", "spotify", "overlap-cat", None),
                ("hand-owner", "ytm", "ytm-unique", "shared-handle"),
                ("hist-req", "spotify", "hist-cat", None),
            ),
        )
        conn.executemany(
            """
            INSERT INTO pending_like_writes (
                canonical_id, provider, scope, action, catalog_id, library_item_id, run_id
            ) VALUES (?, ?, 'likes', 'add', ?, ?, ?)
            """,
            (
                ("ov-req", "spotify", "overlap-cat", None, "run-overlap"),
                ("ov-member", "spotify", "member-cat", None, "run-member"),
                ("hand-req", "ytm", "ytm-old", "shared-handle", "run-handle"),
                ("hist-req", "spotify", "hist-cat", None, "run-history"),
            ),
        )
        conn.executemany(
            """
            INSERT INTO pending_like_aliases (canonical_id, alias_id)
            VALUES (?, ?)
            """,
            (("ov-req", "ov-member"), ("hist-req", "hist-saved")),
        )
        _snapshot(
            conn,
            "spotify",
            "live:likes",
            [
                {"canonical_id": "hist-old", "catalog_id": "hist-cat"},
                {"canonical_id": "spot-noise", "catalog_id": "unrelated-cat"},
                "not-a-row",
            ],
            "live-history",
            "2026-03-03T00:00:00Z",
        )


def _seed_identities(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        for cid, artist, title in (
            ("spot-a", "Aaa", "First"),
            ("spot-b", "Bee", "Second"),
            ("spot-c", "Cee", "Third"),
            ("spot-d", "Dee", "Public"),
            ("spot-saved", "Ess", "Stored"),
            ("ytm-requested", "Why", "Requested"),
            ("ytm-live-owner", "Zed", "Handle"),
            ("ytm-bystander", "Yon", "Other"),
            ("apple-decoy", "Ann", "Decoy"),
        ):
            _track(conn, cid, artist, title)
        conn.execute(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id)
            VALUES ('spot-c', 'spotify', ?)
            """,
            (_SHARED,),
        )
        conn.executemany(
            """
            INSERT INTO pending_like_writes (
                canonical_id, provider, scope, action, catalog_id, library_item_id, run_id
            ) VALUES (?, ?, 'likes', 'add', ?, ?, 'run-identity')
            """,
            (
                ("spot-a", "spotify", _SHARED, None),
                ("spot-b", "spotify", _SHARED, None),
                ("ytm-requested", "ytm", "ytm-old", _HANDLE),
            ),
        )
        conn.execute(
            """
            INSERT INTO pending_like_aliases (canonical_id, alias_id)
            VALUES ('spot-a', 'spot-saved')
            """
        )
        _snapshot(
            conn,
            "spotify",
            "live:likes",
            [
                {"canonical_id": "spot-a", "catalog_id": _SHARED},
                {"canonical_id": "spot-noise", "catalog_id": "unrelated-cat"},
                "not-a-row",
            ],
            "live-spot",
            "2026-02-02T00:00:00Z",
        )
        _snapshot(
            conn,
            "spotify",
            "likes",
            [{"canonical_id": "spot-d", "catalog_id": _SHARED}],
            "public-spot",
            "2026-01-01T00:00:00Z",
        )
        conn.execute(
            """
            UPDATE sync_snapshots SET latest_read_complete = 0
            WHERE provider = 'spotify' AND scope = 'likes'
            """
        )
        _snapshot(
            conn,
            "ytm",
            "live:likes",
            [
                {
                    "canonical_id": "ytm-live-owner",
                    "catalog_id": "ytm-new",
                    "library_item_id": _HANDLE,
                },
                {
                    "canonical_id": "ytm-bystander",
                    "catalog_id": "ytm-other",
                    "library_item_id": "set-other",
                },
            ],
            "live-ytm",
            "2026-02-02T00:00:00Z",
        )
        _snapshot(
            conn,
            "apple",
            "live:apple_library",
            [
                {
                    "canonical_id": "apple-decoy",
                    "catalog_id": "apple-cat",
                    "library_item_id": _HANDLE,
                }
            ],
            "live-apple",
            "2026-02-02T00:00:00Z",
        )


def _seed_vetoes(client: TestClient) -> None:
    with client.app.state.db.transaction() as conn:
        titles = (
            "veto-old",
            "veto-new",
            "veto-kept",
            "veto-both",
            "veto-dup",
            "veto-split",
            "veto-split-other",
            "veto-ambig",
            "veto-ambig-other",
            "veto-unbound",
            "veto-prov",
            "veto-prov-new",
            "veto-open",
            "veto-plain",
            "veto-unreadable",
            "veto-absent",
        )
        for cid in titles:
            _track(conn, cid, cid, cid)
        conn.executemany(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id)
            VALUES (?, 'spotify', ?)
            """,
            (
                ("veto-new", "cat-s"),
                ("veto-kept", "cat-kept"),
                ("veto-both", "cat-both"),
                ("veto-dup", "cat-dup"),
                ("veto-split", "cat-split-self"),
                ("veto-split-other", "cat-split-other"),
                ("veto-ambig", "cat-ambig"),
                ("veto-ambig-other", "cat-ambig"),
                ("veto-prov-new", "cat-prov"),
            ),
        )
        live_rows = [
            {
                "canonical_id": "veto-old",
                "catalog_id": "cat-s",
                "spotify_unlike_veto": True,
                "added_at": "2026-04-04T04:04:04Z",
            },
            {
                "canonical_id": "veto-kept",
                "catalog_id": "cat-kept",
                "spotify_unlike_veto": True,
                "added_at": "2026-03-03T03:03:03Z",
            },
            {
                "canonical_id": "veto-both",
                "catalog_id": "cat-both",
                "spotify_unlike_veto": True,
                "added_at": "2026-01-01T00:00:00Z",
            },
            {
                "canonical_id": "veto-dup",
                "catalog_id": "cat-dup",
                "spotify_unlike_veto": True,
                "added_at": "2026-01-01T00:00:00Z",
            },
            {
                "canonical_id": "veto-dup",
                "catalog_id": "cat-dup",
                "spotify_unlike_veto": True,
                "added_at": "not-a-time",
            },
            {
                "canonical_id": "veto-dup",
                "catalog_id": "cat-dup",
                "spotify_unlike_veto": True,
                "added_at": "2026-08-08T08:08:08Z",
            },
            {
                "canonical_id": "veto-split",
                "catalog_id": "cat-split-self",
                "spotify_unlike_veto": True,
                "added_at": "2026-02-02T02:02:02Z",
            },
            {
                "canonical_id": "veto-split",
                "catalog_id": "cat-split-other",
                "spotify_unlike_veto": True,
                "added_at": "2026-09-09T09:09:09Z",
            },
            {
                "canonical_id": "veto-ambig",
                "catalog_id": "cat-ambig",
                "spotify_unlike_veto": True,
                "added_at": "2026-04-01T00:00:00Z",
            },
            {
                "canonical_id": "veto-unbound",
                "catalog_id": "cat-unbound",
                "spotify_unlike_veto": True,
                "added_at": "2026-04-02T00:00:00Z",
            },
            {
                "canonical_id": "veto-prov",
                "catalog_id": "cat-prov",
                "added_at": "2026-05-05T05:05:05Z",
            },
            {"canonical_id": "veto-open", "spotify_unlike_veto": False},
            {
                "canonical_id": "veto-plain",
                "spotify_unlike_veto": True,
                "added_at": "2026-06-06T06:06:06Z",
            },
            {
                "canonical_id": "veto-unreadable",
                "spotify_unlike_veto": True,
                "added_at": "yesterday",
            },
            {"canonical_id": "veto-unreadable", "spotify_unlike_veto": True, "added_at": "today"},
            "not-a-row",
        ]
        live_id, live_hash, captured = _snapshot(
            conn, "spotify", "live:likes", live_rows, "live-hash", "2026-05-05T00:00:00Z"
        )
        _snapshot(
            conn,
            "spotify",
            "veto:likes",
            {
                "checkpoint": [live_id, live_hash, captured],
                "saves": {
                    "veto-old": "2026-11-11T11:11:11Z",
                    "veto-both": "2026-02-02T00:00:00Z",
                    "veto-prov": "2026-12-12T12:12:12Z",
                    "veto-open": "2026-01-02T03:03:03Z",
                    "veto-absent": "2099-01-01T00:00:00Z",
                },
                "absent": ["veto-absent"],
            },
            "veto-hash",
            "2026-05-05T00:00:01Z",
        )


def _planner_local_pairs(conn) -> tuple[set[tuple[str, str]], set[str]]:
    """Planner alias inputs that are already stored. No current provider read."""
    attempts = list(conn.execute("SELECT * FROM pending_like_writes"))
    maps = provider_maps(conn)
    providers = {row["provider"] for row in attempts}
    identities = [
        (provider, cid, row["catalog_id"], row["library_item_id"])
        for (provider, cid), row in maps.items()
        if provider in providers
    ]
    scopes = {(row["provider"], row["scope"]) for row in attempts}
    for provider, name in scopes:
        for prefix in ("live:", ""):
            for raw in _like_payload(conn, provider, prefix + name) or ():
                if isinstance(raw, dict):
                    identities.append(
                        (
                            provider,
                            raw.get("canonical_id"),
                            raw.get("catalog_id"),
                            raw.get("library_item_id"),
                        )
                    )
    aliases, hashes = like_write_aliases(attempts, identities)
    saved_hashes = [
        (row["canonical_id"], row["catalog_hash"])
        for row in conn.execute("SELECT canonical_id, catalog_hash FROM pending_like_catalogs")
    ]
    bound, unresolved = match_like_catalogs([*saved_hashes, *hashes], maps)
    stored = {
        (row["canonical_id"], row["alias_id"])
        for row in conn.execute("SELECT canonical_id, alias_id FROM pending_like_aliases")
    }
    pairs = {
        (original, alias)
        for original, alias in aliases | bound | stored
        if isinstance(original, str)
        and isinstance(alias, str)
        and alias
        and alias != original
        and original in {row["canonical_id"] for row in attempts}
    }
    return pairs, {cid for cid in unresolved if isinstance(cid, str)}


def _requested_pairs(body: dict) -> set[tuple[str, str]]:
    pairs = set()
    for song in body["songs"]:
        for hold in song["holds"]:
            if hold["kind"] == "uncertain_write" and hold["role"] == "requested":
                pairs.update(
                    (song["canonical_id"], alias["canonical_id"]) for alias in hold["aliases"]
                )
    return pairs


def _requested(song: dict) -> dict:
    return next(hold for hold in song["holds"] if hold["role"] == "requested")


def _alias_targets(song: dict) -> set[str]:
    return {
        hold["requested_canonical_id"]
        for hold in song["holds"]
        if hold["kind"] == "uncertain_write" and hold["role"] == "alias"
    }


def _song(body: dict, canonical_id: str) -> dict:
    return next(song for song in body["songs"] if song["canonical_id"] == canonical_id)


def _track(conn, canonical_id: str, artist: str, title: str) -> None:
    conn.execute(
        """
        INSERT INTO tracks (canonical_id, display_artist, display_title, display_album)
        VALUES (?, ?, ?, '')
        """,
        (canonical_id, artist, title),
    )


def _snapshot(conn, provider: str, scope: str, payload, digest: str, captured_at: str):
    conn.execute(
        """
        INSERT INTO sync_snapshots (provider, scope, snapshot_hash, snapshot_json, captured_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (provider, scope, digest, json.dumps(payload), captured_at),
    )
    row = conn.execute(
        """
        SELECT id, snapshot_hash, captured_at FROM sync_snapshots
        WHERE provider = ? AND scope = ?
        """,
        (provider, scope),
    ).fetchone()
    return row["id"], row["snapshot_hash"], row["captured_at"]


def _fingerprint(client: TestClient):
    orders = {
        "pending_like_writes": "canonical_id",
        "pending_like_aliases": "canonical_id, alias_id",
        "pending_like_catalogs": "canonical_id, catalog_hash",
        "sync_snapshots": "provider, scope, id",
        "track_provider_map": "id",
        "tracks": "canonical_id",
        "likes": "canonical_id",
        "routine_like_conflicts": "canonical_id",
    }
    with client.app.state.db.connect() as conn:
        found = {}
        for table, order in orders.items():
            quoted = table.replace('"', '""')
            found[table] = [
                tuple(row) for row in conn.execute(f'SELECT * FROM "{quoted}" ORDER BY {order}')
            ]
    return found
