"""Read-only HTTP helpers. Every provider call is a GET and never follows redirects."""

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

MAX_RETRIES = 3
MAX_RETRY_SLEEP_SECONDS = 5.0
MAX_RETRY_WAIT_BUDGET = 30.0
MAX_PAGES = 500

ProgressCb = Callable[[str, str], Any] | None


class UnsafeUrlError(Exception):
    """A pagination URL left the provider host."""


class ProviderRequestError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        auth: bool = False,
        retry_after: float | None = None,
        quota_exceeded: bool = False,
    ) -> None:
        self.status = status
        self.auth = auth
        self.retry_after = retry_after
        self.quota_exceeded = quota_exceeded
        self.request_generation: str | None = None
        super().__init__(message)


class ConnectorNotIncluded(ProviderRequestError):
    """An unavailable service supplies no membership evidence or write receipt."""

    def __init__(self) -> None:
        super().__init__("This connector is not included.")


class ProviderIngestionError(ProviderRequestError):
    """Pagination stopped early or a page was not a list. Partial catalogs are not returned."""


class ProviderAuthExpired(ProviderRequestError):
    """Authentication failed for the credential generation captured before the request."""

    def __init__(self, *, generation: str | None, status: int | None = 401) -> None:
        self.generation = generation
        super().__init__("Authentication expired.", status=status, auth=True)

    @classmethod
    def after_401(cls, generation: str | None, failure: Exception) -> "ProviderAuthExpired":
        """An unsuccessful refresh or replay leaves the first 401 unresolved."""
        if isinstance(failure, ProviderRequestError) and failure.status == 429:
            # Keep the hold as well as the pause. Rate limiting cannot establish
            # that a newly issued credential needs to be reconnected.
            error = cls(generation=None, status=429)
            error.retry_after = failure.retry_after
            error.quota_exceeded = failure.quota_exceeded
            return error
        if isinstance(failure, ProviderRequestError) and failure.status in (401, 403):
            return cls(generation=generation, status=failure.status)
        # A temporary outage does not establish credential expiry either.
        return cls(generation=None)


_TRANSIENT_STATUSES = frozenset({408, 500, 502, 503, 504})


def is_transient_provider_error(exc: ProviderRequestError) -> bool:
    """Individual playlists may be unavailable. Terminal 429s must stop the provider."""
    return exc.status is None or exc.status in _TRANSIENT_STATUSES


async def bounded_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def run_blocking[T](call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Hold the caller's locks and session until an in-flight worker has stopped."""
    worker = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        pending = asyncio.gather(worker, return_exceptions=True)
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                # A second cancellation cannot stop code already running in a thread.
                continue
        raise


async def read_providers[T](
    providers: Iterable[str], read: Callable[[str], Awaitable[T]]
) -> dict[str, T | Exception]:
    """Overlap providers, preserve input order, and settle every task before returning."""

    async def one(provider: str) -> T | Exception:
        try:
            return await read(provider)
        except Exception as exc:
            return exc

    tasks = {p: asyncio.create_task(one(p)) for p in dict.fromkeys(providers)}
    try:
        results = await asyncio.gather(*tasks.values())
    except BaseException:
        # A cancelled child can leave gather's siblings running against closing clients.
        for task in tasks.values():
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        raise
    return dict(zip(tasks, results, strict=True))


def quota_exceeded(response: httpx.Response) -> bool:
    """Recognize Spotify's quota signal without retaining provider error text."""
    if response.status_code != 429:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED"


def rate_limited(raw: str | None, *, exhausted: bool = False) -> ProviderRequestError:
    return ProviderRequestError(
        "Provider returned HTTP 429.",
        status=429,
        retry_after=optional_retry_after(raw),
        quota_exceeded=exhausted,
    )


def request_error_details(exc: BaseException) -> tuple[int | None, float | None]:
    """Extract safe fields from provider, requests and httpx errors."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(response, "status_code", None)
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    delay = getattr(exc, "retry_after", None)
    if isinstance(delay, int | float) and not isinstance(delay, bool):
        if math.isfinite(delay) and delay >= 0:
            return status, delay
    if status == 429:
        headers = getattr(response, "headers", {}) or {}
        raw = headers.get("retry-after", headers.get("Retry-After"))
        return status, optional_retry_after(delay if isinstance(delay, str) else raw)
    return status, None


async def report(callback: ProgressCb, stage: str, detail: str) -> None:
    if callback is None:
        return
    result = callback(stage, detail)
    if isinstance(result, Awaitable):
        await result


def require_origin(url: str, host: str) -> str:
    parsed = httpx.URL(url)
    if parsed.scheme != "https":
        raise UnsafeUrlError("Pagination URL is off-origin.")
    if (parsed.host or "").lower() != host:
        raise UnsafeUrlError("Pagination URL is off-origin.")
    if parsed.port not in (None, 443):
        raise UnsafeUrlError("Pagination URL is off-origin.")
    if parsed.userinfo:
        raise UnsafeUrlError("Pagination URL is off-origin.")
    return str(parsed)


def resolve_next(current: str, nxt: object, host: str) -> str | None:
    if nxt is None or nxt == "":
        return None
    if not isinstance(nxt, str):
        raise UnsafeUrlError("Pagination URL is off-origin.")
    resolved = httpx.URL(current).join(nxt)
    return require_origin(str(resolved), host)


def chunks[T](items: list[T], size: int) -> list[list[T]]:
    if size < 1:
        raise ValueError("chunk size must be positive")
    return [items[index : index + size] for index in range(0, len(items), size)]


async def get_response(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    host: str,
    before_request: Callable[[], Awaitable[None] | None] | None = None,
    max_wait_budget: float = MAX_RETRY_WAIT_BUDGET,
    retry_rate_limits: bool = True,
    on_rate_limit: Callable[[float], None] | None = None,
) -> httpx.Response:
    """GET one URL. Only burst limits can retry within the attempt and wait budgets."""
    if not math.isfinite(max_wait_budget) or max_wait_budget < 0:
        raise ValueError("max_wait_budget must be finite and non-negative.")
    target = require_origin(url, host)
    response: httpx.Response | None = None
    budget = max_wait_budget
    for attempt in range(MAX_RETRIES + 1):
        if before_request:
            hook_result = before_request()
            if inspect.isawaitable(hook_result):
                await hook_result
        try:
            response = await client.get(target, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise ProviderRequestError("Could not reach the provider.") from exc
        if host == "api.spotify.com" and quota_exceeded(response):
            raise rate_limited(response.headers.get("retry-after"), exhausted=True)
        if response.status_code == 429 and retry_rate_limits and attempt < MAX_RETRIES:
            delay = _retry_delay(response, budget)
            if on_rate_limit is not None:
                on_rate_limit(delay)
            budget -= delay
            await bounded_sleep(delay)
            continue
        return response
    if response is None:
        raise ProviderRequestError("Could not reach the provider.")
    return response


def json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderRequestError(
            f"Provider returned HTTP {response.status_code} with an unreadable body.",
            status=response.status_code,
        ) from exc
    if not isinstance(body, dict):
        raise ProviderRequestError(
            f"Provider returned HTTP {response.status_code} with an unexpected body.",
            status=response.status_code,
        )
    return body


def raise_for_status(response: httpx.Response) -> dict[str, Any]:
    if 300 <= response.status_code < 400:
        raise ProviderRequestError(
            "Provider redirected an authenticated request.",
            status=response.status_code,
        )
    if response.status_code in (401, 403):
        raise ProviderRequestError(
            "Authentication expired.",
            status=response.status_code,
            auth=True,
        )
    if response.status_code == 429:
        raise rate_limited(response.headers.get("retry-after"), exhausted=quota_exceeded(response))
    if response.status_code != 200:
        raise ProviderRequestError(
            f"Provider returned HTTP {response.status_code}.",
            status=response.status_code,
        )
    return json_object(response)


def optional_retry_after(raw: str | None) -> float | None:
    """Parse Retry-After for a 429. Missing or unparseable values stay unset."""
    if not isinstance(raw, str):
        return None
    try:
        return parse_retry_after(raw)
    except ProviderRequestError:
        return None


def parse_retry_after(raw: str, *, now: datetime | None = None) -> float:
    """Parse a Retry-After value as delay seconds or an HTTP-date.

    NaN, infinity, and negative numbers are rejected. An HTTP-date in the past
    is a delay of zero. Dates are interpreted in UTC.
    """
    text = raw.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text) if text else None
        except (ValueError, OverflowError):
            parsed = None
        if parsed is None:
            raise ProviderRequestError(
                "Provider Retry-After was not a finite non-negative delay.",
                status=429,
            ) from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        current = now if now is not None else datetime.now(UTC)
        seconds = (parsed - current).total_seconds()
        if not math.isfinite(seconds):
            raise ProviderRequestError(
                "Provider Retry-After was not a finite non-negative delay.",
                status=429,
            ) from None
        if seconds < 0:
            return 0.0
        return seconds
    if not math.isfinite(seconds) or seconds < 0:
        raise ProviderRequestError(
            "Provider Retry-After was not a finite non-negative delay.",
            status=429,
        )
    return seconds


def _retry_delay(response: httpx.Response, budget: float) -> float:
    raw = response.headers.get("retry-after", "1")
    seconds = parse_retry_after(raw)
    if seconds > budget:
        raise ProviderRequestError(
            "Provider rate limit wait exceeds the audit budget.",
            status=429,
            retry_after=seconds,
        )
    return seconds
