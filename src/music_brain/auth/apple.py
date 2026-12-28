"""Implement sign-in and account verification here. See auth.spotify."""

from music_brain.ingest.http import ConnectorNotIncluded


class AppleAuthExpired(Exception):
    """The service rejected the saved account."""


async def test_connection(store, db):
    raise ConnectorNotIncluded()
