"""Commit credential and account updates only if they were not rotated."""

from collections.abc import Callable
from typing import Any

from music_brain.db import Database, update_provider_account
from music_brain.locks import provider_lock
from music_brain.secrets_store import SecretsStore, generation_of


class CredentialsChanged(Exception):
    """Saved credentials were cleared or replaced during an in-flight request."""


async def run_if_current(
    *,
    provider: str,
    store: SecretsStore,
    expected_generation: str | None,
    commit: Callable[[dict[str, Any]], None],
) -> None:
    """Run ``commit`` only when the saved record is still ``expected_generation``."""
    async with provider_lock(provider):
        current = store.read(provider)
        if (
            not expected_generation
            or current is None
            or generation_of(current) != expected_generation
        ):
            raise CredentialsChanged()
        commit(current)


async def update_account_if_current(
    *,
    provider: str,
    store: SecretsStore,
    db: Database,
    expected_generation: str | None,
    **fields: object,
) -> bool:
    """Update ``provider_accounts`` unless credentials were cleared or rotated."""
    async with provider_lock(provider):
        current = store.read(provider)
        if (
            not expected_generation
            or current is None
            or generation_of(current) != expected_generation
        ):
            return False
        with db.transaction() as conn:
            update_provider_account(conn, provider, **fields)
        return True


def read_auth_status(db: Database, provider: str) -> str:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT auth_status FROM provider_accounts WHERE provider = ?",
            (provider,),
        ).fetchone()
    if row is None:
        return "unconfigured"
    return str(row["auth_status"])
