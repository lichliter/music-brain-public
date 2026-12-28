"""Install an httpx mock transport on a provider client factory."""

from collections.abc import Callable

import httpx
import pytest

Handler = Callable[[httpx.Request], httpx.Response]


def install_mock(monkeypatch: pytest.MonkeyPatch, module: object, handler: Handler) -> None:
    transport = httpx.MockTransport(handler)

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport, timeout=30.0, follow_redirects=True)

    monkeypatch.setattr(module, "client_factory", factory)
