"""Live entry points, provider isolation, backup ordering and checkpoint recovery."""

import json

from music_brain.auth import spotify
from music_brain.config import Settings
from music_brain.db import init_db, utcnow
from music_brain.matching.matcher import _write_snapshot


def connected(client):
    state = client.app.state
    # Explicit test-local opt-in after the fixture starts in its hard-default mode.
    assert state.settings.read_only
    state.settings = state.settings.model_copy(
        update={"read_only": False, "catalog_search_delay_seconds": 0}
    )
    with state.db.transaction() as conn:
        conn.execute("UPDATE provider_accounts SET auth_status='connected'")
    for p in ("apple", "ytm", "spotify"):
        state.secrets.write(p, {"generation": 1, "scope": " ".join(spotify.SPOTIFY_WRITE_SCOPES)})
    return state


def tracks(conn, n):
    for i in range(n):
        cid = str(i)
        conn.execute("INSERT INTO tracks(canonical_id) VALUES(?)", (cid,))
        for p in ("spotify", "apple", "ytm"):
            conn.execute(
                "INSERT INTO track_provider_map(canonical_id,provider,catalog_id) VALUES(?,?,?)",
                (cid, p, p + cid),
            )


def checkpoint(conn, p, ids, scope="likes"):
    rows = [dict(canonical_id=str(i), catalog_id=p + str(i)) for i in ids]
    _write_snapshot(conn, p, scope, rows, utcnow())


def snap(db, p, scope="likes"):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT snapshot_json FROM sync_snapshots WHERE provider=? AND scope=?", (p, scope)
        ).fetchone()
        return json.loads(row[0]) if row else None


def test_lock_validation_and_oauth(client):
    assert Settings(_env_file=None).read_only
    connected(client)
    assert client.get("/api/status").json()["spotify_has_write_scopes"]
    client.post("/api/setup/spotify/credentials", json={"client_id": "id", "client_secret": "pw"})
    grant = client.get("/api/setup/spotify/authorize").json()
    assert grant["scopes"] == list(spotify.SPOTIFY_WRITE_SCOPES)
    assert "playlist-modify-private" in grant["url"]


def test_abandoned_live_job_recovered_at_startup(settings):
    from fastapi.testclient import TestClient

    from music_brain.app import create_app

    db = init_db(settings.db_path)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO sync_runs(run_id,mode,status) VALUES('abandoned','live','running')"
        )
    with TestClient(create_app(settings)) as api:
        with api.app.state.db.connect() as conn:
            result = conn.execute("SELECT * FROM sync_runs WHERE run_id='abandoned'").fetchone()
        assert result["status"] == "failed" and result["finished_at"]
        assert api.get("/api/setup/spotify/authorize?write_scopes=true").status_code == 403
