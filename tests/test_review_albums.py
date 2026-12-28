"""Offline comparison albums. A bulk answer is one private file replacement."""

import hashlib
import json
import re

import pytest

from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching import review_pairs, review_questions
from tests.test_review_questions import _post, _state
from tests.test_review_questions import saved as saved

_API = "/api/review-questions"
_ALBUM = _API + "/album-answer"


@pytest.fixture
def packet(client, settings):
    with client.app.state.db.transaction() as conn:
        specs = []
        for i in range(3):
            video = f"TestVideo0{i}"
            raw = dict(title=f"Take {i}", artist="Band", source_type="upload", album="First Set")
            conn.execute(
                "INSERT INTO tracks(canonical_id,source_type) VALUES (?,'upload')", (video,)
            )
            conn.execute(
                """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
                   VALUES (?,'ytm',?,?)""",
                (video, video, json.dumps(raw)),
            )
            specs.append(
                dict(
                    ytm_id=video,
                    apple_id=f"i.copy{i}",
                    optional=True,
                    context="Editions",
                    inventory=dict(
                        title=f"Cut {i}",
                        album="First Set (Live)",
                        artist="Band",
                        duration_ms=None,
                        cloud="Uploaded",
                    ),
                )
            )
        items = review_pairs.make_items(conn, specs)
    root = settings.data_dir / "review-questions"
    root.mkdir(mode=0o700)
    path = root / "pairs.json"
    path.write_text(json.dumps(dict(version=1, items=items)))
    path.chmod(0o600)
    return path


def _body(rows, answer="link"):
    return dict(
        album_group=rows[0]["album_group"],
        answer=answer,
        items=[dict(id=q["id"], revision=q["revision"], previous=q["answer"]) for q in rows],
    )


def _undo(rows, before):
    prior = {q["id"]: q for q in before}
    request = _body(rows, None)
    for item in request["items"]:
        old = prior[item["id"]]
        item.update(previous=old["answer"], previous_revision=old["revision"])
    return request


def test_subset_atomic_undo_exceptions_and_existing_answers(client, saved, packet, monkeypatch):
    original = packet.read_bytes()
    db = _state(client)
    pending, first, second, third = client.get(_API).json()["items"]
    assert "album_group" not in pending
    group = first["album_group"]
    assert re.fullmatch("[a-f0-9]{64}", group)
    assert group == second["album_group"] == third["album_group"]
    prior_pair = _post(client, pending, "bind").json()["items"][0]
    # Save an exception individually, then apply one answer to the rest.
    exception = _post(client, second, "separate").json()["items"][2]
    path = packet.with_name("answers.json")
    prior = json.loads(path.read_bytes())["entries"]
    saves = []
    save = review_questions._save

    def count(root, answers):
        saves.append(len(answers.entries))
        save(root, answers)

    monkeypatch.setattr(review_questions, "_save", count)
    batch = _body([third, first])
    # Existing clients can still submit unanswered rows without a previous choice.
    for item in batch["items"]:
        del item["previous"]
    result = client.post(_ALBUM, json=batch).json()
    assert saves == [4]
    assert result == client.get(_API).json()
    assert (result["answered"], result["optional"], result["pending"]) == (4, 0, 0)
    current_pair, a, b, c = result["items"]
    assert current_pair == prior_pair and b == exception
    assert a["answer"] == c["answer"] == "link"
    assert a["album_group"] == c["album_group"] == group
    assert all(json.loads(path.read_bytes())["entries"][k] == v for k, v in prior.items())
    assert b"album_group" not in path.read_bytes()
    undone = client.post(_ALBUM, json=_undo([a, c], [third, first])).json()
    assert saves == [4, 4]
    assert [q["answer"] for q in undone["items"]] == ["bind", None, "separate", None]
    assert undone["items"][1]["revision"] != first["revision"]
    assert client.post(_ALBUM, json=batch).status_code == 409
    assert saves == [4, 4]
    updated = _post(client, undone["items"][1], "bind").json()["items"][1]
    assert updated["answer"] == "bind"
    assert packet.read_bytes() == original and _state(client) == db


def test_playback_from_answered_inventory_comparisons(client, packet):
    rows = client.get(_API).json()["items"]
    result = client.post(_ALBUM, json=_body(rows, "separate"))
    assert result.status_code == 200 and "TestVideo" not in result.text
    for i, row in enumerate(result.json()["items"]):
        response = client.get(f"{_API}/{row['id']}/listen/ytm")
        assert response.status_code == 302
        assert response.headers["location"] == f"https://music.youtube.com/watch?v=TestVideo0{i}"


def test_reject_invalid_requests_before_save(client, packet, monkeypatch):
    rows = client.get(_API).json()["items"]
    body = _body(rows)
    one, two, _ = body["items"]
    monkeypatch.setattr(review_questions, "_save", lambda *_: pytest.fail("unexpected save"))
    for invalid in (
        dict(answer="unsure"),
        dict(answer="keep"),
        dict(extra=True),
        dict(items=[]),
        dict(album_group="A" * 64),
        dict(items=[one, one]),
        dict(items=[dict(one, other=1)]),
        dict(items=[dict(one, id="spotify-" + one["id"])]),
        dict(items=[dict(one, revision="A" * 64)]),
        dict(items=[one, dict(two, previous="keep")]),
        dict(items=[one, dict(two, previous=False)]),
        dict(items=[one, dict(two, previous_revision="bad")]),
        dict(items=[one, dict(two, previous_revision=None)]),
        dict(items=[one, dict(two, previous_revision=two["revision"])]),
        dict(items=[dict(one, id=f"{i:064x}") for i in range(1001)]),
    ):
        assert client.post(_ALBUM, json=body | invalid).status_code == 422
    for stale in (
        dict(album_group="0" * 64),
        dict(answer=None),
        dict(items=[one, dict(two, id="0" * 64)]),
        dict(items=[one, dict(two, revision="0" * 64)]),
        dict(items=[one, dict(two, previous="unsure")]),
    ):
        assert client.post(_ALBUM, json=body | stale).status_code == 409
    assert not packet.with_name("answers.json").exists()


@pytest.mark.parametrize("previous", ["bind", "link", "separate"])
def test_mixed_batch_restores_each_choice_and_advances_revisions(client, packet, previous):
    first, _, third = client.get(_API).json()["items"]
    _post(client, first, previous)
    before = _post(client, third, "unsure").json()["items"]
    batch = _body(before[::-1], "bind")
    current = client.post(_ALBUM, json=batch).json()["items"]
    assert [q["answer"] for q in current] == ["bind"] * 3
    undo = _undo(current, before)
    result = client.post(_ALBUM, json=undo).json()
    assert result == client.get(_API).json()
    assert (result["answered"], result["optional"]) == (2, 1)
    restored = result["items"]
    assert [q["answer"] for q in restored] == [previous, None, "unsure"]
    for old, saved_row, new in zip(before, current, restored, strict=True):
        assert new == dict(old, revision=new["revision"])
        assert len({old["revision"], saved_row["revision"], new["revision"]}) == 3
    data = json.loads(packet.with_name("answers.json").read_bytes())
    assert data["version"] == 1
    assert sorted(v["counter"] for v in data["entries"].values()) == [2, 3, 3]
    assert all(set(v) == {"answer", "evidence", "counter"} for v in data["entries"].values())
    for replay in (batch, undo):
        assert client.post(_ALBUM, json=replay).status_code == 409
    assert _post(client, restored[2], "link").json()["items"][2]["answer"] == "link"


def test_missing_or_mismatched_previous_choice_refuses_whole_save(client, packet, monkeypatch):
    rows = client.get(_API).json()["items"]
    before = _post(client, rows[-1], "unsure").json()["items"]
    body = _body(before, "separate")
    last = body["items"][-1]
    del last["previous"]
    path = packet.with_name("answers.json")
    original = path.read_bytes()
    monkeypatch.setattr(review_questions, "_save", lambda *_: pytest.fail("unexpected save"))
    for fields in ({}, {"previous": None}, {"previous": "link"}):
        last.update(fields)
        assert client.post(_ALBUM, json=body).status_code == 409
        assert path.read_bytes() == original


def test_undo_requires_same_current_batch_choice(client, packet):
    before = client.get(_API).json()["items"]
    _post(client, before[0], "link")
    _post(client, before[1], "bind")
    a, b, c = _post(client, before[2], "unsure").json()["items"]
    path = packet.with_name("answers.json")
    original = path.read_bytes()
    for rows in ([a, b], [c]):
        assert client.post(_ALBUM, json=_undo(rows, before)).status_code == 409
        assert path.read_bytes() == original


def test_stale_or_forged_undo_never_partially_restores(client, packet, monkeypatch):
    initial = client.get(_API).json()["items"]
    before = _post(client, initial[-1], "unsure").json()["items"]
    current = client.post(_ALBUM, json=_body(before)).json()["items"]
    path = packet.with_name("answers.json")
    original = path.read_bytes()
    monkeypatch.setattr(review_questions, "_save", lambda *_: pytest.fail("unexpected save"))
    for fields in (
        {},
        {"previous_revision": None},
        {"previous_revision": "0" * 64},
        {"previous_revision": before[0]["revision"]},
        {"previous_revision": current[-1]["revision"]},
        {"previous_revision": initial[-1]["revision"], "previous": None},
        {"previous_revision": before[-1]["revision"], "previous": "bind"},
        {"previous_revision": before[-1]["revision"], "previous": None},
    ):
        undo = _undo(current, before)
        last = undo["items"][-1]
        del last["previous_revision"]
        last.update(fields)
        assert client.post(_ALBUM, json=undo).status_code == 409
        assert path.read_bytes() == original
    assert client.get(_API).json()["items"] == current


def test_single_retake_invalidates_undo_even_with_refreshed_current_revision(client, packet):
    before = client.get(_API).json()["items"]
    current = client.post(_ALBUM, json=_body(before)).json()["items"]
    retaken = _post(client, current[-1], "link").json()["items"]
    assert retaken[-1]["revision"] != current[-1]["revision"]
    for rows in (current, retaken):
        assert client.post(_ALBUM, json=_undo(rows, before)).status_code == 409
        assert client.get(_API).json()["items"] == retaken
    # The untouched subset can still be undone.
    result = client.post(_ALBUM, json=_undo(retaken[:2], before)).json()
    assert [q["answer"] for q in result["items"]] == [None, None, "link"]
    assert result["items"][-1] == retaken[-1]


def test_previously_cleared_answer_needs_its_latest_null_revision(client, packet):
    first = client.get(_API).json()["items"][0]
    answered = _post(client, first, "separate").json()["items"][0]
    cleared = _post(client, answered, None).json()["items"][0]
    current = client.post(_ALBUM, json=_body([cleared])).json()["items"][0]
    assert client.post(_ALBUM, json=_undo([current], [first])).status_code == 409
    undo = _undo([current], [cleared])
    del undo["items"][0]["previous"]
    restored = client.post(_ALBUM, json=undo).json()["items"][0]
    assert restored["answer"] is None
    assert restored["revision"] not in {first["revision"], cleared["revision"]}


def test_lock_and_failed_atomic_replace(client, settings, packet, monkeypatch):
    rows = client.get(_API).json()["items"]
    _post(client, rows[0], "unsure")
    path = packet.with_name("answers.json")
    before = path.read_bytes()
    body = _body(rows[1:], "bind")
    lock = try_acquire_job_lock(settings.data_dir)
    try:
        assert client.post(_ALBUM, json=body).status_code == 409
    finally:
        release_job_lock(lock)

    def broken(*args, **kwargs):
        raise OSError("private-error")

    monkeypatch.setattr(review_questions.os, "replace", broken)
    response = client.post(_ALBUM, json=body)
    assert response.status_code == 503 and "private-error" not in response.text
    assert path.read_bytes() == before and set(path.parent.iterdir()) == {packet, path}


@pytest.fixture
def comparisons(client, settings, packet, monkeypatch):
    with client.app.state.db.connect() as conn:
        rows, warnings = review_pairs.pairs(conn, settings.data_dir)
    assert len(rows) == 3 and not warnings
    rows.pop()
    monkeypatch.setattr(review_questions, "pairs", lambda *_: (rows, []))
    return rows


def test_group_metadata_never_changes_single_evidence(client, comparisons):
    first, second = comparisons
    comparisons.remove(second)
    (single,) = client.get(_API).json()["items"]
    assert "album_group" not in single
    answered = _post(client, single, "link").json()["items"][0]
    second["tracks"][0].update(album=" FIRST  set ", artist=" BAND ")
    second.update(context=" editions ")
    comparisons.insert(0, second)
    other, grouped = client.get(_API).json()["items"]
    assert grouped == dict(answered, album_group=other["album_group"])
    comparisons.reverse()
    assert client.get(_API).json()["items"] == [grouped, other]


def test_cannot_mix_two_valid_albums(client, comparisons, packet):
    for i, q in enumerate(comparisons.copy()):
        tracks = [dict(t, album="Different") for t in q["tracks"]]
        comparisons.append(dict(q, id=f"{i:064x}", tracks=tracks))
    a, b, c, d = client.get(_API).json()["items"]
    assert a["album_group"] == b["album_group"] != c["album_group"] == d["album_group"]
    assert client.post(_ALBUM, json=_body([a, b, d])).status_code == 409
    assert not packet.with_name("answers.json").exists()


def test_group_boundaries(client, comparisons):
    first, second = comparisons
    for key, value in (("optional", False), ("context", "Other")):
        original = second[key]
        second[key] = value
        assert all("album_group" not in q for q in client.get(_API).json()["items"])
        second[key] = original
    for side in range(2):
        for key, value in (
            ("artist", ""),
            ("artist", "Guest"),
            ("album", "First Set!"),
            ("label", "Another source"),
            ("provider", "spotify"),
        ):
            track = second["tracks"][side]
            original = track[key]
            track[key] = value
            assert all("album_group" not in q for q in client.get(_API).json()["items"])
            track[key] = original
    second["tracks"].append(dict(second["tracks"][1]))
    assert all("album_group" not in q for q in client.get(_API).json()["items"])
    second["tracks"].pop()
    for album in ("", "  ", "Unknown", "UNKNOWN   ALBUM", "Untitled"):
        for row in comparisons:
            row["tracks"][1]["album"] = album
        assert all("album_group" not in q for q in client.get(_API).json()["items"])


def test_guest_with_missing_art_preserves_same_artist_batch(client, comparisons):
    # Keep known pairs together without pulling in a different or uncredited artist.
    for i, artist in enumerate(("Guest", "Guest", "", "")):
        q = comparisons[0]
        tracks = [dict(t, artist=artist) for t in q["tracks"]]
        comparisons.append(dict(q, id=f"{i:064x}", tracks=tracks))
    first, second, a, b, unknown, other = client.get(_API).json()["items"]
    assert first["album_group"] == second["album_group"] != a["album_group"] == b["album_group"]
    assert "album_group" not in unknown and "album_group" not in other
    assert client.post(_ALBUM, json=_body([first, a])).status_code == 409


def test_compilation_requires_verified_cover_on_both_sides(client, settings, comparisons):
    comparisons[1]["tracks"][0]["artist"] = "Guest"
    folder = settings.data_dir / "review-questions" / "covers"
    folder.mkdir(mode=0o700)
    for side in range(2):
        data = b"\xff\xd8\xff" + bytes([side]) + b"\xff\xd9"
        digest = hashlib.sha256(data).hexdigest()
        path = folder / (digest + ".jpg")
        path.write_bytes(data)
        path.chmod(0o600)
        for q in comparisons:
            q["tracks"][side]["artwork_url"] = f"{_API}/covers/{digest}"
        if side == 0:
            assert all("album_group" not in q for q in client.get(_API).json()["items"])
    batch = _body(client.get(_API).json()["items"])
    path.write_bytes(b"corrupt")
    assert client.post(_ALBUM, json=batch).status_code == 409
    assert all("album_group" not in q for q in client.get(_API).json()["items"])
    path.write_bytes(data)
    assert client.post(_ALBUM, json=batch).status_code == 200
