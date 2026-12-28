"""Runtime settings and the hard read-only guard."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def repo_root() -> Path:
    """Repository root when this file lives at src/music_brain/config.py."""
    return Path(__file__).resolve().parents[2]


def default_frontend_dist() -> Path:
    return repo_root() / "frontend" / "dist"


class ReadOnlyModeError(Exception):
    """A remote write was attempted while read-only mode is on."""


class Settings(BaseSettings):
    """Environment-backed settings. Read-only mode defaults to on."""

    model_config = SettingsConfigDict(
        env_prefix="MUSIC_BRAIN_",
        env_file=".env",
        extra="ignore",
    )

    data_dir: Path = Path("./data")
    public_url: str = "http://127.0.0.1:8000"
    read_only: bool = True
    catalog_search_delay_seconds: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    max_live_backups: int = Field(default=10, ge=1)
    max_audit_backups: int = Field(default=3, ge=1)
    frontend_dist: Path = Field(default_factory=default_frontend_dist)

    @field_validator("public_url", mode="before")
    @classmethod
    def strip_trailing_slash(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().rstrip("/")
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "music_brain.db"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def spotify_redirect_uri(self) -> str:
        return f"{self.public_url}/auth/spotify/callback"


def require_writes_enabled(settings: Settings) -> None:
    """Refuse remote writes and deletes while read-only mode is active.

    Local credential storage is not a remote write and does not call this.
    Later phases must call it before any provider mutation.
    """
    if settings.read_only:
        raise ReadOnlyModeError(
            "Read-only mode is active. Remote writes and deletes are disabled."
        )


_cached: Settings | None = None


def get_settings() -> Settings:
    global _cached
    if _cached is None:
        _cached = Settings()
    return _cached
