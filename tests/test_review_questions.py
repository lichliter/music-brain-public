"""Synthetic observations only. No owner decision may affect a library or sync plan."""

import hashlib
import json
import os
import stat

import pytest

from music_brain.locks import release_job_lock, try_acquire_job_lock
from music_brain.matching import review_pairs, review_questions

_API = "/api/review-questions"


@pytest.fixture
def saved(monkeypatch):
    # One pending question alongside any optional pairs installed by the test.
    track = dict(provider="ytm", artist="Artist", title="Title", album="Album",
                 duration_ms=100000, artwork_url=None, url=None, label=None)
    pair = dict(id="pending", kind="recording", optional=False, context=None,
                tracks=[track, dict(track, provider="apple")], _pin="private-input")
    pairs = review_questions.pairs

    def questions(*args):
        rows, warnings = pairs(*args)
        return [pair, *rows], warnings

    monkeypatch.setattr(review_questions, "pairs", questions)
    return pair


def _post(client, question, answer, **extra):
    return client.post(
        f"{_API}/{question['id']}/answer",
        json=dict(answer=answer, revision=question["revision"], **extra),
    )


def _state(client):
    with client.app.state.db.connect() as conn:
        return list(conn.iterdump())


def test_api_and_technical_status(client, saved, settings):
    assert client.get("/api/status").headers["X-Music-Brain-Review-Questions"] == "1"
    before = _state(client)
    inbox = client.get(_API).json()
    assert inbox["warnings"] == []
    assert inbox["pending"] == 1 and inbox["optional"] == inbox["answered"] == 0
    assert inbox["observed_at"] is None and not inbox["held_playlists"]
    question, = inbox["items"]
    assert question["kind"] == "recording" and question["optional"] is False
    assert question["answer"] is None
    for hidden in ("private-id", "private-input", "_pin", "hidden-reason", "canonical_id"):
        assert hidden not in json.dumps(inbox)
    assert client.get(_API + "?summary=true").json() == dict(inbox, items=[], held_playlists=[])
    assert not (settings.data_dir / "review-questions").exists()
    assert _state(client) == before


def test_private_edit_undo_and_stability(client, saved, settings):
    before = _state(client)
    first, = client.get(_API).json()["items"]
    assert _post(client, first, "remove").status_code == 422
    assert _post(client, first, "link", unsafe="arbitrary").status_code == 422
    invalid = _post(client, first, "arbitrary")
    assert invalid.status_code == 422 and "arbitrary" not in invalid.text
    assert client.post(f"{_API}/{first['id']}/answer", json={"revision": "x"}).status_code == 422
    lock = try_acquire_job_lock(settings.data_dir)
    try:
        assert _post(client, first, "link").status_code == 409
    finally:
        release_job_lock(lock)

    updated = _post(client, first, "link").json()
    assert updated["answered"] == 1 and updated["pending"] == 0
    second, = updated["items"]
    assert second["answer"] == "link" and second["revision"] != first["revision"]
    assert _post(client, first, "link").status_code == 409
    path = settings.data_dir / "review-questions" / "answers.json"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["version"] == 1
    assert "Title" not in path.read_text() and "private-input" not in path.read_text()
    assert _state(client) == before

    assert client.get(_API).json()["items"] == [second]
    third, = _post(client, second, "separate").json()["items"]
    fourth, = _post(client, third, "unsure").json()["items"]
    assert third["answer"] == "separate" and fourth["answer"] == "unsure"
    undone, = _post(client, fourth, None).json()["items"]
    assert undone["answer"] is None and undone["revision"] != first["revision"]
    assert _post(client, first, "link").status_code == 409


def test_recording_choices_private_pins_and_counts(client, saved, monkeypatch):
    track = dict(provider="apple", artist="Artist", title="Title", album="Album",
                 duration_ms=100000, artwork_url=None, url=None, label=None)
    pair = dict(id="example", kind="recording", optional=True, context="Editions",
                tracks=[track, dict(track, provider="ytm")], _pin="private-input")
    monkeypatch.setattr(review_questions, "pairs", lambda *_: ([saved, pair], ["Check covers."]))
    first = client.get(_API).json()
    assert "private-input" not in json.dumps(first)
    assert first["warnings"] == ["Check covers."]
    assert first["pending"] == first["optional"] == 1
    pending, current = first["items"]
    assert _post(client, current, "remove").status_code == 422
    for answer in ("bind", "link", "separate", "unsure", None):
        inbox = _post(client, current, answer).json()
        assert inbox["pending"] == 1 and inbox["optional"] == int(answer is None)
        assert inbox["answered"] == int(answer is not None)
        assert inbox["items"][0] == pending
        current = inbox["items"][1]
        assert current["answer"] == answer
        assert client.get(_API + "?summary=true").json() == dict(inbox, items=[], held_playlists=[])
    answered = _post(client, current, "link").json()["items"][1]
    pair["_pin"] = "changed"
    assert _post(client, answered, "bind").status_code == 409
    assert client.get(_API).json()["items"][1]["answer"] is None


@pytest.mark.parametrize("condition", [
    "file_link", "dir_link", "hard_link", "bad_file_mode", "bad_dir_mode", "damaged", "duplicate",
])
def test_unsafe_answers_are_never_overwritten(client, saved, settings, condition):
    first, = client.get(_API).json()["items"]
    current, = _post(client, first, "link").json()["items"]
    path = settings.data_dir / "review-questions" / "answers.json"
    if condition == "dir_link":
        target = path.parent.rename(settings.data_dir / "elsewhere")
        path.parent.symlink_to(target)
    elif condition == "file_link":
        path.symlink_to(path.rename(settings.data_dir / "elsewhere"))
    elif condition == "hard_link":
        (settings.data_dir / "elsewhere").hardlink_to(path)
    elif condition == "bad_file_mode":
        path.chmod(0o644)
    elif condition == "bad_dir_mode":
        path.parent.chmod(0o755)
    elif condition == "damaged":
        path.write_text("private-broken-input")
    else:
        path.write_text('{"version":1,"version":1,"entries":{}}')
    before = path.read_bytes()
    inbox = client.get(_API).json()
    assert inbox["warnings"] and not inbox["items"]
    summary = client.get(_API + "?summary=true")
    assert summary.json()["held_playlists"] == [] and "Morning" not in summary.text
    response = _post(client, current, "separate")
    assert response.status_code == 503 and path.read_bytes() == before
    for hidden in ("private-broken-input", str(path)):
        assert hidden not in response.text and hidden not in json.dumps(inbox)


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_publish_preserves_previous_answers(client, saved, settings, monkeypatch, operation):
    first, = client.get(_API).json()["items"]
    current, = _post(client, first, "separate").json()["items"]

    def broken(*args, **kwargs):
        raise OSError("private-error")

    monkeypatch.setattr(review_questions.os, operation, broken)
    failed = _post(client, current, "link")
    assert failed.status_code == 503 and "private-error" not in failed.text
    assert failed.json()["detail"] == "Private review answers are unavailable."
    assert client.get(_API).json()["items"] == [current]
    path = settings.data_dir / "review-questions"
    assert list(path.iterdir()) == [path / "answers.json"]


def test_directory_sync_failure_requires_rechecking_answer(client, saved, monkeypatch):
    first, = client.get(_API).json()["items"]
    current, = _post(client, first, "separate").json()["items"]
    fsync = os.fsync

    def broken(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("private-error")
        fsync(fd)

    monkeypatch.setattr(review_questions.os, "fsync", broken)
    failed = _post(client, current, "link")
    assert failed.status_code == 503 and "private-error" not in failed.text
    assert "Reload" in failed.json()["detail"]
    updated, = client.get(_API).json()["items"]
    assert updated["answer"] == "link" and updated["revision"] != current["revision"]
    assert _post(client, current, "separate").status_code == 409


def test_verified_pairs_keep_independent_revisions(client, saved, settings):
    cover = _install_cover(settings, b"\xff\xd8\xffsynthetic\xff\xd9")
    with client.app.state.db.transaction() as conn:
        for cid, provider, catalog, source in (
            ("first", "ytm", "hiddenVideo", "upload"), ("second", "apple", "123456", "catalog")
        ):
            conn.execute(
                "INSERT INTO tracks(canonical_id,display_title,source_type) VALUES(?, 'Tune', ?)",
                (cid, source),
            )
            conn.execute(
                """INSERT INTO track_provider_map(canonical_id,provider,catalog_id,raw_json)
                   VALUES(?,?,?,?)""",
                (cid, provider, catalog, json.dumps(dict(source_type=source, title="Tune"))),
            )
        item = review_pairs.make_item(
            conn, ytm_id="hiddenVideo", apple_id="123456", optional=True, context=None,
            covers=[cover.stem, None],
        )
    path = settings.data_dir / "review-questions" / "pairs.json"
    path.write_text(json.dumps(dict(version=1, items=[item])))
    path.chmod(0o600)
    before = _state(client)
    response = client.get(_API)
    assert item["pin"] not in response.text and "hiddenVideo" not in response.text
    pending, pair = response.json()["items"]
    assert pair["kind"] == "recording" and pair["tracks"][0]["url"] is None
    assert client.get(pair["tracks"][0]["artwork_url"]).content == cover.read_bytes()
    assert _post(client, pair, "separate").status_code == 200
    updated = _post(client, pending, "link").json()
    assert updated["answered"] == 2 and updated["pending"] == updated["optional"] == 0
    assert _state(client) == before
    assert client.get(_API).json() == updated
    path.write_text("malformed")
    partial = client.get(_API).json()
    assert partial["warnings"] and partial["items"] == updated["items"][:1]
    assert _post(client, updated["items"][1], "link").status_code == 409


def _install_cover(settings, data):
    root = settings.data_dir / "review-questions"
    root.mkdir(mode=0o700)
    covers = root / "covers"
    covers.mkdir(mode=0o700)
    path = covers / (hashlib.sha256(data).hexdigest() + ".jpg")
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def test_private_cover_by_digest(client, settings):
    data = b"\xff\xd8\xff" + b"x" * (128 * 1024 - 5) + b"\xff\xd9"
    path = _install_cover(settings, data)
    prefix = _API + "/covers/"
    response = client.get(prefix + path.stem)
    assert response.status_code == 200 and response.content == data
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"].startswith("private")
    for bad in ("", path.name, path.stem.upper(), "a"*64, "a"*63, "g"*64, path.stem + "/"):
        invalid = client.get(prefix + bad)
        assert invalid.status_code == 404 and "Location" not in invalid.headers
        assert invalid.json() == {"detail": "Cover not found."}


@pytest.mark.parametrize("condition", [
    "opening", "ending", "size", "digest", "file_mode", "root_mode", "covers_mode",
    "link", "hardlink", "covers_link", "root_link", "owner",
])
def test_reject_unverified_cover(client, settings, monkeypatch, condition):
    data = b"\xff\xd8\xffsynthetic\xff\xd9"
    if condition == "opening":
        data = b"not-a-jpeg" + data
    elif condition == "ending":
        data += b"trailing"
    elif condition == "size":
        data = data[:3] + b"x" * (128 * 1024) + data[-2:]
    path = _install_cover(settings, data)
    if condition == "digest":
        path.write_bytes(data.replace(b"synthetic", b"changed"))
    elif condition == "file_mode":
        path.chmod(0o644)
    elif condition == "root_mode":
        path.parent.parent.chmod(0o755)
    elif condition == "covers_mode":
        path.parent.chmod(0o755)
    elif condition == "link":
        path.symlink_to(path.rename(settings.data_dir / "elsewhere"))
    elif condition == "hardlink":
        (settings.data_dir / "elsewhere").hardlink_to(path)
    elif condition in ("covers_link", "root_link"):
        directory = path.parent if condition == "covers_link" else path.parent.parent
        directory.symlink_to(directory.rename(settings.data_dir / "elsewhere"))
    elif condition == "owner":
        monkeypatch.setattr(review_questions.os, "geteuid", lambda: -1)
    response = client.get(_API + "/covers/" + path.stem)
    assert response.status_code == 404 and response.json() == {"detail": "Cover not found."}


def test_last_checked_reads_playlist_sync_receipt_even_while_a_new_playlist_waits(client, settings):
    with client.app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO playlists (playlist_id, name, sync_mode) "
            "VALUES ('pl1', 'Mine', 'two_way')"
        )
        conn.execute(
            "INSERT INTO playlist_provider_map "
            "(playlist_id, provider, provider_playlist_id, is_owner, is_collaborative) "
            "VALUES ('pl1', 'spotify', 'sp1', 1, 0)"
        )
        conn.execute(
            "INSERT INTO playlist_sync_state (playlist_id, desired_json, adopted_at, updated_at) "
            "VALUES ('pl1', '{}', '2030-02-21T00:00:00Z', '2030-02-21T00:00:00Z')"
        )

    # No routine-sync/ directory and no playlist-sync receipt yet: no warning banner.
    inbox = client.get(_API).json()
    assert inbox["warnings"] == []
    assert inbox["observed_at"] is None
    assert inbox["held_playlists"] == []

    # A worked playlist-sync receipt supplies observed_at even with a broken routine-sync/ dir.
    bad_routine = settings.data_dir / "routine-sync" / "day-20300221T000000Z"
    bad_routine.mkdir(parents=True, exist_ok=True)
    (bad_routine / "receipt.json").write_text('{"execution":"refused","blockers":["paused_auth"]}')

    ps_dir = settings.data_dir / "playlist-sync" / "20300225T120000.123456Z-routine"
    ps_dir.mkdir(parents=True, exist_ok=True)
    (ps_dir / "receipt.json").write_text('{"status":"applied"}')

    inbox = client.get(_API).json()
    assert inbox["warnings"] == []
    assert inbox["observed_at"] == "2030-02-25T12:00:00.123456Z"
    assert inbox["held_playlists"] == []

    # Adding an unadopted eligible playlist must not bring back a stale warning.
    with client.app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO playlists (playlist_id, name, sync_mode) "
            "VALUES ('pl2', 'New', 'two_way')"
        )
        conn.execute(
            "INSERT INTO playlist_provider_map "
            "(playlist_id, provider, provider_playlist_id, is_owner, is_collaborative) "
            "VALUES ('pl2', 'spotify', 'sp2', 1, 0)"
        )
    inbox = client.get(_API).json()
    assert inbox["warnings"] == []
    assert inbox["observed_at"] == "2030-02-25T12:00:00.123456Z"
