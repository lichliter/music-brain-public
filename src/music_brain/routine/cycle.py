"""App health checks for the scheduled sync."""

import json
from typing import Any
from urllib.request import urlopen

_HEALTH_URL = "http://127.0.0.1:8000/api/health"


def _health() -> dict[str, Any]:
    try:
        with urlopen(_HEALTH_URL, timeout=5) as response:
            body = json.load(response)
    except Exception:
        return {"status": "unreachable"}
    return body if isinstance(body, dict) else {"status": "unreachable"}


def _health_allows_writes(body: dict[str, Any]) -> bool:
    return (
        body.get("status") == "ok"
        and body.get("db_ok") is True
        and body.get("read_only_mode") is False
    )
