"""Atomic 0600 JSON secrets for each music provider."""

import json
import os
import secrets as random_secrets
from pathlib import Path
from typing import Any

from music_brain.constants import CONCERT_PROVIDERS, PROVIDERS


def generation_of(data: dict[str, Any] | None) -> str | None:
    """Return the credential generation token, or None when the record has none.

    Legacy positive integer generations are normalized to a ``legacy:<n>`` token
    so existing credential files remain usable while new saves always issue
    unique random hex tokens.
    """
    if not isinstance(data, dict):
        return None
    value = data.get("generation")
    if isinstance(value, str) and value:
        return value
    if not isinstance(value, bool) and isinstance(value, int) and value >= 1:
        return f"legacy:{value}"
    return None


def next_generation(data: dict[str, Any] | None = None) -> str:
    """Return a unique, non-repeating credential generation identifier."""
    del data
    return random_secrets.token_hex(16)


def mask_identifier(value: str | None) -> str | None:
    """Preview a non-secret identifier. Short values are fully hidden."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) <= 8:
        return "••••"
    return f"{text[:4]}…{text[-4:]}"


class SecretsStore:
    """Per-provider JSON files inside a 0700 directory."""

    def __init__(self, secrets_dir: Path) -> None:
        self.secrets_dir = Path(secrets_dir)

    def ensure_dir(self) -> None:
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.secrets_dir, 0o700)

    def path_for(self, provider: str) -> Path:
        if provider not in PROVIDERS + CONCERT_PROVIDERS:
            raise ValueError(f"Unknown provider: {provider}")
        return self.secrets_dir / f"{provider}.json"

    def read(self, provider: str) -> dict[str, Any] | None:
        path = self.path_for(provider)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{provider} secrets file is not a JSON object")
        return data

    def write(self, provider: str, data: dict[str, Any]) -> None:
        self.ensure_dir()
        final = self.path_for(provider)
        tmp = self.secrets_dir / f".{provider}.{os.getpid()}.{random_secrets.token_hex(6)}.tmp"
        payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd: int | None = None
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            _write_all(fd, payload)
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
            os.chmod(final, 0o600)
        except Exception:
            if fd is not None:
                os.close(fd)
            if tmp.exists():
                tmp.unlink()
            raise

    def delete(self, provider: str) -> bool:
        path = self.path_for(provider)
        if path.is_file():
            path.unlink()
            return True
        return False

    def get_masked_summary(self, provider: str) -> dict[str, Any]:
        """Safe metadata only. Never includes tokens, secrets, cookies, or headers."""
        if provider not in PROVIDERS + CONCERT_PROVIDERS:
            raise ValueError(f"Unknown provider: {provider}")
        data = self.read(provider) or {}
        saved_at = data.get("saved_at") if isinstance(data.get("saved_at"), str) else None
        if provider in CONCERT_PROVIDERS:
            key = "api_key" if provider == "jambase" else "client_id"
            return {
                "configured": bool(data.get(key)),
                "saved_at": saved_at,
                "has_client_secret": bool(data.get("client_secret")),
            }
        if provider == "spotify":
            client_id = data.get("client_id")
            client_id_text = client_id if isinstance(client_id, str) else None
            return {
                "configured": bool(client_id_text and data.get("client_secret")),
                "has_client_id": bool(client_id_text),
                "client_id_preview": mask_identifier(client_id_text),
                "has_client_secret": bool(data.get("client_secret")),
                "has_refresh_token": bool(data.get("refresh_token")),
                "has_access_token": bool(data.get("access_token")),
                "expires_at": _optional_number(data.get("expires_at")),
                "saved_at": saved_at,
            }
        return {"configured": False}

def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while storing secrets")
        view = view[written:]


def _optional_number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None
