"""Playlist settings, migrations and repeat audits for an explicit YouTube mirror."""

import sqlite3

import pytest

from music_brain.db import init_db
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.reviews import _playlist_memberships

IDS = {"spotify": "sp-recap", "apple": "p.recap", "ytm": "PL-recap"}
URL = "/api/playlists/recap"
MODE = {"sync_mode": "from_ytm"}


def test_upgrade_preserves_modes_tombstones_and_occurrences(tmp_path):
    version = 7
    path = tmp_path / "upgrade.db"
    old_mode = "read_only" if version == 7 else "ignored"
    legacy = ", 'read_only'" if version == 7 else ""
    with init_db(path).connect() as conn:
        conn.executescript(f"""
            DELETE FROM schema_migrations WHERE version > {version};
            DROP TABLE playlists;
            CREATE TABLE playlists (
                playlist_id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                sync_mode TEXT NOT NULL CHECK(sync_mode IN ('two_way', 'ignored'{legacy})),
                created_at TEXT, updated_at TEXT, deleted_at TEXT, sync_mode_locked INTEGER
            );
            INSERT INTO playlists VALUES
                ('recap','Recap','keep','{old_mode}','a','b',NULL,1),
                ('old','Old','','two_way','a','b','c',0);
            INSERT INTO tracks(canonical_id) VALUES ('song');
            INSERT INTO playlist_provider_map
                (playlist_id,provider,provider_playlist_id,is_owner)
                VALUES ('recap','ytm','PL-recap',0);
            INSERT INTO playlist_items(id,playlist_id,canonical_id,position)
                VALUES (42,'recap','song',0);
            INSERT INTO playlist_item_provider_map(playlist_item_id,provider,provider_item_id)
                VALUES (42,'ytm','PL-recap:set-id');
        """)

    with init_db(path).transaction() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM playlists ORDER BY playlist_id")] == [
            ("old", "Old", "", "two_way", "a", "b", "c", 0),
            ("recap", "Recap", "keep", "ignored", "a", "b", None, 1),
        ]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert tuple(
            conn.execute("""
            SELECT pm.provider_playlist_id, pm.is_owner, i.id, m.provider_item_id
            FROM playlist_provider_map pm JOIN playlist_items i USING (playlist_id)
            JOIN playlist_item_provider_map m ON m.playlist_item_id=i.id
        """).fetchone()
        ) == ("PL-recap", 0, 42, "PL-recap:set-id")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE playlists SET sync_mode='read_only'")
        conn.execute("UPDATE playlists SET sync_mode='from_ytm' WHERE playlist_id='recap'")
    with init_db(path).connect() as conn:
        assert tuple(
            conn.execute(
                "SELECT sync_mode,sync_mode_locked FROM playlists WHERE playlist_id='recap'"
            ).fetchone()
        ) == ("from_ytm", 1)


@pytest.fixture
def linked(client):
    db = client.app.state.db
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO playlists(playlist_id,name,sync_mode) VALUES ('recap','Recap','ignored')"
        )
        conn.executemany(
            """
            INSERT INTO playlist_provider_map
                (playlist_id,provider,provider_playlist_id,is_owner,is_collaborative)
            VALUES ('recap',?,?,?,?)
            """,
            [(p, remote, p != "ytm", p == "spotify") for p, remote in IDS.items()],
        )
    return db


def _report(client):
    payload = client.get("/api/audit/playlists").json()
    assert payload["total"] == payload["two_way"] + payload["from_ytm"] + payload["ignored"]
    return payload, next(p for p in payload["playlists"] if p["playlist_id"] == "recap")


def test_explicit_mode_only_with_existing_destinations(client, linked):
    report, row = _report(client)
    assert report["ignored"] == 1 and not report["from_ytm"]
    assert row["from_ytm_eligible"] and not row["sync_mode_locked"]
    assert client.patch("/api/playlists/missing", json=MODE).status_code == 404
    selected = client.patch(URL, json=MODE)
    assert selected.status_code == 200
    assert selected.json()["sync_mode"] == "from_ytm" and selected.json()["sync_mode_locked"]
    report, row = _report(client)
    assert report["from_ytm"] == 1 and not report["two_way"]
    assert not row["mirror_eligible"]  # Manual two-way scopes stay separate.
    assert not next(p for p in row["providers"] if p["provider"] == "ytm")["is_owner"]
    assert client.patch(URL, json={"sync_mode": "ignored"}).status_code == 200
    assert _report(client)[0]["from_ytm"] == 0


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM playlist_provider_map WHERE provider='ytm'",
        "UPDATE playlist_provider_map SET provider_playlist_id=' ' WHERE provider='ytm'",
        "UPDATE playlist_provider_map SET is_owner=0 WHERE provider='apple'",
    ],
)
def test_ineligible_patch_changes_nothing(client, linked, change):
    with linked.transaction() as conn:
        conn.execute(change)
    assert client.patch(URL, json=MODE).status_code == 409
    _, row = _report(client)
    assert not row["from_ytm_eligible"]
    assert row["sync_mode"] == "ignored" and not row["sync_mode_locked"]


def test_mode_change_blocked_throughout_automatic_planning_and_live_sync(client, linked):
    fd = try_acquire_job_lock(linked.db_path.parent)
    assert fd is not None
    try:
        assert client.patch(URL, json=MODE).status_code == 409
    finally:
        release_job_lock(fd)
    assert client.patch(URL, json=MODE).status_code == 200
    with linked.transaction() as conn:
        conn.execute("INSERT INTO sync_runs(run_id,mode,status) VALUES('job','live','running')")
    assert client.patch(URL, json={"sync_mode": "ignored"}).status_code == 409
    assert _report(client)[1]["sync_mode"] == "from_ytm"


def _dumps():
    return {
        p: ProviderDump(
            provider=p,
            playlists=[
                RemotePlaylist(
                    provider=p,
                    provider_playlist_id=remote,
                    name="Recap" if p == "ytm" else "My copy",
                    is_owner=p != "ytm",
                    tracks=[
                        RemoteTrack(provider=p, catalog_id=p + "-song", artist=p, title=p, album=p)
                    ],
                )
            ],
        )
        for p, remote in IDS.items()
    }


def test_reaudit_keeps_links_and_occurrences_when_copy_disappears(client, linked):
    missing = "spotify"
    assert client.patch(URL, json=MODE).status_code == 200
    with linked.transaction() as conn:  # as before the per-song sync has it
        conn.execute("DELETE FROM playlist_sync_state")
    dumps = _dumps()
    apply_dumps(linked, dumps)
    with linked.connect() as conn:
        before = dict(
            conn.execute("SELECT provider,playlist_item_id FROM playlist_item_provider_map")
        )
        owners = dict(conn.execute("SELECT provider,canonical_id FROM track_provider_map"))
        assert _playlist_memberships(conn) == ({owners["ytm"]: {"Recap"}}, {owners["ytm"]})
    missing_copy = dumps[missing].playlists.pop()
    apply_dumps(linked, dumps)
    report, row = _report(client)
    assert report["total"] == report["from_ytm"] == 1
    assert row["name"] == "Recap" and row["sync_mode_locked"] and row["warnings"]
    assert {p["provider"]: p["track_count"] for p in row["providers"]} == dict.fromkeys(IDS, 1)
    with linked.connect() as conn:
        assert (
            dict(conn.execute("SELECT provider,provider_playlist_id FROM playlist_provider_map"))
            == IDS
        )
        assert dict(conn.execute("SELECT provider,canonical_id FROM track_provider_map")) == owners
        assert not conn.execute(
            "SELECT latest_read_complete FROM sync_snapshots "
            "WHERE scope='playlist:recap' AND provider=?",
            (missing,),
        ).fetchone()[0]
    dumps[missing].playlists.append(missing_copy)
    apply_dumps(linked, dumps)
    assert not _report(client)[1]["warnings"]
    with linked.connect() as conn:
        assert (
            dict(conn.execute("SELECT provider,playlist_item_id FROM playlist_item_provider_map"))
            == before
        )


def test_reaudit_keeps_source_when_destination_ownership_changes(client, linked):
    assert client.patch(URL, json=MODE).status_code == 200
    dumps = _dumps()
    dumps["apple"].playlists[0].is_collaborative = True
    dumps["spotify"].playlists[0].is_owner = False
    dumps["ytm"].playlists[0].name = "New recap title"
    apply_dumps(linked, dumps)
    report, row = _report(client)
    assert report["total"] == report["from_ytm"] == 1
    assert row["name"] == "New recap title" and row["sync_mode_locked"]
    assert not row["from_ytm_eligible"] and len(row["providers"]) == 3
    assert client.patch(URL, json=MODE).status_code == 409
    assert client.patch(URL, json={"sync_mode": "ignored"}).status_code == 200


def test_reaudit_preserves_unconfirmed_occurrences_before_first_checkpoint(client, linked):
    assert client.patch(URL, json=MODE).status_code == 200
    dumps = _dumps()
    apply_dumps(linked, dumps)
    with linked.transaction() as conn:
        conn.execute(
            "INSERT INTO pending_playlist_writes VALUES ('apple','playlist:recap','p.recap','{}')"
        )
        before = dict(
            conn.execute("SELECT provider,playlist_item_id FROM playlist_item_provider_map")
        )
    dumps["apple"].playlists[0].tracks = []
    dumps["ytm"].playlists[0].tracks_complete = False
    apply_dumps(linked, dumps)
    with linked.connect() as conn:
        assert (
            dict(conn.execute("SELECT provider,playlist_item_id FROM playlist_item_provider_map"))
            == before
        )
        assert (
            conn.execute("SELECT remote_id FROM pending_playlist_writes").fetchone()[0] == "p.recap"
        )
    _, row = _report(client)
    assert row["warnings"]
    assert {p["provider"]: p["track_count"] for p in row["providers"]} == {
        "apple": 0,
        "spotify": 1,
        "ytm": 1,
    }


def test_same_title_does_not_opt_in_or_replace_a_link(client, linked):
    assert client.patch(URL, json=MODE).status_code == 200
    dumps = _dumps()
    dumps["ytm"].playlists[0].provider_playlist_id = "PL-other"
    apply_dumps(linked, dumps)
    report, row = _report(client)
    assert report["total"] == 2 and report["from_ytm"] == 1 and report["ignored"] == 1
    assert row["name"] == "Recap" and len(row["providers"]) == 3
    with linked.connect() as conn:
        assert (
            conn.execute(
                "SELECT playlist_id FROM playlist_provider_map "
                "WHERE provider_playlist_id='PL-recap'"
            ).fetchone()[0]
            == "recap"
        )
