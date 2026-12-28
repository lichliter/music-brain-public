"""Settings defaults and the read-only write guard."""

import pytest

from music_brain.config import ReadOnlyModeError, Settings, repo_root, require_writes_enabled


def test_catalog_search_delay_defaults_to_quarter_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MUSIC_BRAIN_CATALOG_SEARCH_DELAY_SECONDS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.catalog_search_delay_seconds == 0.25
    monkeypatch.setenv("MUSIC_BRAIN_CATALOG_SEARCH_DELAY_SECONDS", "0")
    assert Settings(_env_file=None).catalog_search_delay_seconds == 0


def test_read_only_defaults_to_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MUSIC_BRAIN_READ_ONLY", raising=False)
    monkeypatch.delenv("MUSIC_BRAIN_PUBLIC_URL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.read_only is True
    assert settings.public_url == "http://127.0.0.1:8000"
    assert settings.frontend_dist == repo_root() / "frontend" / "dist"


def test_derived_paths_and_stripped_public_url(tmp_path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        public_url="https://music.example/",
        _env_file=None,
    )
    assert settings.public_url == "https://music.example"
    assert settings.db_path == tmp_path / "data" / "music_brain.db"
    assert settings.secrets_dir == tmp_path / "data" / "secrets"
    assert settings.backups_dir == tmp_path / "data" / "backups"
    assert settings.spotify_redirect_uri == "https://music.example/auth/spotify/callback"


def test_env_prefix(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("MUSIC_BRAIN_READ_ONLY", "false")
    monkeypatch.setenv("MUSIC_BRAIN_PUBLIC_URL", "https://music.example/")
    monkeypatch.setenv("MUSIC_BRAIN_DATA_DIR", str(tmp_path))
    settings = Settings(_env_file=None)
    assert settings.read_only is False
    assert settings.public_url == "https://music.example"
    assert settings.db_path == tmp_path / "music_brain.db"


def test_require_writes_enabled_blocks_by_default() -> None:
    blocked = Settings(read_only=True, _env_file=None)
    with pytest.raises(ReadOnlyModeError, match="Read-only mode"):
        require_writes_enabled(blocked)
    require_writes_enabled(Settings(read_only=False, _env_file=None))
