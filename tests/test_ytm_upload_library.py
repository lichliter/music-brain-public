"""The Library can find physical uploads independently of Likes and playlists."""

import pytest

from music_brain.matching.queries import search_tracks
from music_brain.matching.uploads import private_video_owners

PATH = "/api/audit/tracks"
UPLOAD = '{"source_type":"upload","setVideoId":"private-payload","entityId":"private-entity"}'


@pytest.fixture
def library(client):
    with client.app.state.db.transaction() as conn:
        conn.execute("""
            INSERT INTO tracks(canonical_id,display_title,source_type) VALUES
            ('alias','A demo','catalog'), ('primary','B demo',NULL),
            ('personal','C tape','upload'), ('public','D demo','catalog'),
            ('apple','E tape','upload')
        """)
        conn.execute(
            """
            INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json) VALUES
            ('alias','apple','123',NULL), ('alias','ytm','public-video','{}'),
            ('primary','apple','456',NULL), ('primary','ytm','private-video',?),
            ('personal','ytm','personal-video',?), ('public','ytm','public-only','{}'),
            ('apple','apple','i.personal',?)
        """,
            (UPLOAD, UPLOAD, UPLOAD),
        )
        conn.execute(
            """
            INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json) VALUES
            ('alias','ytm','upload-one',?), ('alias','ytm','upload-two',?),
            ('primary','ytm','public-alias','{}'), ('public','ytm','bad-alias','{')
        """,
            (UPLOAD, UPLOAD),
        )
        conn.execute("INSERT INTO likes(canonical_id) VALUES('alias'),('public')")
        conn.execute("INSERT INTO recording_groups(group_id) VALUES('group')")
        conn.execute("""
            INSERT INTO recording_group_members(group_id,canonical_id)
            VALUES('group','public'),('group','personal')
        """)
    return client


def test_uploads_filter_counts_canonical_owners_before_paging_and_does_not_write(library):
    with library.app.state.db.connect() as conn:
        before = conn.execute("PRAGMA data_version").fetchone()[0]
        owners = set(private_video_owners(conn).values())
        pages = [
            library.get(PATH, params={"ytm_uploads_only": True, "limit": 2, "offset": n}).json()
            for n in (0, 2, 4)
        ]
        assert conn.execute("PRAGMA data_version").fetchone()[0] == before
    assert owners == {"alias", "primary", "personal"}
    assert [(p["total"], p["offset"], len(p["tracks"])) for p in pages] == [
        (3, 0, 2),
        (3, 2, 1),
        (3, 4, 0),
    ]
    rows = [t for p in pages for t in p["tracks"]]
    assert [t["canonical_id"] for t in rows] == ["alias", "primary", "personal"]
    assert [t["source_type"] for t in rows] == ["catalog", "catalog", "upload"]
    assert [t["liked"] for t in rows] == [True, False, False]
    assert all(t["has_ytm_upload"] for t in rows)


def test_uploads_open_by_their_own_video_and_no_new_identifiers_leak(library):
    response = library.get(PATH)
    assert "raw_json" not in response.text
    assert "private-payload" not in response.text
    assert "private-entity" not in response.text
    tracks = {t["canonical_id"]: t for t in response.json()["tracks"]}
    assert {cid for cid, t in tracks.items() if not t["has_ytm_upload"]} == {"public", "apple"}
    apple, public = tracks["alias"]["providers"]
    assert apple["provider_url"] == "https://music.apple.com/us/song/123"
    assert public["provider_url"] == "https://music.youtube.com/watch?v=public-video"
    assert not public.get("is_ytm_upload")
    assert len(public["aliases"]) == 2
    assert all(a["is_ytm_upload"] for a in public["aliases"])
    assert [a["provider_url"] for a in public["aliases"]] == [
        "https://music.youtube.com/watch?v=upload-one",
        "https://music.youtube.com/watch?v=upload-two",
    ]
    apple, private = tracks["primary"]["providers"]
    assert apple["provider_url"] == "https://music.apple.com/us/song/456"
    assert private["is_ytm_upload"]
    assert private["provider_url"] == "https://music.youtube.com/watch?v=private-video"
    (alias,) = private["aliases"]
    assert alias["provider_url"] == "https://music.youtube.com/watch?v=public-alias"
    assert not alias.get("is_ytm_upload")


def test_uploads_intersect_existing_filters(library):
    def ids(**params):
        page = search_tracks(library.app.state.db, **params)
        return [t["canonical_id"] for t in page["tracks"]]

    assert ids(provider="ytm") == ["alias", "primary", "personal", "public"]
    assert ids(ytm_uploads_only=True, q="upload-two") == ["alias"]
    assert ids(ytm_uploads_only=True, q="demo", provider="apple", overlap="two_services") == [
        "alias",
        "primary",
    ]
    assert ids(ytm_uploads_only=True, liked_only=True) == ["alias"]
    assert ids(ytm_uploads_only=True, release_state="linked") == ["personal"]
    assert ids(ytm_uploads_only=True, overlap="all_three") == []
    assert library.get(PATH, params={"ytm_uploads_only": "unknown"}).status_code == 422


def test_only_explicit_active_video_evidence_counts(client):
    with client.app.state.db.transaction() as conn:
        cases = [
            ("missing", "active", None, UPLOAD),
            ("blank", "active", " \t", UPLOAD),
            ("stale", "unavailable", "old", UPLOAD),
            ("review", "needs_review", "candidate", UPLOAD),
            ("broken", "active", "bad", "{"),
            ("wrong_shape", "active", "list", '["upload"]'),
            ("unmarked", "active", "ordinary", None),
            ("public", "active", "stream", '{"source_type":"catalog"}'),
        ]
        conn.executemany(
            "INSERT INTO tracks(canonical_id,source_type) VALUES(?,'upload')",
            [(cid,) for cid, *_ in cases],
        )
        conn.executemany(
            """INSERT INTO track_provider_map(canonical_id,provider,status,catalog_id,raw_json)
               VALUES(?,'ytm',?,?,?)""",
            cases,
        )
    assert client.get(PATH, params={"ytm_uploads_only": True}).json()["total"] == 0
    assert not any(t["has_ytm_upload"] for t in client.get(PATH).json()["tracks"])

    # An active alias still counts when its primary is unavailable. Don't expose
    # an otherwise hidden alias ID or manufacture an active primary for it.
    with client.app.state.db.transaction() as conn:
        conn.execute(
            """INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id,raw_json)
               VALUES('stale','ytm','hidden-video',?)""",
            (UPLOAD,),
        )
    response = client.get(PATH, params={"ytm_uploads_only": True})
    (track,) = response.json()["tracks"]
    assert track["canonical_id"] == "stale" and track["has_ytm_upload"]
    assert track["providers"] == [] and "hidden-video" not in response.text
