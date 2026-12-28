"""Synthetic, local Spotify-only confirmations against the migrated schema."""

import sqlite3
from dataclasses import FrozenInstanceError, asdict

import pytest

from music_brain.db import init_db
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _encode_snapshot, _write_snapshot
from music_brain.sync.positive_likes import PositiveLikesError, Receipt, apply, plan

OLD = "2026-01-01T00:00:00Z"
SAVED = "2026-02-01T00:00:00Z"
NOW = "2026-02-01T01:00:00Z"
FIRST, SECOND, EXISTING, GAIN = (s * 22 for s in "abcd")
HISTORY = [
    {"canonical_id": "old", "catalog_id": FIRST, "like_receipt_unverified": True},
    {"canonical_id": "old", "catalog_id": FIRST, "catalog_hold": "regional"},
    {"canonical_id": "split", "catalog_id": SECOND, "representation": "exact",
     "binding_canonical_id": "split", "group_id": "g", "group_revision": 1},
    {"canonical_id": "other", "catalog_id": SECOND, "representation": "recording_fallback",
     "binding_canonical_id": "split", "group_id": "g", "group_revision": 1},
]


def track(catalog):
    return RemoteTrack(
        provider="spotify", catalog_id=catalog, added_at=SAVED,
        artist="Artist", title=f"Song {catalog[0]}", album="Album", duration_ms=150_000,
        raw_metadata={"id": catalog, "media": "audio", "is_playable": True},
    )


@pytest.fixture
def batch():
    return dict(
        observations=[track(GAIN), track(SECOND), track(EXISTING), track(FIRST)],
        approved={EXISTING: "liked", GAIN: "new"}, incoming={"new"},
    )


@pytest.fixture
def db(tmp_path):
    database = init_db(tmp_path / "library.db")
    with database.transaction(immediate=True) as conn:
        for cid, catalog in (("old", FIRST), ("split", SECOND), ("liked", EXISTING), ("new", GAIN)):
            conn.execute("INSERT INTO tracks(canonical_id) VALUES (?)", (cid,))
            conn.execute(
                """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
                   VALUES (?,'spotify',?,?)""",
                (cid, catalog, track(catalog).model_dump_json()),
            )
        conn.execute("INSERT INTO tracks(canonical_id) VALUES ('other')")
        conn.execute("INSERT INTO likes VALUES ('liked',1,?,?,NULL)", (OLD, OLD))
        for name in ("likes", "live:likes"):
            _write_snapshot(conn, "spotify", name, HISTORY, OLD)
        _write_snapshot(conn, "apple", "live:likes", [], OLD)
        conn.execute("INSERT INTO split_guards VALUES ('spotify','split')")
        conn.execute("INSERT INTO split_guards VALUES ('spotify','other')")
        conn.execute("""INSERT INTO split_checkpoints
            SELECT m.id,s.id FROM track_provider_map m, sync_snapshots s
            WHERE m.canonical_id='split' AND s.provider='spotify' AND s.scope='live:likes'""")
        conn.execute("""INSERT INTO contradicted_like_receipts
            SELECT id,'old',1 FROM sync_snapshots WHERE scope='live:likes'""")
        conn.execute("""INSERT INTO routine_like_absences
            SELECT id,'old' FROM sync_snapshots""")
        conn.execute("""INSERT INTO routine_like_conflicts
            SELECT 'old',id FROM sync_snapshots WHERE provider='spotify' AND scope='live:likes'""")
    return database


@pytest.fixture
def conn(db):
    with db.transaction(immediate=True) as connection:
        yield connection


def state(conn):
    return {
        table: list(map(tuple, conn.execute(f"SELECT * FROM {table} ORDER BY 1,2")))
        for table in (
            "likes", "sync_snapshots", "contradicted_like_receipts", "routine_like_absences",
            "routine_like_conflicts", "split_checkpoints", "review_queue", "track_provider_map",
            "recording_events", "like_fallback_claims",
        )
    }


def test_only_exact_delta_preserving_history_coverage_and_guards(conn, batch):
    before = state(conn)
    changes = conn.total_changes
    expected = plan(conn, **batch)
    assert expected.receipts == (Receipt("new", GAIN, SAVED), Receipt("liked", EXISTING, SAVED))
    assert expected.incoming == ("new",)
    with pytest.raises(FrozenInstanceError):
        expected.receipts[0].added_at = NOW
    assert plan(conn, **batch) == expected
    assert conn.total_changes == changes

    assert apply(conn, **batch, expected=expected, now=NOW) == expected
    assert conn.in_transaction
    before["likes"].append(("new", 1, None, NOW, None))
    digest, encoded = _encode_snapshot(HISTORY + [asdict(r) for r in expected.receipts])
    for index, row in enumerate(before["sync_snapshots"]):
        if row[1] == "spotify":
            before["sync_snapshots"][index] = (*row[:3], digest, encoded, *row[5:])
    assert state(conn) == before

    changes = conn.total_changes
    again = plan(conn, **batch)
    assert not again.receipts and not again.incoming
    assert apply(conn, **batch, expected=again, now=NOW) == again
    assert conn.total_changes == changes


def test_receipt_only_never_updates_local_provenance(conn, batch):
    conn.execute("INSERT INTO likes VALUES ('new',1,?,?,NULL)", (OLD, OLD))
    batch["incoming"] = ()
    before = state(conn)
    expected = plan(conn, **batch)
    assert expected.receipts and not expected.incoming
    apply(conn, **batch, expected=expected, now=NOW)
    assert state(conn)["likes"] == before["likes"]


def test_existing_like_keeps_independent_apple_dispute_and_opaque_history(conn, batch):
    conn.execute("""INSERT INTO contradicted_like_receipts
        SELECT id,'liked',0 FROM sync_snapshots WHERE provider='apple' AND scope='live:likes'""")
    batch["observations"][-1] = RemoteTrack(
        provider="spotify", catalog_id=FIRST, raw_metadata={"is_playable": False}
    )
    before = state(conn)
    expected = plan(conn, **batch)
    assert expected.incoming == ("new",)
    apply(conn, **batch, expected=expected, now=NOW)
    after = state(conn)
    assert after["contradicted_like_receipts"] == before["contradicted_like_receipts"]
    assert after["likes"][0] == before["likes"][0]
    assert after["sync_snapshots"][-1] == before["sync_snapshots"][-1]
    assert not plan(conn, **batch).receipts


def test_apple_exception_never_exempts_other_markers(conn, batch):
    provider, scope, cid, absent = ("apple", "live:likes", "liked", 1)
    if (provider, scope) not in (("spotify", "live:likes"), ("apple", "live:likes")):
        _write_snapshot(conn, provider, scope, [], OLD)
    conn.execute("""INSERT INTO contradicted_like_receipts
        SELECT id,?,? FROM sync_snapshots WHERE provider=? AND scope=?""",
        (cid, absent, provider, scope),
    )
    with pytest.raises(PositiveLikesError, match="unresolved hold"):
        plan(conn, **batch)


def test_apple_dispute_cannot_mask_a_second_hold(conn, batch):
    conn.execute("""INSERT INTO contradicted_like_receipts
        SELECT id,'liked',0 FROM sync_snapshots WHERE provider='apple'""")
    conn.execute("INSERT INTO routine_like_conflicts VALUES ('liked',NULL)")
    with pytest.raises(PositiveLikesError, match="unresolved hold"):
        plan(conn, **batch)


@pytest.mark.parametrize("catalog,owner", [(GAIN, "old"), (FIRST, "liked")])
def test_resolution_on_another_source_can_reserve_spotify(conn, batch, catalog, owner):
    expected = plan(conn, **batch)
    conn.execute(
        """INSERT INTO shared_like_resolutions VALUES
           ('apple','likes','123','["old","other"]','unlike_all',NULL,'old',?,
            'spotify','likes',json_object('catalog_id',?,'binding_canonical_id',?))""",
        (OLD, catalog, owner),
    )
    before = state(conn)
    with pytest.raises(PositiveLikesError, match="Spotify resolution"):
        apply(conn, **batch, expected=expected, now=NOW)
    assert state(conn) == before


@pytest.mark.parametrize(
    "change",
    [
        {"raw_metadata": {"verified": False}},
        {"raw_metadata": {"is_playable": 1}},
        {"album": "Album (Deluxe)"},
    ],
)
def test_confirmation_rejects_invalid_or_contradictory_observation(conn, batch, change):
    batch["observations"][0] = track(GAIN).model_copy(update=change)
    with pytest.raises(PositiveLikesError, match="contradictory Spotify save evidence"):
        plan(conn, **batch)


def test_nested_owner_conflict(conn, batch):
    batch["observations"][0].raw_metadata["attributes"] = {"canonical_id": "other"}
    with pytest.raises(PositiveLikesError):
        plan(conn, **batch)


@pytest.mark.parametrize(
    "change", ["missing-old", "duplicate-new", "cross-relink", "private", "bad-time", "wrong-gain"]
)
def test_reject_non_exact_read_or_approval(conn, batch, change):
    rows = batch["observations"]
    target = rows[0]
    if change == "missing-old":
        rows.pop()
    elif change == "duplicate-new":
        rows.append(target)
    elif change == "cross-relink":
        rows[-1].raw_metadata["linked_from_id"] = GAIN
    elif change == "private":
        target.raw_metadata["source_type"] = "upload"
    elif change == "bad-time":
        target.added_at = "yesterday"
    elif change == "wrong-gain":
        batch["incoming"] = {"liked"}
    else:
        batch["incoming"] = set()
    with pytest.raises(PositiveLikesError):
        plan(conn, **batch)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM track_provider_map WHERE canonical_id='new'",
        (
            "UPDATE track_provider_map SET "
            'raw_json=\'{"is_local":true,"is_local":false}\'\n       WHERE '
            "canonical_id='new'"
        ),
        "INSERT INTO likes(canonical_id,is_liked) VALUES ('new',0)",
        "INSERT INTO routine_like_absences SELECT id,'new' FROM sync_snapshots",
        "DELETE FROM sync_snapshots WHERE scope='likes'",
    ],
)
def test_reject_unsupported_checkpoint_or_held_target(conn, batch, sql):
    conn.execute(sql, {"catalog": GAIN})
    before = state(conn)
    with pytest.raises(PositiveLikesError):
        plan(conn, **batch)
    assert state(conn) == before


@pytest.mark.parametrize("case", ['veto', 'partial'])
def test_no_replacement_or_promotion_of_existing_receipts(conn, batch, case):
    if case == "veto":
        _write_snapshot(conn, "spotify", "veto:likes", {"saves": {"old": SAVED}}, NOW)
    else:
        rows = []
        if case == "partial":
            rows = [*HISTORY, asdict(Receipt("new", GAIN, SAVED))]
        for scope in ("likes", "live:likes"):
            _write_snapshot(conn, "spotify", scope, rows, OLD)
    before = state(conn)
    with pytest.raises(PositiveLikesError):
        plan(conn, **batch)
    assert state(conn) == before


@pytest.mark.parametrize("change", ['binding', 'read'])
def test_stale_plan(conn, batch, change):
    expected = plan(conn, **batch)
    if change == "binding":
        conn.execute("UPDATE track_provider_map SET updated_at=? WHERE canonical_id='new'", (NOW,))
    else:
        batch["observations"][0].added_at = NOW
    before = state(conn)
    with pytest.raises(PositiveLikesError, match="plan changed"):
        apply(conn, **batch, expected=expected, now=NOW)
    assert state(conn) == before


@pytest.mark.parametrize("failure", ['write', 'ignored-checkpoint'])
def test_savepoint_rolls_back_every_partial_change(conn, batch, failure):
    conn.execute("INSERT INTO tracks(canonical_id) VALUES ('caller')")
    error = PositiveLikesError
    if failure == "write":
        conn.execute("""CREATE TEMP TRIGGER stop_write BEFORE UPDATE ON sync_snapshots
            WHEN OLD.scope='live:likes' BEGIN SELECT RAISE(ABORT,'stop'); END""")
        error = sqlite3.IntegrityError
    elif failure == "ignored-checkpoint":
        conn.execute("""CREATE TEMP TRIGGER stop_checkpoint BEFORE UPDATE ON sync_snapshots
            BEGIN SELECT RAISE(IGNORE); END""")
    else:
        conn.execute("""CREATE TEMP TRIGGER stop_restore BEFORE INSERT ON routine_like_absences
            BEGIN SELECT RAISE(IGNORE); END""")
    before = state(conn)
    with pytest.raises(error):
        apply(conn, **batch, expected=plan(conn, **batch), now=NOW)
    assert conn.in_transaction
    assert conn.execute("SELECT 1 FROM tracks WHERE canonical_id='caller'").fetchone()
    assert state(conn) == before


def test_transaction_belongs_to_caller(db, batch):
    with db.connect() as conn:
        expected = plan(conn, **batch)
        before = state(conn)
        with pytest.raises(PositiveLikesError, match="transaction"):
            apply(conn, **batch, expected=expected, now=NOW)
        conn.execute("BEGIN IMMEDIATE")
        apply(conn, **batch, expected=expected, now=NOW)
        conn.rollback()
        assert state(conn) == before
