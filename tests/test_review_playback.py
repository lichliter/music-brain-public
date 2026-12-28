"""Offline playback checks. The test client never follows provider redirects."""

import json

import pytest

from music_brain.matching import review_pairs

_API = "/api/review-questions"
_VIDEO = "Ab1-cD2_Ef3"
_APPLE = "i.sample"
# Synthetic pin and revisions.
_ID = "3a89099262cdacfcf59c70b3f2618d0d3e7a2d85594ac0069008b8692435c577"
_PIN = "e086c0cff035ee36e65f9e4cdd2eb32b199cc0e798171c578449bbb4a0d37ff2"
_REVISION = "9aed79ce929cb4d3c6f4a468dd06f999eef188665ced6d58ff0edf805d583c3a"
_ANSWERED = "2e19b6c8db05bdea4af1f9b20c47d0b9e30b970d91cd90af64dd98cfc32f0e54"
_LISTEN = f"{_API}/{_ID}/listen/ytm"


def _install(conn, video):
    conn.execute(
        "INSERT INTO tracks(canonical_id,source_type) VALUES ('y','upload'),('a','catalog')"
    )
    conn.executemany(
        """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
           VALUES (?,?,?,?)""",
        [
            (
                "y",
                "ytm",
                video,
                json.dumps(
                    dict(title="Take", source_type="upload", url="https://invalid.example/ignore")
                ),
            ),
            ("a", "apple", _APPLE, json.dumps(dict(title="Take"))),
        ],
    )
    return review_pairs.make_item(
        conn,
        ytm_id=video,
        apple_id=_APPLE,
        optional=False,
        context=None,
    )


@pytest.fixture
def packet(client, settings, request):
    with client.app.state.db.transaction() as conn:
        item = _install(conn, getattr(request, "param", _VIDEO))
    path = settings.data_dir / "review-questions" / "pairs.json"
    path.parent.mkdir(mode=0o700)
    path.write_text(json.dumps(dict(version=1, items=[item])))
    path.chmod(0o600)
    return path


def _check(response, *, found=False):
    assert response.status_code == (302 if found else 404)
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert not response.content
    expected = [f"https://music.youtube.com/watch?v={_VIDEO}"] if found else []
    assert response.headers.get_list("location") == expected
    for name, value in response.headers.items():
        assert _APPLE not in value and _PIN not in value
        if name != "location":
            assert _VIDEO not in value


def test_playback_preserves_questions_and_saved_answers(client, packet, monkeypatch):
    original = packet.read_bytes()
    assert json.loads(original)["items"][0]["pin"] == _PIN
    with monkeypatch.context() as patch:
        patch.setattr(review_pairs, "playback_url", lambda *_: pytest.fail("unexpected lookup"))
        summary = client.get(_API + "?summary=true")
        listing = client.get(_API)
        (question,) = listing.json()["items"]
        assert question["id"] == _ID and question["revision"] == _REVISION
        assert question["tracks"][0]["url"] is None
        assert "ytm_library_only" not in question
        answer = client.post(f"{_API}/{_ID}/answer", json=dict(answer="link", revision=_REVISION))
        (saved,) = answer.json()["items"]
        assert saved == dict(question, revision=_ANSWERED, answer="link")
        for response in (summary, listing, answer):
            assert response.status_code == 200
            for hidden in (_VIDEO, _APPLE, _PIN, "youtube.com", "/listen/", "invalid.example"):
                assert hidden not in response.text

    answers = packet.with_name("answers.json")
    before = answers.read_bytes()
    with client.app.state.db.connect() as conn:
        snapshot = list(conn.iterdump())
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.secrets, "read", lambda *_: pytest.fail("secret read"))
            _check(client.get(_LISTEN), found=True)
        assert list(conn.iterdump()) == snapshot
    assert packet.read_bytes() == original and answers.read_bytes() == before
    assert client.get(_API).json() == answer.json()


def test_no_client_supplied_destination_or_identifier(client, packet):
    for key in (
        "",
        _ID.upper(),
        _ID[:-1],
        _ID + "0",
        "0" * 64,
        "spotify-" + _ID,
        "not-a-question",
        _ID + "%2Fextra",
    ):
        _check(client.get(f"{_API}/{key}/listen/ytm"))
    for query in ("?v=other", "?url=https://invalid.example", "?x", "?video_id="):
        _check(client.get(_LISTEN + query))
    _check(client.request("GET", _LISTEN, json={"url": "https://invalid.example"}))
    response = client.post(
        f"{_API}/{_ID}/answer",
        json=dict(answer="link", revision=_REVISION, url="https://invalid.example"),
    )
    assert response.status_code == 422 and "invalid.example" not in response.text
    assert not packet.with_name("answers.json").exists()


@pytest.mark.parametrize("packet", ["a" * 10, "a" * 12, "a.b-cD2_Ef3"], indirect=True)
def test_otherwise_valid_packet_requires_exact_video_format(client, packet):
    (question,) = client.get(_API).json()["items"]
    assert question["ytm_library_only"] is True
    _check(client.get(f"{_API}/{question['id']}/listen/ytm"))
    answer = client.post(
        f"{_API}/{question['id']}/answer", json=dict(answer="unsure", revision=question["revision"])
    )
    (saved,) = answer.json()["items"]
    assert saved["ytm_library_only"] is True and saved["answer"] == "unsure"
    assert client.get(_API).json()["items"] == [saved]


def test_recheck_packet_on_each_click(client, packet):
    _check(client.get(_LISTEN), found=True)
    (item,) = json.loads(packet.read_bytes())["items"]
    stale = dict(item, context="Changed")
    for items in ([], [stale], [item, item], [item, stale], [dict(item, pin=None)]):
        packet.write_text(json.dumps(dict(version=1, items=items)))
        _check(client.get(_LISTEN))
    packet.write_text(json.dumps(dict(version=1, items=[item])))
    packet.chmod(0o644)
    _check(client.get(_LISTEN))
    packet.chmod(0o600)
    packet.write_text("broken")
    _check(client.get(_LISTEN))
    packet.unlink()
    _check(client.get(_LISTEN))


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM track_provider_map WHERE provider='apple'",
        "UPDATE track_provider_map SET status='unavailable' WHERE provider='ytm'",
        "UPDATE track_provider_map SET raw_json=json_set(raw_json,'$.title','Other')",
        """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,status)
       VALUES ('a','ytm','Ab1-cD2_Ef3','unavailable')""",
        """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
       VALUES ('y','apple','456','{"library_id":"i.sample"}')""",
    ],
)
def test_recheck_both_bindings_on_each_click(client, packet, sql):
    _check(client.get(_LISTEN), found=True)
    with client.app.state.db.transaction() as conn:
        conn.execute(sql)
    _check(client.get(_LISTEN))
