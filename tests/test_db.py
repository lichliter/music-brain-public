"""Per-connection SQLite access."""

import asyncio
import sqlite3
import threading
from pathlib import Path

import httpx

from music_brain.app import create_app
from music_brain.config import Settings
from music_brain.db import init_db


def test_connection_cannot_cross_threads(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")
    with db.connect() as conn:
        errors: list[BaseException] = []

        def other() -> None:
            try:
                conn.execute("SELECT 1")
            except sqlite3.ProgrammingError as exc:
                errors.append(exc)

        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
        assert errors
        assert "thread" in str(errors[0]).lower()


def test_concurrent_transactions_commit_independent_rows(tmp_path: Path) -> None:
    db = init_db(tmp_path / "music_brain.db")

    def write(index: int) -> None:
        with db.transaction() as conn:
            conn.execute("INSERT INTO tracks (canonical_id) VALUES (?)", (f"t{index}",))

    threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with db.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    assert count == 8


async def test_concurrent_status_requests(tmp_path: Path, monkeypatch) -> None:
    for name in (
        "MUSIC_BRAIN_DATA_DIR",
        "MUSIC_BRAIN_FRONTEND_DIST",
        "MUSIC_BRAIN_PUBLIC_URL",
        "MUSIC_BRAIN_READ_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(
        data_dir=tmp_path / "data",
        public_url="http://127.0.0.1:8000",
        read_only=True,
        frontend_dist=tmp_path / "dist",
        _env_file=None,
    )
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            responses = await asyncio_gather(http)
    assert [response.status_code for response in responses] == [200] * 8
    assert not hasattr(application.state, "conn")


async def asyncio_gather(http: httpx.AsyncClient) -> list[httpx.Response]:
    return list(await asyncio.gather(*[http.get("/api/status") for _ in range(8)]))
