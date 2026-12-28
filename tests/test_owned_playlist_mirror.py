"""Owned-playlist mirror: one-service lists, three destinations, ownership limits."""


import pytest
from fastapi.testclient import TestClient

from music_brain.constants import PROVIDERS
from music_brain.db import update_provider_account
from music_brain.ingest.models import ProviderDump, RemotePlaylist, RemoteTrack
from music_brain.matching.matcher import apply_dumps
from music_brain.playlist_ownership import apple_library_ownership, ytm_is_owner
from music_brain.playlist_sync.engine import load_targets
from music_brain.sync.catalog_lookup import _missing_work


def test_ytm_occurrence_ids_and_apple_edit_access_are_not_ownership() -> None:
    assert ytm_is_owner({"owned": True, "author": {"name": "Someone Else"}}) is True
    assert ytm_is_owner({"owned": False, "author": {"name": "You"}}) is False
    assert ytm_is_owner({"author": {"name": "You"}}) is True
    assert ytm_is_owner({"author": "Your Library"}) is True
    assert ytm_is_owner({"author": {"name": "Rolling Stone"}}) is False
    assert ytm_is_owner({}) is False
    assert apple_library_ownership({"canEdit": True}) == (True, False)
    assert apple_library_ownership({"canEdit": True, "isCollaborative": True}) == (False, True)
    assert apple_library_ownership({"canEdit": False, "isCollaborative": True}) == (False, True)
    assert apple_library_ownership({"canEdit": True, "curatorName": "Apple Music"}) == (
        False,
        False,
    )


def test_owned_mirror_scope_excludes_followed_and_reaches_every_service(client: TestClient) -> None:
    database = client.app.state.db
    dumps = _library()
    apply_dumps(database, dumps)
    with database.connect() as conn:
        modes = {
            row["name"]: row["sync_mode"]
            for row in conn.execute("SELECT name, sync_mode FROM playlists")
        }
    assert modes["Only Mine"] == "two_way"
    assert modes["Shared"] == "two_way"
    assert modes["My Collab"] == "two_way"
    assert modes["Their Radio"] == "ignored"
    assert modes["Edit Access"] == "ignored"
    assert modes["Not Mine"] == "ignored"

    _promote(database, "Their Radio")
    _promote(database, "Edit Access")
    _promote(database, "Not Mine")
    apply_dumps(database, dumps)
    with database.connect() as conn:
        locked = {
            row["name"]: row["sync_mode"]
            for row in conn.execute(
                """
                SELECT name, sync_mode FROM playlists
                WHERE name IN ('Their Radio', 'Edit Access', 'Not Mine')
                """
            )
        }
    assert locked == {"Their Radio": "two_way", "Edit Access": "two_way", "Not Mine": "two_way"}

    ids = _ids(database)
    with database.transaction() as conn:
        for provider in PROVIDERS:
            update_provider_account(conn, provider, auth_status="connected")
    with database.connect() as conn:
        targets, stale = load_targets(conn, "all")
    assert not stale
    lists = {t.name: t for t in targets if t.playlist_id != "likes"}
    assert set(lists) == {"Only Mine", "Shared", "My Collab"}
    assert lists["Only Mine"].absent == ["apple", "ytm"]
    assert lists["Shared"].absent == ["ytm"]
    assert lists["My Collab"].absent == ["apple"]

    owned_titles = _lookup_titles(database, "owned_playlists")
    paired_titles = _lookup_titles(database, "likes_and_paired")
    assert "Solo" in owned_titles
    assert "Liked One" not in owned_titles
    assert "Radio Cut" not in owned_titles
    assert "Edit Cut" not in owned_titles
    assert "Foreign Cut" not in owned_titles
    assert "Liked One" in paired_titles
    assert "Solo" not in paired_titles

    audit = client.get("/api/audit/playlists").json()
    rows = {row["name"]: row for row in audit["playlists"]}
    assert rows["Only Mine"]["mirror_eligible"] is True
    assert rows["Only Mine"]["missing_providers"] == ["apple", "ytm"]
    assert rows["Their Radio"]["mirror_eligible"] is False
    assert rows["Edit Access"]["mirror_eligible"] is False
    assert rows["My Collab"]["missing_providers"] == ["apple"]
    hidden = client.patch(f"/api/playlists/{ids['Only Mine']}", json={"sync_mode": "ignored"})
    assert hidden.status_code == 200
    restored = client.patch(f"/api/playlists/{ids['Only Mine']}", json={"sync_mode": "two_way"})
    assert restored.status_code == 200


def _library() -> dict[str, ProviderDump]:
    liked = _song("spotify", "like", "Liked One")
    solo = _song("spotify", "solo", "Solo")
    shared_sp = _song("spotify", "shared-sp", "Together")
    shared_ap = _song("apple", "shared-ap", "Together")
    collab_sp = _song("spotify", "collab-sp", "Session")
    collab_yt = _song("ytm", "collab-yt", "Session")
    radio = _song("apple", "radio", "Radio Cut")
    edit = _song("apple", "edit", "Edit Cut")
    foreign = _song("spotify", "foreign", "Foreign Cut")
    return {
        "spotify": ProviderDump(
            provider="spotify",
            liked_tracks=[liked],
            playlists=[
                RemotePlaylist(
                    provider="spotify",
                    provider_playlist_id="sp-only",
                    name="Only Mine",
                    is_owner=True,
                    tracks=[solo],
                ),
                RemotePlaylist(
                    provider="spotify",
                    provider_playlist_id="sp-shared",
                    name="Shared",
                    is_owner=True,
                    tracks=[shared_sp],
                ),
                RemotePlaylist(
                    provider="spotify",
                    provider_playlist_id="sp-collab",
                    name="My Collab",
                    is_owner=True,
                    is_collaborative=True,
                    tracks=[collab_sp],
                ),
                RemotePlaylist(
                    provider="spotify",
                    provider_playlist_id="sp-foreign",
                    name="Not Mine",
                    is_owner=False,
                    is_collaborative=True,
                    tracks=[foreign],
                ),
            ],
        ),
        "apple": ProviderDump(
            provider="apple",
            playlists=[
                RemotePlaylist(
                    provider="apple",
                    provider_playlist_id="ap-shared",
                    name="Shared",
                    is_owner=True,
                    tracks=[shared_ap],
                ),
                RemotePlaylist(
                    provider="apple",
                    provider_playlist_id="ap-radio",
                    name="Their Radio",
                    is_owner=False,
                    tracks=[radio],
                ),
                RemotePlaylist(
                    provider="apple",
                    provider_playlist_id="ap-edit",
                    name="Edit Access",
                    is_owner=True,
                    is_collaborative=True,
                    tracks=[edit],
                ),
            ],
        ),
        "ytm": ProviderDump(
            provider="ytm",
            playlists=[
                RemotePlaylist(
                    provider="ytm",
                    provider_playlist_id="yt-collab",
                    name="My Collab",
                    is_owner=True,
                    is_collaborative=True,
                    tracks=[collab_yt],
                )
            ],
        ),
    }


def _song(provider: str, catalog_id: str, title: str) -> RemoteTrack:
    return RemoteTrack(
        provider=provider,
        catalog_id=catalog_id,
        artist="Ada",
        title=title,
        album="Debut",
        duration_ms=180_000,
    )


def _promote(database, name: str) -> None:
    with database.transaction() as conn:
        conn.execute(
            """
            UPDATE playlists
            SET sync_mode = 'two_way', sync_mode_locked = 1
            WHERE name = ?
            """,
            (name,),
        )


def _ids(database) -> dict[str, str]:
    with database.connect() as conn:
        return {
            row["name"]: row["playlist_id"]
            for row in conn.execute("SELECT playlist_id, name FROM playlists")
        }


def _lookup_titles(database, scope: str) -> set[str]:
    work = _missing_work(database, list(PROVIDERS), scope, False)
    return {row["title"] for rows in work.values() for row in rows}


def test_pre_audit_mixed_links_are_held(client: TestClient) -> None:
    db = client.app.state.db
    apply_dumps(db, _library())
    pid = _ids(db)["Shared"]
    with db.transaction() as conn:
        for provider in PROVIDERS:
            update_provider_account(conn, provider, auth_status="connected")
        conn.execute(
            "UPDATE playlist_provider_map SET is_owner=0 WHERE playlist_id=? AND provider='apple'",
            (pid,),
        )
    with db.connect() as conn:
        targets, _ = load_targets(conn, "all")
        assert pid not in {t.playlist_id for t in targets}
    row = next(
        p for p in client.get("/api/audit/playlists").json()["playlists"] if p["playlist_id"] == pid
    )
    assert not row["mirror_eligible"]


def test_reaudit_splits_followed_copy_and_its_occurrences(client: TestClient) -> None:
    collaborative = True
    db = client.app.state.db
    dumps = _library()
    apple = dumps["apple"].playlists[0]
    apple.tracks = [_song("apple", "ap-extra", "Their Song")]
    apply_dumps(db, dumps)
    pid = _ids(db)["Shared"]
    with db.transaction() as conn:
        original_items = dict(
            conn.execute(
                "SELECT json_extract(provider_item_meta_json,'$.provider'), id "
                "FROM playlist_items WHERE playlist_id=?",
                (pid,),
            )
        )
        for provider in PROVIDERS:
            update_provider_account(conn, provider, auth_status="connected")
    apple.name = "Followed copy"
    apple.is_collaborative = collaborative
    apple.is_owner = collaborative  # Legacy Apple canEdit still does not establish ownership.
    # An earlier audit could leave the unlocked default overwritten by the
    # followed member. Only Apple participates in this repair pass.
    with db.transaction() as conn:
        conn.execute("UPDATE playlists SET sync_mode='ignored' WHERE playlist_id=?", (pid,))
    apply_dumps(db, {"apple": dumps["apple"]})
    followed = _ids(db)["Followed copy"]
    assert followed != pid
    with db.connect() as conn:
        mode = conn.execute(
            "SELECT sync_mode FROM playlists WHERE playlist_id=?", (pid,)
        ).fetchone()
        assert mode["sync_mode"] == "two_way"
    apply_dumps(db, dumps)
    with db.connect() as conn:
        assert dict(
            conn.execute(
                "SELECT name,sync_mode FROM playlists WHERE playlist_id IN (?,?)", (pid, followed)
            )
        ) == {"Shared": "two_way", "Followed copy": "ignored"}
        assert dict(
            conn.execute(
                "SELECT id,playlist_id FROM playlist_items WHERE playlist_id IN (?,?)",
                (pid, followed),
            )
        ) == {original_items["spotify"]: pid, original_items["apple"]: followed}
        assert dict(
            conn.execute(
                "SELECT provider,scope FROM sync_snapshots WHERE scope IN (?,?)",
                ("playlist:" + pid, "playlist:" + followed),
            )
        ) == {"spotify": "playlist:" + pid, "apple": "playlist:" + followed}

    audit = {r["playlist_id"]: r for r in client.get("/api/audit/playlists").json()["playlists"]}
    assert audit[pid]["mirror_eligible"] and not audit[followed]["mirror_eligible"]
    assert audit[pid]["missing_providers"] == ["apple", "ytm"]
    with db.connect() as conn:
        targets, _ = load_targets(conn, "all")
        assert followed not in {t.playlist_id for t in targets}
        shared = next(t for t in targets if t.playlist_id == pid)
        assert shared.remotes == {"spotify": "sp-shared"}
        assert shared.absent == ["apple", "ytm"]
    assert "Their Song" not in _lookup_titles(db, "owned_playlists")


@pytest.mark.parametrize("history", ["checkpoint", "pending"])
def test_reaudit_holds_shared_live_history(client: TestClient, history: str) -> None:
    db = client.app.state.db
    dumps = _library()
    dumps["apple"].playlists[0].tracks = [_song("apple", "ap-prior", "Prior Apple Song")]
    apply_dumps(db, dumps)
    pid = _ids(db)["Shared"]
    scope = "playlist:" + pid
    with db.transaction() as conn:
        if history == "checkpoint":
            conn.execute(
                "INSERT INTO sync_snapshots(provider,scope,snapshot_hash,snapshot_json) "
                "SELECT provider,'live:' || scope,snapshot_hash,snapshot_json FROM sync_snapshots "
                "WHERE scope=? AND provider='apple'",
                (scope,),
            )
        else:
            conn.execute(
                "INSERT INTO pending_playlist_writes VALUES('apple',?,'ap-shared','{}')",
                (scope,),
            )
        before = [
            tuple(r)
            for r in conn.execute(
                "SELECT id,playlist_id,deleted_at FROM playlist_items WHERE playlist_id=?", (pid,)
            )
        ]
    apple = dumps["apple"].playlists[0]
    apple.is_collaborative = True
    apple.name = "Followed copy"
    apply_dumps(db, dumps)
    # Disappearance of the followed list cannot silently turn the same slot into
    # a new destination while its old checkpoint and journal still belong here.
    dumps["apple"].playlists.remove(apple)
    apply_dumps(db, dumps)
    with db.connect() as conn:
        assert tuple(
            conn.execute(
                "SELECT name,sync_mode FROM playlists WHERE playlist_id=?", (pid,)
            ).fetchone()
        ) == ("Shared", "two_way")
        assert bool(
            conn.execute("SELECT 1 FROM pending_playlist_writes WHERE scope=?", (scope,)).fetchone()
        ) == (history == "pending")
        assert bool(
            conn.execute(
                "SELECT 1 FROM sync_snapshots WHERE scope=?", ("live:" + scope,)
            ).fetchone()
        ) == (history == "checkpoint")
        assert before == [
            tuple(r)
            for r in conn.execute(
                "SELECT id,playlist_id,deleted_at FROM playlist_items WHERE playlist_id=?", (pid,)
            )
        ]


def test_returning_followed_primary_cannot_reclaim_owned_canonical(client: TestClient) -> None:
    db = client.app.state.db
    dumps = _library()
    apply_dumps(db, dumps)
    pid = _ids(db)["Shared"]
    # The original canonical ID was derived from Spotify. Keep Apple's locked
    # selection, even when that Spotify ID disappears and later returns.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE playlists SET sync_mode='ignored',sync_mode_locked=1 WHERE playlist_id=?",
            (pid,),
        )
    spotify = dumps["spotify"].playlists[1]
    spotify.is_owner = False
    dumps["spotify"].liked_tracks.extend(spotify.tracks)  # Preserve the catalog and occurrence.
    apply_dumps(db, dumps)
    with db.connect() as conn:
        prior = conn.execute(
            "SELECT playlist_id FROM playlist_provider_map WHERE provider_playlist_id='sp-shared'"
        ).fetchone()[0]
    dumps["spotify"].playlists.remove(spotify)
    apply_dumps(db, dumps)
    dumps["spotify"].playlists.append(spotify)
    apply_dumps(db, dumps)
    with db.connect() as conn:
        modes = {
            r["provider_playlist_id"]: tuple(r)[:3]
            for r in conn.execute(
                "SELECT playlist_id,sync_mode,sync_mode_locked,provider_playlist_id "
                "FROM playlist_provider_map JOIN playlists USING (playlist_id) "
                "WHERE provider_playlist_id IN ('sp-shared','ap-shared')"
            )
        }
        assert modes["ap-shared"] == (pid, "ignored", 1)
        assert prior != pid
        assert modes["sp-shared"] == (prior, "ignored", 0)


def test_same_name_owned_counterpart_pairs_after_split(client: TestClient) -> None:
    db = client.app.state.db
    dumps = _library()
    apply_dumps(db, dumps)
    pid = _ids(db)["Shared"]
    followed = dumps["apple"].playlists[0]
    followed.is_collaborative = True
    mine = followed.model_copy(
        update={"is_collaborative": False, "provider_playlist_id": "ap-mine"}
    )
    dumps["apple"].playlists.append(mine)
    apply_dumps(db, dumps)
    with db.connect() as conn:
        assert dict(conn.execute(
            "SELECT provider,provider_playlist_id FROM playlist_provider_map WHERE playlist_id=?",
            (pid,),
        )) == {"spotify": "sp-shared", "apple": "ap-mine"}
