"""Strip credentials from objects before they are stored or returned."""

import re
from typing import Any

_KEY_MARKERS = re.compile(r"token|secret|cookie|authorization|password|sapisid")
_NON_SECRET_KEYS = frozenset({"token_type", "tokentype"})


def bad_key(key: str) -> bool:
    folded = key.lower().replace("_", "").replace("-", "")
    if folded in _NON_SECRET_KEYS:
        return False
    return _KEY_MARKERS.search(folded) is not None


def collect_secret_strings(payloads: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for payload in payloads:
        _walk(payload, found, sensitive=False)
    unique: list[str] = []
    seen: set[str] = set()
    for value in found:
        if len(value) < 8 or value in seen:
            continue
        seen.add(value)
        unique.append(value)
    return unique


def scrub(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if bad_key(name):
                continue
            cleaned[name] = scrub(item, secrets)
        return cleaned
    if isinstance(value, list):
        return [scrub(item, secrets) for item in value]
    if isinstance(value, str):
        text = value
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, "[redacted]")
        return text
    if isinstance(value, bool) or value is None or isinstance(value, int | float):
        return value
    return _redact_text(str(value), secrets)


_PROVIDER_FAILURES = {
    "spotify": "Spotify read-only pull failed.",
    "apple": "Apple Music read-only pull failed.",
    "ytm": "YouTube Music read-only pull failed.",
}
AUDIT_FAILED = "Audit run failed."


def provider_failure_message(provider: str) -> str:
    """Fixed public text for one provider. Exception strings are never copied."""
    return _PROVIDER_FAILURES.get(provider, AUDIT_FAILED)


def assert_clean(value: Any, secrets: list[str]) -> None:
    raw = _flatten(value)
    for secret in secrets:
        if secret and secret in raw:
            raise ValueError("Backup still contained credential material.")


def _walk(value: Any, found: list[str], *, sensitive: bool) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_str = str(key)
            child_sensitive = sensitive or bad_key(key_str)
            if child_sensitive and isinstance(item, str):
                found.append(item)
                if "cookie" in key_str.lower():
                    for part in item.split(";"):
                        piece = part.strip()
                        if "=" in piece:
                            _, cookie_val = piece.split("=", 1)
                            cookie_val = cookie_val.strip()
                            if len(cookie_val) >= 8:
                                found.append(cookie_val)
            else:
                _walk(item, found, sensitive=child_sensitive)
    elif isinstance(value, list):
        for item in value:
            _walk(item, found, sensitive=sensitive)
    elif sensitive and isinstance(value, str):
        found.append(value)


def _flatten(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(_flatten(item) for item in value.values())
    if isinstance(value, list):
        return " ".join(_flatten(item) for item in value)
    return "" if value is None else str(value)


def _redact_text(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "[redacted]")
    return text
