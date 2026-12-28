"""Decisions about shared Likes left on file by earlier sync runs."""

import pytest

from music_brain.db import utcnow
from music_brain.ingest.models import ProviderDump, RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot, spotify_time_vetoes
from music_brain.like_claims import observe_shared_likes
from music_brain.matching.like_holds import list_like_holds
from music_brain.matching.matcher import apply_dumps
from music_brain.matching.merge_state import _rewrite_spotify_veto
from music_brain.matching.recording_groups import link_canonical_aliases, unlink_canonical_alias
from tests.claim_rows import store_claims

RESOLVE = "/api/holds/shared-like/resolve"
B = "b" * 22


@pytest.fixture
def shared(client):
    db = client.app.state.db
    with db.transaction() as conn:
        for cid, album in (("A", "Single"), ("B", "Collection")):
            conn.execute(
                "INSERT INTO tracks(canonical_id,display_artist,display_title,display_album)"
                " VALUES(?,'Band','Song',?)",
                (cid, album),
            )
            conn.execute("INSERT INTO likes(canonical_id) VALUES(?)", (cid,))
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id)"
            " VALUES('B','spotify',?)",
            (B,),
        )
    link_canonical_aliases(db, "A", "B")
    with db.transaction() as conn:
        group, revision = conn.execute("SELECT group_id,revision FROM recording_groups").fetchone()
        rows = [
            dict(
                canonical_id=cid,
                catalog_id=B,
                binding_canonical_id="B",
                group_id=group,
                group_revision=revision,
                representation="recording_fallback" if cid == "A" else "exact",
            )
            for cid in "AB"
        ]
        store_claims(conn, "spotify", "likes", rows)
        _write_snapshot(conn, "spotify", "live:likes", rows, utcnow())
        _write_snapshot(conn, "spotify", "likes", [], utcnow())
        observe_shared_likes(conn, "spotify", "likes", [], utcnow())
    return db


def choice(client, keep=None):
    hold = client.get("/api/holds?kind=shared_like").json()["songs"][0]["holds"]
    item = next(h for h in hold if h["kind"] == "shared_like")
    return dict(
        provider=item["provider"],
        scope=item["scope"],
        catalog_id=item["catalog_id"],
        action="keep_one" if keep else "unlike_all",
        keep_canonical_id=keep,
        canonical_ids=item["canonical_ids"],
        expected_hold_revision=item["hold_revision"],
    )


@pytest.mark.parametrize("keep", [None, "A", "B"])
def test_shared_absence_and_resolution(client, shared, keep):
    assert list_like_holds(shared, kind="shared_like")["total"] == 2
    body = choice(client, keep)
    assert client.post(RESOLVE, json=body).status_code == 200
    assert client.post(RESOLVE, json=body).status_code == 409
    assert not list_like_holds(shared)["total"]
    with shared.connect() as conn:
        assert dict(conn.execute("SELECT canonical_id,is_liked FROM likes")) == {
            cid: int(cid == keep) for cid in "AB"
        }


@pytest.mark.parametrize("change", ["detach", "recurrence", "revision"])
def test_resolution_rejects_stale_observation_or_claim(client, shared, change):
    body = choice(client)
    if change == "detach":
        unlink_canonical_alias(shared, "A")
    elif change == "revision":
        with shared.transaction() as conn:
            conn.execute("UPDATE recording_groups SET revision=revision+1")
    else:
        saved = RemoteTrack(provider="spotify", catalog_id=B, title="Song", artist="Band")
        for songs in ([saved], []):
            apply_dumps(shared, {"spotify": ProviderDump(provider="spotify", liked_tracks=songs)})
    assert choice(client)["expected_hold_revision"] != body["expected_hold_revision"]
    assert client.post(RESOLVE, json=body).status_code == 409
    with shared.connect() as conn:
        assert conn.execute("SELECT count(*) FROM like_fallback_claims").fetchone()[0] == 2


def test_resolution_repins_unrelated_provisional_veto(client, shared):
    with shared.transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id,display_title) VALUES('C','Other')")
        _write_snapshot(conn, "spotify", "veto:likes", {}, utcnow())
        _rewrite_spotify_veto(conn, {"C": "2026-01-02T00:00:00Z"}, set())
    with shared.connect() as conn:
        assert spotify_time_vetoes(conn) == {"C": "2026-01-02T00:00:00Z"}
    assert client.post(RESOLVE, json=choice(client)).status_code == 200
    with shared.connect() as conn:
        assert spotify_time_vetoes(conn) == {"C": "2026-01-02T00:00:00Z"}
