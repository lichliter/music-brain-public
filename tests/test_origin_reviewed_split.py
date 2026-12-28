"""Reading the stored public and private copies after an Apple correction."""

import json

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot
from music_brain.matching.reviews import _manual_catalog_copy
from music_brain.playlist_sync.engine import provider_holds
from music_brain.playlist_sync.identity import Identity
from music_brain.routine.lookup import selected_canonical_ids
from music_brain.sync.live_plan import index_fresh_tracks
from tests.claim_rows import store_claims
from tests.origin_rows import (
    APPLE,
    IDS,
    NEW,
    _bind,
    _hold,
    _playlist,
    _redirect,
    _rows,
    _split_rows,
)


@pytest.fixture
def conn(tmp_path):
    with init_db(tmp_path / "synthetic.sqlite").connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('saved')")
        _bind(conn, "apple", source_type="catalog", isrc="USABC1234567")
        yield conn


def test_queue_only_survives_for_exact_unchanged_source(conn):
    source, scope = ("apple", "playlist:p")
    _bind(conn, "spotify")
    _playlist(conn, "p", [("apple", "spotify")])
    _write_snapshot(conn, "apple", "live:likes", [APPLE], utcnow())
    conn.execute("INSERT INTO likes(canonical_id) VALUES('saved')")
    conn.execute("INSERT INTO routine_observed_work VALUES('saved',?,?,?)",
                 (source, scope, utcnow()))
    queue = _rows(conn, "routine_observed_work")
    _hold(conn)
    _split_rows(conn)
    assert _rows(conn, "routine_observed_work") == queue
    assert selected_canonical_ids(conn) == []


@pytest.mark.parametrize("backup,title,number,blocked",
    [(False, "Song (Live)", 1, True), (True, "Song", 2, True), (False, "Song", 1, False)],
)
def test_former_apple_peer_veto_survives_playable_refresh(
    conn, backup, title, number, blocked,
):
    conn.execute("UPDATE track_provider_map SET raw_json=json_set(raw_json,'$.track_number',1)")
    _bind(conn, "spotify", title=title, track_number=number, canonical_id="saved",
          isrc="USABC1234567", media="audio", is_playable=True)
    if backup:
        _redirect(conn, "spotify")
    _hold(conn)
    _split_rows(conn, veto=blocked)
    fresh = RemoteTrack(
        provider="spotify", catalog_id=IDS["spotify"], artist="Singer", title=title,
        album="Album", duration_ms=180000, isrc="USABC1234567", explicit=False,
        raw_metadata=dict(media="audio", is_playable=True, track_number=number),
    )
    assert index_fresh_tracks(conn, {"spotify": {"likes": [fresh]}}, routine=True)[
        "spotify", IDS["spotify"]
    ] == NEW
    row, = _rows(conn, "track_provider_map", "provider='spotify'")
    raw = json.loads(row["raw_json"])
    assert raw["explicit"] is False and not raw.get("copy_conflict")
    assert raw.get("catalog_hold") == ("apple_origin_split_veto" if blocked else None)
    identity = Identity(conn)
    assert identity.owners["spotify", IDS["spotify"]] == NEW
    if backup:
        assert identity.fallback["sibling", "spotify"] == NEW
    assert _manual_catalog_copy(conn, raw, ("spotify", IDS["spotify"]), None) is not blocked


@pytest.mark.parametrize(
    "account,held",
    [("connected", False), ("expired", False), ("cooldown", True)],
)
def test_private_fallback_cannot_gain_authority_when_a_provider_recovers(
    conn, account, held,
):
    _bind(conn, "spotify", playable=False)
    _bind(conn, "ytm", source_type="upload")
    _redirect(conn)
    if held:
        assert _hold(conn)
        conn.execute("UPDATE review_queue SET status='resolved'")
    conn.execute("""
        UPDATE provider_accounts SET auth_status=?,catalog_cooldown_until=? WHERE provider='ytm'
    """, ("connected" if account == "cooldown" else account,
          "2999-01-01" if account == "cooldown" else None))
    assert provider_holds(conn)["ytm"] == "connector_not_included"
    if account == "connected":
        assert Identity(conn).target("ytm", ["sibling"]) == (IDS["ytm"], "saved")
    if not held:
        _hold(conn)
        _split_rows(conn)
    conn.execute("""
        UPDATE provider_accounts SET auth_status='connected',catalog_cooldown_until=NULL
        WHERE provider='ytm'
    """)
    assert provider_holds(conn)["ytm"] == "connector_not_included"
    target = Identity(conn).target("ytm", ["sibling"])
    assert target == (None if held else (IDS["ytm"], "saved"))


@pytest.fixture
def mixed(conn):
    _bind(conn, "spotify")
    _bind(conn, "ytm")
    conn.execute("INSERT INTO likes(canonical_id,updated_at) VALUES('saved','prior')")
    for scope in ("likes", "live:likes"):
        _write_snapshot(conn, "apple", scope, [APPLE], utcnow())
    store_claims(conn, "apple", "likes", [
        dict(APPLE, binding_canonical_id="saved", representation="exact")
    ])
    _playlist(conn, "ignored", [("apple",)], "ignored")
    return _playlist(conn, "paired", [("apple", "spotify", "ytm"), ("spotify", "ytm")])


def test_held_apple_origin_marks_only_the_file_and_blocks_all_outbound_paths(conn, mixed):
    tables = ["tracks", "likes", "playlist_items", "playlist_item_provider_map", "sync_snapshots",
              "like_fallback_claims", "recording_events", "track_provider_fallbacks"]
    before = {t: _rows(conn, t) for t in tables}
    public = _rows(conn, "track_provider_map", "provider != 'apple'")
    rid = _hold(conn)
    assert rid
    assert {t: _rows(conn, t) for t in tables} == before
    assert _rows(conn, "track_provider_map", "provider != 'apple'") == public
    (apple,) = _rows(conn, "track_provider_map", "provider = 'apple'")
    assert json.loads(apple["raw_json"])["apple_cloud_status"] == "Matched"
    assert json.loads(apple["raw_json"])["source_type"] == "upload"
    (review,) = _rows(conn, "review_queue")
    assert review["review_id"] == rid and review["reason"] == "binding_conflict"
    for dismissed in (False, True):
        if dismissed:
            conn.execute("UPDATE review_queue SET status='resolved'")
        identity = Identity(conn)
        assert all(identity.target(p, ["saved"]) is None for p in IDS)
