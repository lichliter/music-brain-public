"""Implement sign-in and account verification here. See auth.spotify."""

from music_brain.ingest.http import ConnectorNotIncluded


class YtmAuthExpired(Exception):
    """The service rejected the saved account."""


class YtmRedirectError(Exception):
    """A connector refused a redirect."""


async def test_connection(store, db):
    raise ConnectorNotIncluded()
