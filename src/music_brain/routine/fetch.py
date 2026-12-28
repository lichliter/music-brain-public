"""Fresh library lists."""

from collections.abc import Awaitable, Callable
from typing import Any

from music_brain.config import Settings
from music_brain.db import Database
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProviderAuthExpired,
    read_providers,
    request_error_details,
)
from music_brain.routine.inventory import RemoteEntry
from music_brain.secrets_store import SecretsStore
from music_brain.sync.writers import (
    WRITERS,
    SpotifyInventoryError,
    Writer,
    provider_clients,
)


def error_info(exc: BaseException) -> dict[str, Any]:
    """Fixed fields only. Exception text can echo a request URL."""
    if isinstance(exc, SpotifyInventoryError):
        return {"error": "ProviderIngestionError", "reason": exc.reason, **exc.counts}
    name = "ProviderAuthExpired" if isinstance(exc, ProviderAuthExpired) else type(exc).__name__
    info: dict[str, Any] = {"error": name}
    if isinstance(exc, ProviderAuthExpired) and exc.generation is None:
        info["unverified_auth"] = True
    status, retry_after = request_error_details(exc)
    if status is not None:
        info["status"] = status
    if retry_after is not None:
        info["retry_after"] = retry_after
    return info


async def _read[T](
    writers: dict[str, Writer],
    one: Callable[[str], Awaitable[T]],
) -> tuple[dict[str, T], dict[str, dict[str, Any]]]:
    results = await read_providers(writers, one)
    fresh = {}
    errors = {}
    for provider, result in results.items():
        if isinstance(result, Exception):
            errors[provider] = error_info(result)
            continue
        try:
            # A faster provider's credentials may have changed while another was reading.
            writers[provider].guard()
        except Exception as exc:
            errors[provider] = error_info(exc)
        else:
            fresh[provider] = result
    return fresh, errors


@provider_clients()
async def list_libraries(
    settings: Settings,
    db: Database,
    store: SecretsStore,
    *,
    skip: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, RemoteEntry]], dict[str, dict[str, Any]]]:
    """One playlist list per provider. A failure does not invent an empty library.

    ``skip`` is auth or cooldown already known from the account row. Those
    providers are not contacted.
    """
    held = skip or {}
    writers = {
        provider: writer(settings, db, store)
        for provider, writer in WRITERS.items()
        if provider not in held
    }

    async def one(provider: str):
        writer = writers[provider]
        if provider == "spotify":
            me = (await writer.http("GET", "/v1/me"))["id"]
            if not me:
                raise RuntimeError("Spotify did not return an account id.")
            rows = await writer.pages("/v1/me/playlists?limit=50", "items")
            found = {}
            for row in rows:
                remote_id = row.get("id")
                owner_id = (row.get("owner") or {}).get("id")
                if not isinstance(remote_id, str) or not remote_id:
                    continue
                found[remote_id] = RemoteEntry(
                    provider,
                    remote_id,
                    _name(row.get("name")),
                    owner_id == me,
                    bool(row.get("collaborative", False)),
                    description=_name(row.get("description")),
                )
            return found
        raise ConnectorNotIncluded()

    remote, errors = await _read(writers, one)
    for provider, reason in held.items():
        if provider in WRITERS:
            errors[provider] = {"error": reason}
    return remote, errors


def _name(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
