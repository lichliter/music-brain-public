"""Fixtures. Provider HTTP clients are blocked unless a test installs a mock."""

import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from threading import Lock

import httpx
import pytest
from fastapi.testclient import TestClient

from music_brain import db, preview, spotify_budget
from music_brain.auth import spotify
from music_brain.config import Settings

_real_init_db = db.init_db
_template: Path | None = None
_init_lock = Lock()


def _init_test_db(db_path: Path) -> db.Database:
    path = Path(db_path)
    template = _template
    if template is None or not path.resolve().is_relative_to(template.parent):
        return _real_init_db(path)

    with _init_lock:
        if (
            (path.exists() and path.stat().st_size)
            or path.is_symlink()
            or any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))
        ):
            return _real_init_db(path)

        if not template.exists():
            with tempfile.TemporaryDirectory(dir=template.parent) as staging:
                staged = Path(staging) / "template.db"
                with _real_init_db(staged).connect() as conn:
                    result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    assert tuple(result) == (0, 0, 0)
                staged.replace(template)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(template, path)
        return db.Database(path)


def pytest_configure(config: pytest.Config) -> None:
    # Install before collection so direct imports also see the wrapper.
    patch = pytest.MonkeyPatch()

    def _restore() -> None:
        patch.undo()
        if (app := sys.modules.get("music_brain.app")) and getattr(
            app, "init_db", None
        ) is _init_test_db:
            app.init_db = _real_init_db

    config.add_cleanup(_restore)
    patch.setattr(db, "init_db", _init_test_db)
    if app := sys.modules.get("music_brain.app"):
        patch.setattr(app, "init_db", _init_test_db)


@pytest.fixture
def small_spotify_budget(monkeypatch):
    """The scenarios about Spotify's budget are written for these sizes, not for today's."""
    monkeypatch.setattr(spotify_budget, "LIMIT", 240)
    monkeypatch.setattr(spotify_budget, "READS", 500)
    monkeypatch.setattr(spotify_budget, "SEARCHES", 500)


@pytest.fixture(scope="session", autouse=True)
def _test_sqlite(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.getbasetemp().resolve()
    template = root / "template.db"
    connect = sqlite3.connect

    def fast_connect(database, *args, **kwargs):
        # Include raw backup and rehearsal connections, which bypass Database.
        conn = connect(database, *args, **kwargs)
        if (
            not kwargs.get("uri")
            and isinstance(database, Path)
            and database.resolve().is_relative_to(root)
        ):
            try:
                conn.execute("PRAGMA synchronous=OFF")
            except Exception:
                conn.close()
                raise
        return conn

    with pytest.MonkeyPatch.context() as patch:
        # Keep routine rehearsals (TemporaryDirectory) inside this worker's root too.
        patch.setattr(tempfile, "tempdir", str(root))
        patch.setattr(sqlite3, "connect", fast_connect)
        try:
            yield template
        finally:
            template.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _use_template(
    request: pytest.FixtureRequest, _test_sqlite: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.path.name != "test_schema.py":
        monkeypatch.setattr(sys.modules[__name__], "_template", _test_sqlite)


def _live_http_blocked() -> httpx.AsyncClient:
    raise RuntimeError("Live HTTP is disabled in tests")


@pytest.fixture(autouse=True)
def _isolate_providers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with spotify._state_lock:
        spotify._pending_states.clear()
    monkeypatch.setattr(preview, "client_factory", _live_http_blocked)
    monkeypatch.setattr(spotify, "client_factory", _live_http_blocked)
    yield
    with spotify._state_lock:
        spotify._pending_states.clear()


@pytest.fixture
def settings(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    for name in (
        "MUSIC_BRAIN_DATA_DIR",
        "MUSIC_BRAIN_FRONTEND_DIST",
        "MUSIC_BRAIN_PUBLIC_URL",
        "MUSIC_BRAIN_READ_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    return Settings(
        data_dir=tmp_path / "data",
        public_url="http://127.0.0.1:8000",
        read_only=True,
        frontend_dist=tmp_path / "dist",
        _env_file=None,
    )


@pytest.fixture
def new_client(settings: Settings) -> Iterator[TestClient]:
    from music_brain.app import create_app

    application = create_app(settings)
    with TestClient(application, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def client(new_client: TestClient) -> TestClient:
    from music_brain.constants import PROVIDERS
    from music_brain.playlist_sync import likes
    from music_brain.playlist_sync.model import CopyState

    with new_client.app.state.db.transaction() as conn:
        likes.save(conn, {}, {p: CopyState(likes.LIKES, []) for p in PROVIDERS})
    return new_client
