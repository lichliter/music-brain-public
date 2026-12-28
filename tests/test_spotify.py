"""Spotify read-only OAuth, PKCE state, and masked credential routes."""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from music_brain.app import create_app
from music_brain.auth import spotify
from music_brain.auth.spotify import SPOTIFY_OAUTH_COOKIE, SPOTIFY_SCOPES
from music_brain.config import Settings
from music_brain.db import reset_provider_account, update_provider_account
from tests.assertions import assert_public
from tests.http_mock import install_mock

CLIENT_ID = "cid-1234567890abcdef"
CLIENT_SECRET = "test-key-a"
REFRESH = "test-refresh"
ACCESS = "test-access"
NEW_CLIENT_ID = "cid-abcdef1234567890"
NEW_SECRET = "test-key-b"


def _save(
    client: TestClient,
    client_id: str = CLIENT_ID,
    secret: str = CLIENT_SECRET,
    **extra: object,
) -> httpx.Response:
    body = {"client_id": client_id, "client_secret": secret, **extra}
    return client.post("/api/setup/spotify/credentials", json=body)


def test_pkce_state_is_single_use_and_expires(client: TestClient) -> None:
    _save(client)
    url = client.get("/api/setup/spotify/authorize").json()["url"]
    query = parse_qs(urlparse(url).query)
    assert query["scope"][0].split(" ") == list(SPOTIFY_SCOPES)
    assert "playlist-modify-private" not in query["scope"][0]
    assert "playlist-modify-public" not in query["scope"][0]
    assert "user-library-modify" not in query["scope"][0]
    assert query["code_challenge_method"][0] == "S256"
    state = query["state"][0]
    verifier = spotify._pending_states[state]["code_verifier"]
    assert query["code_challenge"][0] == spotify._code_challenge(verifier)

    pending = spotify.consume_bound_state(state, client.cookies[SPOTIFY_OAUTH_COOKIE])
    assert pending is not None
    assert spotify.consume_bound_state(state, client.cookies[SPOTIFY_OAUTH_COOKIE]) is None

    url = client.get("/api/setup/spotify/authorize").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    spotify._pending_states[state]["created_at"] -= spotify.STATE_TTL_SECONDS + 5
    assert spotify.consume_bound_state(state, client.cookies[SPOTIFY_OAUTH_COOKIE]) is None


def test_authorize_requires_saved_credentials(client: TestClient) -> None:
    denied = client.get("/api/setup/spotify/authorize")
    assert denied.status_code == 400
    saved = _save(client)
    assert saved.status_code == 200
    assert saved.json()["secrets"]["has_client_secret"] is True
    assert_public(saved.json(), CLIENT_SECRET, CLIENT_ID)
    authorized = client.get("/api/setup/spotify/authorize")
    assert authorized.status_code == 200
    query = parse_qs(urlparse(authorized.json()["url"]).query)
    assert query["scope"][0].split(" ") == list(SPOTIFY_SCOPES)
    assert query["redirect_uri"][0] == "http://127.0.0.1:8000/auth/spotify/callback"
    assert authorized.json()["scopes"] == list(SPOTIFY_SCOPES)


def test_callback_rejects_bad_state_without_calling_spotify(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP {request.url}")

    install_mock(monkeypatch, spotify, handler)
    mismatch = client.get("/auth/spotify/callback?code=abc&state=not-a-real-state")
    assert mismatch.status_code == 302
    assert mismatch.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"
    missing = client.get("/auth/spotify/callback")
    assert missing.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"


def test_callback_exchanges_code_and_masks_tokens(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    authorized = client.get("/api/setup/spotify/authorize").json()
    query = parse_qs(urlparse(authorized["url"]).query)
    state = query["state"][0]
    verifier = spotify._pending_states[state]["code_verifier"]
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            form = parse_qs(request.content.decode())
            seen["grant"] = form["grant_type"][0]
            seen["verifier"] = form["code_verifier"][0]
            seen["redirect"] = form["redirect_uri"][0]
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(
                200,
                json={
                    "access_token": ACCESS,
                    "refresh_token": REFRESH,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": " ".join(SPOTIFY_SCOPES),
                },
            )
        if request.url == "https://api.spotify.com/v1/me":
            assert request.headers["authorization"] == f"Bearer {ACCESS}"
            return httpx.Response(200, json={"id": "ada", "display_name": "Ada", "country": "US"})
        raise AssertionError(str(request.url))

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/?tab=setup&spotify=connected"
    assert seen == {
        "grant": "authorization_code",
        "verifier": verifier,
        "redirect": "http://127.0.0.1:8000/auth/spotify/callback",
    }
    replay = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert "reason=invalid_state" in replay.headers["location"]

    stored = json.loads(client.app.state.secrets.path_for("spotify").read_text())
    assert stored["refresh_token"] == REFRESH
    assert stored["access_token"] == ACCESS
    status = client.get("/api/status").json()
    spotify_row = next(row for row in status["provider_accounts"] if row["provider"] == "spotify")
    assert spotify_row["auth_status"] == "connected"
    assert spotify_row["account_label"] == "Ada"
    assert spotify_row["storefront"] == "US"
    assert spotify_row["secrets"]["has_refresh_token"] is True
    assert_public(status, CLIENT_SECRET, REFRESH, ACCESS, CLIENT_ID)


def test_resave_preserves_refresh_token_until_cleared(client: TestClient) -> None:
    _save(client)
    store = client.app.state.secrets
    current = store.read("spotify")
    assert current is not None
    current["refresh_token"] = REFRESH
    current["access_token"] = ACCESS
    current["expires_at"] = 1_700_000_000
    store.write("spotify", current)
    with client.app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE provider_accounts SET auth_status = 'connected' WHERE provider = 'spotify'"
        )

    first_gen = current["generation"]
    assert isinstance(first_gen, str) and first_gen
    kept = _save(client, client_id=CLIENT_ID, secret=NEW_SECRET, clear_tokens=False)
    assert kept.json()["auth_status"] == "connected"
    stored = store.read("spotify")
    assert stored is not None
    assert stored["client_id"] == CLIENT_ID
    assert stored["refresh_token"] == REFRESH
    second_gen = stored["generation"]
    assert isinstance(second_gen, str) and second_gen != first_gen
    assert_public(kept.json(), NEW_SECRET, REFRESH, ACCESS)

    changed = _save(client, client_id=NEW_CLIENT_ID, secret=NEW_SECRET, clear_tokens=False)
    assert changed.json()["auth_status"] == "configured"
    stored = store.read("spotify")
    assert stored is not None
    assert stored["client_id"] == NEW_CLIENT_ID
    third_gen = stored["generation"]
    assert isinstance(third_gen, str) and third_gen not in {first_gen, second_gen}
    assert "refresh_token" not in stored
    assert "access_token" not in stored
    assert "expires_at" not in stored

    restored = dict(stored)
    restored["refresh_token"] = REFRESH
    restored["access_token"] = ACCESS
    restored["expires_at"] = 1_700_000_000
    store.write("spotify", restored)
    with client.app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE provider_accounts SET auth_status = 'connected' WHERE provider = 'spotify'"
        )
    cleared = _save(client, client_id=NEW_CLIENT_ID, secret=NEW_SECRET, clear_tokens=True)
    assert cleared.json()["auth_status"] == "configured"
    stored = store.read("spotify")
    assert stored is not None
    assert "refresh_token" not in stored
    assert "access_token" not in stored
    assert_public(cleared.json(), NEW_SECRET, REFRESH, ACCESS)


def test_connection_refreshes_expired_access_token(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = client.app.state.secrets
    store.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH,
            "access_token": "test-old",
            "expires_at": 0,
            "generation": "gen-refresh-test",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["refresh_token"]
            assert form["refresh_token"] == [REFRESH]
            return httpx.Response(
                200,
                json={"access_token": ACCESS, "expires_in": 3600, "token_type": "Bearer"},
            )
        assert request.headers["authorization"] == f"Bearer {ACCESS}"
        return httpx.Response(200, json={"id": "ada", "display_name": "Ada", "country": "US"})

    install_mock(monkeypatch, spotify, handler)
    tested = client.post("/api/setup/spotify/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    assert tested.json()["account_label"] == "Ada"
    stored = store.read("spotify")
    assert stored is not None
    assert stored["access_token"] == ACCESS
    assert stored["refresh_token"] == REFRESH
    assert_public(tested.json(), CLIENT_SECRET, REFRESH, ACCESS, "test-old")


def test_refresh_failure_marks_expired(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.app.state.secrets.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH,
            "expires_at": 0,
            "generation": "gen-expired-test",
        },
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant"})

    install_mock(monkeypatch, spotify, handler)
    tested = client.post("/api/setup/spotify/test")
    assert tested.json()["auth_status"] == "expired"
    assert REFRESH not in tested.text
    status = client.get("/api/status").json()
    row = next(item for item in status["provider_accounts"] if item["provider"] == "spotify")
    assert row["auth_status"] == "expired"
    assert_public(status, CLIENT_SECRET, REFRESH)


def _cookie_attrs(header: str) -> set[str]:
    return {part.strip().lower() for part in header.split(";")[1:]}


def _state_from_authorize(client: TestClient) -> str:
    authorized = client.get("/api/setup/spotify/authorize")
    assert authorized.status_code == 200
    return parse_qs(urlparse(authorized.json()["url"]).query)["state"][0]


def test_authorize_binds_browser_cookie(client: TestClient) -> None:
    _save(client)
    authorized = client.get("/api/setup/spotify/authorize")
    attrs = _cookie_attrs(authorized.headers["set-cookie"])
    assert "httponly" in attrs
    assert "samesite=lax" in attrs
    assert "path=/" in attrs
    assert "secure" not in attrs
    assert SPOTIFY_OAUTH_COOKIE in authorized.headers["set-cookie"]
    state = parse_qs(urlparse(authorized.json()["url"]).query)["state"][0]
    assert spotify._pending_states[state]["browser_nonce"]


def test_https_authorize_cookie_is_secure(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MUSIC_BRAIN_DATA_DIR",
        "MUSIC_BRAIN_FRONTEND_DIST",
        "MUSIC_BRAIN_PUBLIC_URL",
        "MUSIC_BRAIN_READ_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(
        data_dir=tmp_path / "data",
        public_url="https://music.example",
        read_only=True,
        frontend_dist=tmp_path / "dist",
        _env_file=None,
    )
    application = create_app(settings)
    with TestClient(application, follow_redirects=False) as https_client:
        _save(https_client)
        authorized = https_client.get("/api/setup/spotify/authorize")
        attrs = _cookie_attrs(authorized.headers["set-cookie"])
        assert "secure" in attrs
        assert "httponly" in attrs
        assert "samesite=lax" in attrs


def test_callback_checks_cookie_before_reflecting_errors(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP {request.url}")

    install_mock(monkeypatch, spotify, handler)
    state = _state_from_authorize(client)
    denied = client.get(f"/auth/spotify/callback?error=access_denied&state={state}&next=https://evil.example")
    assert denied.status_code == 302
    assert denied.headers["location"] == "/?tab=setup&spotify=error&reason=access_denied"
    assert "evil.example" not in denied.headers["location"]
    assert "max-age=0" in denied.headers["set-cookie"].lower()

    state = _state_from_authorize(client)
    unknown = client.get(f"/auth/spotify/callback?error=server_error%0d%0ahttps://evil.example&state={state}")
    assert unknown.headers["location"] == "/?tab=setup&spotify=error&reason=oauth_error"
    assert "evil.example" not in unknown.headers["location"]
    assert "server_error" not in unknown.headers["location"]

    injected = client.get("/auth/spotify/callback?error=access_denied%0d%0ahttps://evil.example")
    assert injected.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"
    assert "evil.example" not in injected.headers["location"]
    assert "access_denied" not in injected.headers["location"]

    client.cookies.clear()
    state = _state_from_authorize(client)
    client.cookies.clear()
    missing_cookie = client.get(f"/auth/spotify/callback?code=abc&state={state}")
    assert missing_cookie.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"


def test_client_id_change_drops_tokens_and_pending_state(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    store = client.app.state.secrets
    current = store.read("spotify")
    assert current is not None
    current["refresh_token"] = REFRESH
    current["access_token"] = ACCESS
    current["expires_at"] = 1_700_000_000
    store.write("spotify", current)
    with client.app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE provider_accounts SET auth_status = 'connected' WHERE provider = 'spotify'"
        )
    state = _state_from_authorize(client)
    assert spotify._pending_states[state]["generation"] == current["generation"]

    changed = _save(client, client_id=NEW_CLIENT_ID, secret=NEW_SECRET, clear_tokens=False)
    assert changed.json()["auth_status"] == "configured"
    stored = store.read("spotify")
    assert stored is not None
    assert "refresh_token" not in stored
    assert "access_token" not in stored
    assert "expires_at" not in stored
    assert state not in spotify._pending_states

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP {request.url}")

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"


def _rotate_during_request(store, db) -> None:
    spotify.save_app_credentials(store, NEW_CLIENT_ID, NEW_SECRET, clear_tokens=False)
    with db.transaction() as conn:
        update_provider_account(
            conn,
            "spotify",
            auth_status="configured",
            last_error=None,
            account_label=None,
            storefront=None,
            last_verified_at=None,
        )


def test_callback_does_not_persist_tokens_cleared_inflight(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    state = _state_from_authorize(client)
    store = client.app.state.secrets
    db = client.app.state.db

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        spotify.clear_stored_credentials(store)
        with db.transaction() as conn:
            reset_provider_account(conn, "spotify")
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/?tab=setup&spotify=error&reason=oauth_error"
    assert store.read("spotify") is None
    status = client.get("/api/status").json()
    row = next(item for item in status["provider_accounts"] if item["provider"] == "spotify")
    assert row["auth_status"] == "unconfigured"
    assert ACCESS not in callback.text
    assert REFRESH not in callback.text


def test_callback_does_not_overwrite_rotated_credentials(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    state = _state_from_authorize(client)
    store = client.app.state.secrets
    db = client.app.state.db

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        _rotate_during_request(store, db)
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert "reason=oauth_error" in callback.headers["location"]
    stored = store.read("spotify")
    assert stored is not None
    assert stored["client_id"] == NEW_CLIENT_ID
    assert "access_token" not in stored
    assert "refresh_token" not in stored
    status = client.get("/api/status").json()
    row = next(item for item in status["provider_accounts"] if item["provider"] == "spotify")
    assert row["auth_status"] == "configured"
    assert ACCESS not in callback.text


def test_refresh_does_not_overwrite_rotated_or_cleared_credentials(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = client.app.state.secrets
    db = client.app.state.db
    store.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH,
            "access_token": "test-old",
            "expires_at": 0,
            "generation": "gen-rotate-old",
        },
    )

    def rotate(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        _rotate_during_request(store, db)
        return httpx.Response(
            200,
            json={"access_token": ACCESS, "expires_in": 3600, "token_type": "Bearer"},
        )

    install_mock(monkeypatch, spotify, rotate)
    tested = client.post("/api/setup/spotify/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is False
    stored = store.read("spotify")
    assert stored is not None
    assert stored["client_id"] == NEW_CLIENT_ID
    assert isinstance(stored["generation"], str) and stored["generation"] != "gen-rotate-old"
    assert "access_token" not in stored
    assert "refresh_token" not in stored
    assert ACCESS not in tested.text

    store.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH,
            "expires_at": 0,
            "generation": "gen-clear-old",
        },
    )

    def clear(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        spotify.clear_stored_credentials(store)
        with db.transaction() as conn:
            reset_provider_account(conn, "spotify")
        return httpx.Response(
            200,
            json={"access_token": ACCESS, "expires_in": 3600, "token_type": "Bearer"},
        )

    install_mock(monkeypatch, spotify, clear)
    cleared = client.post("/api/setup/spotify/test")
    assert cleared.status_code == 200
    assert store.read("spotify") is None
    status = client.get("/api/status").json()
    row = next(item for item in status["provider_accounts"] if item["provider"] == "spotify")
    assert row["auth_status"] == "unconfigured"
    assert ACCESS not in cleared.text


@pytest.mark.parametrize("failure", ["timeout", "malformed", "shape"])
def test_callback_hides_transport_and_decode_errors(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    _save(client)
    state = _state_from_authorize(client)

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ConnectTimeout("timed out")
        if failure == "malformed":
            return httpx.Response(200, text="not-json{")
        return httpx.Response(200, json=["nope"])

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/?tab=setup&spotify=error&reason=token_exchange_failed"
    assert "not-json" not in callback.headers["location"]
    assert CLIENT_SECRET not in callback.text


@pytest.mark.parametrize("failure", ["timeout", "malformed", "shape"])
def test_probe_hides_transport_and_decode_errors(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    client.app.state.secrets.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH,
            "expires_at": 0,
            "generation": "gen-probe-errors",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        if failure == "timeout":
            raise httpx.ConnectTimeout("timed out")
        if failure == "malformed":
            return httpx.Response(200, text="not-json{")
        return httpx.Response(200, json={"access_token": 5, "expires_in": "soon"})

    install_mock(monkeypatch, spotify, handler)
    tested = client.post("/api/setup/spotify/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is False
    assert tested.json()["auth_status"] == "error"
    assert "not-json" not in tested.text
    assert CLIENT_SECRET not in tested.text
    assert REFRESH not in tested.text


def test_clear_spotify_credentials(client: TestClient) -> None:
    _save(client)
    response = client.delete("/api/setup/spotify/credentials")
    assert response.json() == {
        "provider": "spotify",
        "cleared": True,
        "auth_status": "unconfigured",
    }
    assert client.app.state.secrets.read("spotify") is None
    status = client.get("/api/status").json()
    row = next(item for item in status["provider_accounts"] if item["provider"] == "spotify")
    assert row["auth_status"] == "unconfigured"
    assert row["secrets"]["configured"] is False


def test_clear_and_resave_inflight_does_not_leak_old_tokens(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing and re-saving replacement credentials must get a new generation."""
    _save(client, client_id=CLIENT_ID, secret=CLIENT_SECRET)
    store = client.app.state.secrets
    db = client.app.state.db
    old_gen = (store.read("spotify") or {})["generation"]
    state = _state_from_authorize(client)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "accounts.spotify.com":
            raise AssertionError(str(request.url))
        spotify.clear_stored_credentials(store)
        with db.transaction() as conn:
            reset_provider_account(conn, "spotify")
        spotify.save_app_credentials(store, NEW_CLIENT_ID, NEW_SECRET, clear_tokens=True)
        with db.transaction() as conn:
            update_provider_account(conn, "spotify", auth_status="configured", last_error=None)
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/?tab=setup&spotify=error&reason=oauth_error"
    stored = store.read("spotify")
    assert stored is not None
    assert stored["client_id"] == NEW_CLIENT_ID
    assert stored["generation"] != old_gen
    assert "access_token" not in stored
    assert "refresh_token" not in stored


def test_mismatched_and_non_ascii_cookie_preserve_valid_state(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    state = _state_from_authorize(client)
    valid_cookie = client.cookies.get(SPOTIFY_OAUTH_COOKIE)
    assert valid_cookie

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(
                200,
                json={
                    "access_token": ACCESS,
                    "refresh_token": REFRESH,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(200, json={"id": "ada", "display_name": "Ada", "country": "US"})

    install_mock(monkeypatch, spotify, handler)

    # Non-ASCII cookie must not raise TypeError or consume state.
    assert spotify.consume_bound_state(state, "bad-\u2603-cookie") is None
    assert state in spotify._pending_states

    # Wrong ASCII cookie must redirect invalid_state and leave valid state intact.
    client.cookies.set(SPOTIFY_OAUTH_COOKIE, "wrong-browser-nonce")
    bad = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert bad.status_code == 302
    assert bad.headers["location"] == "/?tab=setup&spotify=error&reason=invalid_state"
    assert state in spotify._pending_states

    # Legitimate browser cookie still succeeds.
    client.cookies.set(SPOTIFY_OAUTH_COOKIE, valid_cookie)
    good = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert good.status_code == 302
    assert good.headers["location"] == "/?tab=setup&spotify=connected"


def test_empty_profile_and_invalid_expires_in_rejected(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(client)
    store = client.app.state.secrets
    stored = store.read("spotify")
    assert stored is not None
    stored["refresh_token"] = REFRESH
    stored["expires_at"] = 0
    store.write("spotify", stored)

    # Empty profile object from /me must fail instead of marking connected.
    def empty_profile(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})
        return httpx.Response(200, json={})

    install_mock(monkeypatch, spotify, empty_profile)
    res = client.post("/api/setup/spotify/test")
    assert res.status_code == 200
    assert res.json()["ok"] is False
    assert res.json()["auth_status"] == "error"

    # Overflowing / boolean / non-positive expires_in must fail cleanly without 500.
    for bad_expiry in (10**400, True, -5, 0, 99_999_999):
        stored = store.read("spotify")
        assert stored is not None
        stored["expires_at"] = 0
        store.write("spotify", stored)

        def bad_token(request: httpx.Request, expiry: object = bad_expiry) -> httpx.Response:
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": expiry})

        install_mock(monkeypatch, spotify, bad_token)
        tested = client.post("/api/setup/spotify/test")
        assert tested.status_code == 200
        assert tested.json()["ok"] is False
        assert tested.json()["auth_status"] == "error"


def test_legacy_integer_generation_can_authorize_and_finish_callback(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = client.app.state.secrets
    store.write(
        "spotify",
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "generation": 1,
        },
    )
    state = _state_from_authorize(client)
    assert spotify._pending_states[state]["generation"] == "legacy:1"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(
                200,
                json={
                    "access_token": ACCESS,
                    "refresh_token": REFRESH,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(200, json={"id": "ada", "display_name": "Ada", "country": "US"})

    install_mock(monkeypatch, spotify, handler)
    callback = client.get(f"/auth/spotify/callback?code=auth-code&state={state}")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/?tab=setup&spotify=connected"
