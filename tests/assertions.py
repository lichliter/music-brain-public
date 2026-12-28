"""Helpers that keep secret material out of API payloads."""

import json
from typing import Any

FORBIDDEN_KEYS = {
    "access_token",
    "authorization",
    "client_secret",
    "cookie",
    "cookies",
    "developer_token",
    "headers",
    "media_user_token",
    "refresh_token",
    "sapisid",
}


def assert_public(payload: object, *secrets: str) -> None:
    raw = json.dumps(payload)
    for secret in secrets:
        assert secret not in raw
    assert set(_keys(payload)).isdisjoint(FORBIDDEN_KEYS)


def _keys(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.append(str(key))
            found.extend(_keys(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_keys(item))
    return found
