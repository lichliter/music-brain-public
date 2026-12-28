"""Spotify OAuth with PKCE and opt-in library and playlist write scopes."""

import base64
import hashlib
import math
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from music_brain.auth.guard import (
    CredentialsChanged,
    read_auth_status,
    run_if_current,
    update_account_if_current,
)
from music_brain.config import Settings
from music_brain.db import Database, update_provider_account, utcnow
from music_brain.secrets_store import SecretsStore, generation_of, next_generation
from music_brain.spotify_telemetry import TrackedClient

SPOTIFY_SCOPES: tuple[str, ...] = (
    "user-read-private",
    "user-library-read",
    "playlist-read-private",
    "playlist-read-collaborative",
)
SPOTIFY_WRITE_SCOPES = (
    *SPOTIFY_SCOPES, "user-library-modify", "playlist-modify-private", "playlist-modify-public"
)


def granted_scopes(store: SecretsStore) -> set[str]:
    scope = (store.read("spotify") or {}).get("scope")
    return set(scope.split()) if isinstance(scope, str) else set()


AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
ME_URL = "https://api.spotify.com/v1/me"
STATE_TTL_SECONDS = 15 * 60
SPOTIFY_OAUTH_COOKIE = "mb_spotify_oauth"
_TOKEN_SKEW_SECONDS = 60
_TOKEN_FIELDS = ("access_token", "refresh_token", "expires_at", "token_type", "scope")
_SAFE_REASONS = frozenset(
    {
        "access_denied",
        "invalid_state",
        "token_exchange_failed",
        "profile_failed",
        "oauth_error",
    }
)

_state_lock = threading.Lock()
_pending_states: dict[str, dict[str, Any]] = {}


class SpotifyAuthError(Exception):
    """Spotify rejected a read-only auth call. ``reason`` is a public code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class SpotifyAuthRateLimited(SpotifyAuthError):
    def __init__(self, retry_after: str | None) -> None:
        self.retry_after = retry_after
        super().__init__("token_rate_limited")


class SpotifyAuthExpired(SpotifyAuthError):
    def __init__(self) -> None:
        super().__init__("expired")


def client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30.0, trust_env=False, follow_redirects=False)


def _purge_expired_unlocked(now: float | None = None) -> None:
    current = time.monotonic() if now is None else now
    expired = [
        state
        for state, entry in _pending_states.items()
        if current - float(entry["created_at"]) > STATE_TTL_SECONDS
    ]
    for state in expired:
        del _pending_states[state]


def _invalidate_unlocked(*, keep_generation: str | None) -> None:
    if keep_generation is None:
        _pending_states.clear()
        return
    stale = [
        state
        for state, entry in _pending_states.items()
        if entry.get("generation") != keep_generation
    ]
    for state in stale:
        del _pending_states[state]


def _register_state_unlocked(
    client_id: str,
    redirect_uri: str,
    *,
    generation: str | None,
    browser_nonce: str | None,
    scopes: tuple[str, ...] = SPOTIFY_SCOPES,
) -> str:
    _purge_expired_unlocked()
    verifier = secrets.token_urlsafe(64)
    challenge = _code_challenge(verifier)
    state = secrets.token_urlsafe(32)
    _pending_states[state] = {
        "code_verifier": verifier,
        "created_at": time.monotonic(),
        "generation": generation,
        "browser_nonce": browser_nonce,
        "scope": " ".join(scopes),
    }
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def start_authorization(
    store: SecretsStore, redirect_uri: str, browser_nonce: str,
    scopes: tuple[str, ...] = SPOTIFY_SCOPES,
) -> str:
    """Bind a new OAuth state to the current credential generation and browser nonce."""
    with _state_lock:
        saved = store.read("spotify") or {}
        client_id = saved.get("client_id")
        client_secret = saved.get("client_secret")
        generation = generation_of(saved)
        if (
            not isinstance(client_id, str)
            or not client_id
            or not isinstance(client_secret, str)
            or not generation
        ):
            raise SpotifyAuthError("not_configured")
        return _register_state_unlocked(
            client_id,
            redirect_uri,
            generation=generation,
            browser_nonce=browser_nonce,
            scopes=scopes,
        )


def consume_bound_state(state: str | None, browser_nonce: str | None) -> dict[str, Any] | None:
    """Pop state only when the browser cookie matches the nonce stored with it.

    A missing, non-ASCII, or mismatched cookie is rejected without consuming
    the pending state so an unrelated request cannot invalidate an active flow.
    """
    if not state or not isinstance(browser_nonce, str) or not browser_nonce:
        return None
    if not browser_nonce.isascii():
        return None
    with _state_lock:
        _purge_expired_unlocked()
        entry = _pending_states.get(state)
        if entry is None:
            return None
        expected = entry.get("browser_nonce")
        if (
            not isinstance(expected, str)
            or not expected.isascii()
            or not secrets.compare_digest(expected, browser_nonce)
        ):
            return None
        return _pending_states.pop(state)


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def save_app_credentials(
    store: SecretsStore,
    client_id: str,
    client_secret: str,
    *,
    clear_tokens: bool,
) -> tuple[dict[str, Any], bool]:
    """Save app credentials and bump generation.

    A changed ``client_id`` drops stored tokens. Pending OAuth states from
    earlier generations are invalidated.
    """
    with _state_lock:
        existing = store.read("spotify") or {}
        previous_id = existing.get("client_id")
        client_changed = isinstance(previous_id, str) and previous_id != client_id
        generation = next_generation(existing)
        payload: dict[str, Any] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "saved_at": utcnow(),
            "generation": generation,
        }
        if not clear_tokens and not client_changed:
            for key in _TOKEN_FIELDS:
                value = existing.get(key)
                if value not in (None, ""):
                    payload[key] = value
        store.write("spotify", payload)
        _invalidate_unlocked(keep_generation=generation)
        return payload, client_changed


def clear_stored_credentials(store: SecretsStore) -> None:
    with _state_lock:
        store.delete("spotify")
        _pending_states.clear()


def _setup_redirect(*, spotify: str, reason: str | None = None) -> str:
    if spotify not in {"connected", "error"}:
        spotify = "error"
    query: dict[str, str] = {"tab": "setup", "spotify": spotify}
    if reason is not None:
        query["reason"] = reason if reason in _SAFE_REASONS else "oauth_error"
    return "/?" + urlencode(query)


def _map_provider_error(error: str | None) -> str:
    if error == "access_denied":
        return "access_denied"
    return "oauth_error"


async def finish_callback(
    *,
    store: SecretsStore,
    db: Database,
    settings: Settings,
    code: str | None,
    state: str | None,
    error: str | None,
    browser_nonce: str | None,
) -> str:
    """Complete the OAuth callback and return a local redirect path.

    State and the browser-binding cookie are checked before ``error`` or
    ``code`` are trusted. Raw provider error strings are never copied into
    the redirect.
    """
    pending = consume_bound_state(state, browser_nonce)
    if pending is None:
        return _setup_redirect(spotify="error", reason="invalid_state")

    if error:
        return _setup_redirect(spotify="error", reason=_map_provider_error(error))
    if not code:
        return _setup_redirect(spotify="error", reason="oauth_error")

    expected_generation = pending.get("generation")
    stored = store.read("spotify") or {}
    if (
        not isinstance(expected_generation, str)
        or not expected_generation
        or not stored
        or generation_of(stored) != expected_generation
    ):
        return _setup_redirect(spotify="error", reason="invalid_state")
    client_id = stored.get("client_id")
    client_secret = stored.get("client_secret")
    if not isinstance(client_id, str) or not isinstance(client_secret, str):
        return _setup_redirect(spotify="error", reason="oauth_error")

    try:
        async with client_factory() as raw:
            client = TrackedClient(raw, store)
            token = await _exchange_code(
                client,
                code=code,
                redirect_uri=settings.spotify_redirect_uri,
                client_id=client_id,
                client_secret=client_secret,
                code_verifier=str(pending["code_verifier"]),
            )
            token.setdefault("scope", pending["scope"])
            replacement = next_generation()
            await _commit_tokens(store, expected_generation, token, replacement=replacement)
            expected_generation = replacement
            profile = await _fetch_profile(client, str(token["access_token"]))
    except CredentialsChanged:
        return _setup_redirect(spotify="error", reason="oauth_error")
    except SpotifyAuthExpired:
        kept = await update_account_if_current(
            provider="spotify",
            store=store,
            db=db,
            expected_generation=expected_generation,
            auth_status="expired",
            last_error="Spotify authentication expired.",
        )
        if not kept:
            return _setup_redirect(spotify="error", reason="oauth_error")
        return _setup_redirect(spotify="error", reason="profile_failed")
    except SpotifyAuthError as exc:
        if exc.reason == "token_exchange_failed":
            reason = "token_exchange_failed"
        else:
            reason = "profile_failed"
        kept = await update_account_if_current(
            provider="spotify",
            store=store,
            db=db,
            expected_generation=expected_generation,
            auth_status="error",
            last_error="Spotify sign-in could not be completed.",
        )
        if not kept:
            return _setup_redirect(spotify="error", reason="oauth_error")
        return _setup_redirect(spotify="error", reason=reason)

    label = profile.get("display_name") or profile.get("id")
    country = profile.get("country")
    kept = await update_account_if_current(
        provider="spotify",
        store=store,
        db=db,
        expected_generation=expected_generation,
        auth_status="connected",
        account_label=label if isinstance(label, str) and label else None,
        storefront=country if isinstance(country, str) and country else None,
        last_verified_at=utcnow(),
        last_error=None,
    )
    if not kept:
        return _setup_redirect(spotify="error", reason="oauth_error")
    return _setup_redirect(spotify="connected")


async def test_connection(store: SecretsStore, db: Database) -> dict[str, Any]:
    stored = store.read("spotify") or {}
    if not stored.get("client_id") or not stored.get("client_secret"):
        with db.transaction() as conn:
            update_provider_account(
                conn,
                "spotify",
                auth_status="unconfigured",
                last_error="Spotify credentials are not configured.",
            )
        return {
            "ok": False,
            "auth_status": "unconfigured",
            "detail": "Save a Spotify client ID and secret first.",
        }
    if not stored.get("refresh_token") and not _access_token_valid(stored):
        with db.transaction() as conn:
            update_provider_account(
                conn,
                "spotify",
                auth_status="configured",
                last_error=None,
            )
        return {
            "ok": False,
            "auth_status": "configured",
            "detail": "Connect Spotify with read-only OAuth before testing.",
        }

    expected_generation = generation_of(stored)
    try:
        async with client_factory() as raw:
            client = TrackedClient(raw, store)
            access_token = stored.get("access_token")
            if not _access_token_valid(stored):
                refreshed = await _refresh(client, stored)
                await _commit_tokens(store, expected_generation, refreshed)
                access_token = refreshed["access_token"]
            profile = await _fetch_profile(client, str(access_token))
    except CredentialsChanged:
        return _credentials_changed_result(db)
    except SpotifyAuthExpired:
        kept = await update_account_if_current(
            provider="spotify",
            store=store,
            db=db,
            expected_generation=expected_generation,
            auth_status="expired",
            last_error="Spotify authentication expired.",
        )
        if not kept:
            return _credentials_changed_result(db)
        return {
            "ok": False,
            "auth_status": "expired",
            "detail": "Spotify authentication expired. Connect again.",
        }
    except SpotifyAuthError:
        kept = await update_account_if_current(
            provider="spotify",
            store=store,
            db=db,
            expected_generation=expected_generation,
            auth_status="error",
            last_error="Spotify connection test failed.",
        )
        if not kept:
            return _credentials_changed_result(db)
        return {
            "ok": False,
            "auth_status": "error",
            "detail": "Spotify connection test failed.",
        }

    label = profile.get("display_name") or profile.get("id")
    country = profile.get("country")
    account_label = label if isinstance(label, str) and label else None
    storefront = country if isinstance(country, str) and country else None
    kept = await update_account_if_current(
        provider="spotify",
        store=store,
        db=db,
        expected_generation=expected_generation,
        auth_status="connected",
        account_label=account_label,
        storefront=storefront,
        last_verified_at=utcnow(),
        last_error=None,
    )
    if not kept:
        return _credentials_changed_result(db)
    return {
        "ok": True,
        "auth_status": "connected",
        "detail": None,
        "account_label": account_label,
        "storefront": storefront,
    }


def _credentials_changed_result(db: Database) -> dict[str, Any]:
    return {
        "ok": False,
        "auth_status": read_auth_status(db, "spotify"),
        "detail": "Spotify credentials changed.",
    }


def _access_token_valid(data: dict[str, Any]) -> bool:
    token = data.get("access_token")
    expires_at = data.get("expires_at")
    if not isinstance(token, str) or not token:
        return False
    if not isinstance(expires_at, int | float) or isinstance(expires_at, bool):
        return False
    return float(expires_at) > time.time() + _TOKEN_SKEW_SECONDS


async def _commit_tokens(
    store: SecretsStore,
    expected_generation: str,
    token: dict[str, Any],
    *,
    replacement: str | None = None,
) -> None:
    def commit(current: dict[str, Any]) -> None:
        payload = dict(current)
        for key in _TOKEN_FIELDS:
            if key in token:
                payload[key] = token[key]
            elif replacement:
                payload.pop(key, None)
        payload["generation"] = replacement or expected_generation
        payload["saved_at"] = utcnow()
        store.write("spotify", payload)

    await run_if_current(
        provider="spotify",
        store=store,
        expected_generation=expected_generation,
        commit=commit,
    )


async def _exchange_code(
    client: TrackedClient,
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    code_verifier: str,
) -> dict[str, Any]:
    try:
        response = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": code_verifier,
            },
            auth=httpx.BasicAuth(client_id, client_secret),
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise SpotifyAuthError("token_exchange_failed") from exc
    if response.status_code != 200:
        raise SpotifyAuthError("token_exchange_failed")
    return _token_payload(
        _json_object(response, "token_exchange_failed"),
        previous_refresh=None,
        reason="token_exchange_failed",
    )


async def _refresh(client: TrackedClient, data: dict[str, Any]) -> dict[str, Any]:
    try:
        response = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": data["refresh_token"],
            },
            auth=httpx.BasicAuth(str(data["client_id"]), str(data["client_secret"])),
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise SpotifyAuthError("token_refresh_failed") from exc
    if response.status_code == 429:
        raise SpotifyAuthRateLimited(response.headers.get("Retry-After"))
    if response.status_code in (400, 401, 403):
        raise SpotifyAuthExpired()
    if response.status_code != 200:
        raise SpotifyAuthError("token_refresh_failed")
    return _token_payload(
        _json_object(response, "token_refresh_failed"),
        previous_refresh=data.get("refresh_token"),
        reason="token_refresh_failed",
    )


def _json_object(response: httpx.Response, reason: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise SpotifyAuthError(reason) from exc
    if not isinstance(body, dict):
        raise SpotifyAuthError(reason)
    return body


_MAX_EXPIRES_IN_SECONDS = 31_536_000.0


def _token_payload(
    body: dict[str, Any],
    previous_refresh: object,
    *,
    reason: str = "token_exchange_failed",
) -> dict[str, Any]:
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise SpotifyAuthError(reason)
    refresh = body.get("refresh_token") or previous_refresh
    expires_in = body.get("expires_in", 3600)
    if isinstance(expires_in, bool):
        raise SpotifyAuthError(reason)
    try:
        seconds = float(expires_in)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SpotifyAuthError(reason) from exc
    if not math.isfinite(seconds) or seconds <= 0 or seconds > _MAX_EXPIRES_IN_SECONDS:
        raise SpotifyAuthError(reason)
    expires_at = time.time() + seconds
    if not math.isfinite(expires_at):
        raise SpotifyAuthError(reason)
    token_type = body.get("token_type")
    payload: dict[str, Any] = {
        "access_token": access,
        "expires_at": expires_at,
        "token_type": token_type if isinstance(token_type, str) else "Bearer",
    }
    if isinstance(refresh, str) and refresh:
        payload["refresh_token"] = refresh
    if isinstance(body.get("scope"), str):
        payload["scope"] = body["scope"]
    return payload


async def ensure_access_token(
    store: SecretsStore,
    db: Database,
    *,
    force: bool = False,
) -> str:
    """Return a user access token, refreshing it when it is missing or rejected.

    Token writes go through the credential generation guard. ``db`` is part of
    the caller's unit of work; account status is updated by that caller.
    """
    del db
    stored = store.read("spotify") or {}
    client_id = stored.get("client_id")
    client_secret = stored.get("client_secret")
    if not isinstance(client_id, str) or not client_id:
        raise SpotifyAuthError("not_configured")
    if not isinstance(client_secret, str) or not client_secret:
        raise SpotifyAuthError("not_configured")
    expected = generation_of(stored)
    if not expected:
        raise SpotifyAuthError("not_configured")
    if not force and _access_token_valid(stored):
        return str(stored["access_token"])
    refresh = stored.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise SpotifyAuthExpired()
    async with client_factory() as client:
        refreshed = await _refresh(TrackedClient(client, store), stored)
    await _commit_tokens(store, expected, refreshed)
    access = refreshed.get("access_token")
    if not isinstance(access, str) or not access:
        raise SpotifyAuthError("token_refresh_failed")
    return access


async def _fetch_profile(client: TrackedClient, access_token: str) -> dict[str, Any]:
    try:
        response = await client.get(
            ME_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise SpotifyAuthError("profile_failed") from exc
    if response.status_code in (401, 403):
        raise SpotifyAuthExpired()
    if response.status_code != 200:
        raise SpotifyAuthError("profile_failed")
    body = _json_object(response, "profile_failed")
    profile_id = body.get("id")
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise SpotifyAuthError("profile_failed")
    return body
