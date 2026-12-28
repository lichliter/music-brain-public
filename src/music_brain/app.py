"""FastAPI application: read-only setup, status, and the built frontend."""

import asyncio
import secrets
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from music_brain import __version__, sync_status
from music_brain.auth import spotify
from music_brain.auth.spotify import SPOTIFY_OAUTH_COOKIE, SPOTIFY_SCOPES, SpotifyAuthError
from music_brain.concerts.router import router as concerts_router
from music_brain.config import ReadOnlyModeError, Settings, get_settings, require_writes_enabled
from music_brain.db import (
    Database,
    init_db,
    list_provider_accounts,
    list_sync_runs,
    live_job_running,
    reset_provider_account,
    table_counts,
    update_provider_account,
    utcnow,
)
from music_brain.history import list_history
from music_brain.ingest.artwork import valid_apple_id
from music_brain.ingest.http import ProviderAuthExpired
from music_brain.ingest.sanitize import collect_secret_strings, scrub
from music_brain.locks import provider_lock, release_job_lock, try_acquire_job_lock
from music_brain.matching import review_pairs, review_questions
from music_brain.matching.artwork_similarity import (
    collect_library_artwork_urls,
    warm_artwork_fingerprints,
)
from music_brain.matching.audit import (
    AuditInProgress,
    NoProviderConnected,
    audit_status,
    begin_audit,
    execute_audit,
    latest_summary,
    recover_abandoned_audits,
)
from music_brain.matching.guards import TrackNotFound
from music_brain.matching.like_holds import list_like_holds, resolve_shared_like
from music_brain.matching.queries import list_reviews, playlist_audit, search_tracks
from music_brain.matching.recording_groups import (
    clear_provider_fallback,
    link_canonical_aliases,
    set_provider_fallback,
    unlink_canonical_alias,
)
from music_brain.matching.reviews import (
    ReviewConflict,
    ReviewNotFound,
    ReviewRejected,
    merge_tracks,
    put_review_research,
    resolve_review,
    undo_review,
)
from music_brain.matching.split_release import (
    execute_split_release,
    list_split_release_candidates,
    preview_split_release,
)
from music_brain.models import (
    VALIDATION_DETAIL,
    ApplePreviewOut,
    AuthorizeOut,
    BatchResolveReviewsRequest,
    ClearCredentialsOut,
    ConnectionTestOut,
    CountsOut,
    CredentialSaveOut,
    HistoryOut,
    LikeHoldsOut,
    LinkCanonicalAliasIn,
    MergeTracksIn,
    PlaylistModeIn,
    ProviderAccountOut,
    ReconciliationIn,
    ResolveReviewIn,
    ReviewConfidence,
    ReviewDecision,
    ReviewResearchIn,
    ReviewScope,
    ReviewSort,
    SecretSummary,
    SetProviderFallbackIn,
    SharedLikeIn,
    SplitReleaseIn,
    SplitReleasePreviewIn,
    SpotifyCredentialsIn,
    StatusOut,
    SyncRunOut,
    UndoReviewIn,
    public_validation_fields,
)
from music_brain.playlist_ownership import ytm_mirror_sql
from music_brain.playlist_sync import (
    by_hand,
    clean_ups,
    double_cards,
    engine,
    vibes,
)
from music_brain.preview import ApplePreviews, Named
from music_brain.report import library_report
from music_brain.secrets_store import SecretsStore
from music_brain.spotify_jobs import spotify_job
from music_brain.sync.album_tracklists import AlbumTracklistsRequest, warm_album_tracklists
from music_brain.sync.catalog_healing import heal_disappeared
from music_brain.sync.settings import read_sync_settings, write_sync_settings

_ASSET_SUFFIXES = {
    ".css",
    ".ico",
    ".js",
    ".json",
    ".map",
    ".png",
    ".svg",
    ".txt",
    ".webmanifest",
    ".webp",
    ".woff",
    ".woff2",
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    store = SecretsStore(settings.secrets_dir)
    store.ensure_dir()
    app.state.secrets = store
    app.state.db = init_db(settings.db_path)
    app.state.apple_previews = ApplePreviews()
    app.state.audit_tasks = set()
    recover_abandoned_audits(app.state.db)
    try:
        yield
    finally:
        await app.state.apple_previews.close()
        await _cancel_tasks(app, "audit_tasks")


async def _cancel_tasks(app: FastAPI, attr: str) -> None:
    tasks = [
        task
        for task in list(getattr(app.state, attr, ()))
        if isinstance(task, asyncio.Task) and not task.done()
    ]
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


class HealDisappearedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dry_run: bool = True
    providers: list[str] | None = None
    canonical_ids: list[str] | None = None
    max_tracks: int = Field(default=20, ge=1, le=100)
    warm_covers: bool = True
    probe_targets: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="Music Brain", version=__version__, lifespan=lifespan)
    app.state.settings = settings if settings is not None else get_settings()
    app.add_middleware(GZipMiddleware, minimum_size=2000, compresslevel=5)
    app.include_router(concerts_router)
    _register_routes(app)
    return app


def _register_routes(app: FastAPI) -> None:
    @app.exception_handler(ReadOnlyModeError)
    async def read_only_handler(_request: Request, exc: ReadOnlyModeError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        if _request.url.path in {"/api/reviews", "/api/audit/reviews"} and any(
            error["loc"] == ("query", "decision") for error in exc.errors()
        ):
            return JSONResponse(status_code=400, content={"detail": "Unknown review decision."})
        return _validation_response(exc.errors())

    @app.exception_handler(ValidationError)
    async def pydantic_validation_handler(
        _request: Request,
        exc: ValidationError,
    ) -> JSONResponse:
        return _validation_response(exc.errors())

    @app.get("/api/health")
    def health(request: Request) -> dict[str, object]:
        db_ok = _database_ok(request.app.state.db)
        return {
            "status": "ok" if db_ok else "error",
            "db_ok": db_ok,
            "read_only_mode": bool(request.app.state.settings.read_only),
        }

    @app.get("/api/preview/apple/{catalog_id:path}", include_in_schema=False)
    @app.get("/api/preview/apple/{catalog_id}", response_model=ApplePreviewOut)
    async def apple_preview(request: Request, catalog_id: str) -> ApplePreviewOut:
        if not valid_apple_id(catalog_id):
            raise HTTPException(status_code=400, detail="Invalid Apple Music catalog ID.")
        state = request.app.state
        return await state.apple_previews.get(state.db, catalog_id)

    @app.get("/api/status", response_model=StatusOut)
    def status(request: Request, response: Response) -> StatusOut:
        response.headers["X-Music-Brain-Review-Questions"] = "1"
        settings = request.app.state.settings
        db: Database = request.app.state.db
        store: SecretsStore = request.app.state.secrets
        with db.connect() as conn:
            account_rows = list_provider_accounts(conn)
            counts = table_counts(conn)
            runs = list_sync_runs(conn)
            waiting = sum(not item.answer for item in clean_ups.held(conn)) + sum(
                not card["left"] for card in by_hand.cards(conn)
            )
            to_swipe = vibes.waiting(conn)
        accounts = []
        for row in account_rows:
            accounts.append(
                ProviderAccountOut(
                    provider=row["provider"],
                    account_label=row["account_label"],
                    storefront=row["storefront"],
                    apple_likes_mapping=row["apple_likes_mapping"],
                    auth_status=row["auth_status"],
                    last_verified_at=row["last_verified_at"],
                    last_error=row["last_error"],
                    updated_at=row["updated_at"],
                    catalog_cooldown_until=row["catalog_cooldown_until"],
                    secrets=SecretSummary(**store.get_masked_summary(row["provider"])),
                )
            )
        return StatusOut(
            read_only_mode=bool(settings.read_only),
            public_url=settings.public_url,
            spotify_redirect_uri=settings.spotify_redirect_uri,
            spotify_has_write_scopes=set(spotify.SPOTIFY_WRITE_SCOPES).difference(SPOTIFY_SCOPES).issubset(
                spotify.granted_scopes(store)
            ),
            spotify_scopes=list(
                SPOTIFY_SCOPES if settings.read_only else spotify.SPOTIFY_WRITE_SCOPES
            ),
            counts=CountsOut(
                **counts, doubles=double_cards.waiting(settings), clean_ups=waiting,
                swipe=to_swipe,
            ),
            provider_accounts=accounts,
            recent_sync_runs=[SyncRunOut(**run) for run in runs],
        )

    @app.post("/api/setup/spotify/credentials", response_model=CredentialSaveOut)
    async def save_spotify_credentials(
        body: SpotifyCredentialsIn,
        request: Request,
    ) -> CredentialSaveOut:
        store: SecretsStore = request.app.state.secrets
        db: Database = request.app.state.db
        async with provider_lock("spotify"):
            payload, client_changed = spotify.save_app_credentials(
                store,
                body.client_id,
                body.client_secret,
                clear_tokens=body.clear_tokens,
            )
            with db.transaction() as conn:
                auth_status = _spotify_status_after_save(conn, payload, client_changed)
                fields: dict[str, object] = {"auth_status": auth_status, "last_error": None}
                if body.clear_tokens or client_changed:
                    fields["account_label"] = None
                    fields["storefront"] = None
                    fields["last_verified_at"] = None
                update_provider_account(conn, "spotify", **fields)
        return _credential_result(store, "spotify", auth_status)

    @app.get("/api/setup/spotify/authorize", response_model=AuthorizeOut)
    def spotify_authorize(
        request: Request, response: Response, write_scopes: bool | None = None
    ) -> AuthorizeOut:
        settings: Settings = request.app.state.settings
        store: SecretsStore = request.app.state.secrets
        nonce = secrets.token_urlsafe(32)
        try:
            if write_scopes:
                require_writes_enabled(settings)
            wants_writes = not settings.read_only if write_scopes is None else write_scopes
            scopes = spotify.SPOTIFY_WRITE_SCOPES if wants_writes else SPOTIFY_SCOPES
            url = spotify.start_authorization(store, settings.spotify_redirect_uri, nonce, scopes)
        except SpotifyAuthError as exc:
            raise HTTPException(
                status_code=400,
                detail="Save a Spotify client ID and secret before connecting.",
            ) from exc
        response.set_cookie(
            key=SPOTIFY_OAUTH_COOKIE,
            value=nonce,
            max_age=spotify.STATE_TTL_SECONDS,
            httponly=True,
            secure=settings.public_url.startswith("https://"),
            samesite="lax",
            path="/",
        )
        return AuthorizeOut(
            url=url,
            scopes=list(scopes),
            redirect_uri=settings.spotify_redirect_uri,
        )

    @app.get("/auth/spotify/callback")
    @spotify_job("auth")
    async def spotify_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        settings: Settings = request.app.state.settings
        location = await spotify.finish_callback(
            store=request.app.state.secrets,
            db=request.app.state.db,
            settings=settings,
            code=code,
            state=state,
            error=error,
            browser_nonce=request.cookies.get(SPOTIFY_OAUTH_COOKIE),
        )
        redirect = RedirectResponse(location, status_code=302)
        redirect.delete_cookie(
            key=SPOTIFY_OAUTH_COOKIE,
            httponly=True,
            secure=settings.public_url.startswith("https://"),
            samesite="lax",
            path="/",
        )
        return redirect

    @app.post("/api/setup/spotify/test", response_model=ConnectionTestOut)
    @spotify_job("auth")
    async def test_spotify(request: Request) -> ConnectionTestOut:
        result = await spotify.test_connection(request.app.state.secrets, request.app.state.db)
        return ConnectionTestOut(**result)

    @app.delete("/api/setup/{provider}/credentials", response_model=ClearCredentialsOut)
    async def clear_credentials(provider: str, request: Request) -> ClearCredentialsOut:
        if provider != "spotify":
            raise HTTPException(status_code=404, detail="Unknown provider.")
        store: SecretsStore = request.app.state.secrets
        async with provider_lock(provider):
            spotify.clear_stored_credentials(store)
            with request.app.state.db.transaction() as conn:
                reset_provider_account(conn, provider)
        return ClearCredentialsOut(provider=provider, cleared=True, auth_status="unconfigured")

    @app.post("/api/audit/heal-disappeared")
    async def heal_catalog(request: Request, body: HealDisappearedRequest | None = None):
        body = body or HealDisappearedRequest()
        state = request.app.state
        if not body.dry_run and state.settings.read_only:
            raise HTTPException(403, "Read-only mode is enabled")
        busy = "A sync or audit is already running."
        fd = try_acquire_job_lock(state.db.db_path.parent)
        if fd is None:
            raise HTTPException(409, busy)
        try:
            with state.db.connect() as conn:
                if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
                    raise HTTPException(409, busy)
            try:
                return await heal_disappeared(
                    state.db,
                    state.secrets,
                    delay_seconds=state.settings.catalog_search_delay_seconds,
                    **body.model_dump(),
                )
            except ProviderAuthExpired as exc:
                who = getattr(exc, "provider", None) or "provider"
                raise HTTPException(401, f"{who}: authentication expired") from exc
        finally:
            release_job_lock(fd)

    @app.post("/api/audit/album-tracklists")
    async def warm_tracklists(request: Request, body: AlbumTracklistsRequest | None = None):
        state = request.app.state
        db = state.db
        busy = "A sync or audit is already running."
        fd = try_acquire_job_lock(db.db_path.parent)
        if fd is None:
            raise HTTPException(409, busy)
        try:
            with db.connect() as conn:
                if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
                    raise HTTPException(409, busy)
            return await warm_album_tracklists(
                db, state.secrets, body or AlbumTracklistsRequest(),
                state.settings.catalog_search_delay_seconds,
            )
        finally:
            release_job_lock(fd)

    @app.post("/api/audit/artwork-fingerprints")
    async def warm_artwork(request: Request) -> dict[str, int]:
        db = request.app.state.db
        busy = "A sync or audit is already running."

        def collect():
            with db.connect() as conn:
                if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
                    raise HTTPException(409, busy)
                return collect_library_artwork_urls(conn)

        # Keep matching evidence stable during a run, without holding a transaction over HTTP.
        fd = try_acquire_job_lock(db.db_path.parent)
        if fd is None:
            raise HTTPException(409, busy)
        try:
            return await warm_artwork_fingerprints(db, await asyncio.to_thread(collect))
        finally:
            release_job_lock(fd)

    @app.post("/api/audit/run", status_code=202)
    async def run_audit(request: Request, background: BackgroundTasks) -> JSONResponse:
        settings: Settings = request.app.state.settings
        db: Database = request.app.state.db
        store: SecretsStore = request.app.state.secrets
        try:
            run_id = await begin_audit(db, store)
        except AuditInProgress as exc:
            raise HTTPException(status_code=409, detail="An audit is already running.") from exc
        except NoProviderConnected as exc:
            raise HTTPException(
                status_code=400,
                detail="Connect at least one provider before running an audit.",
            ) from exc
        task = asyncio.create_task(execute_audit(settings, db, store, run_id))
        request.app.state.audit_tasks.add(task)
        task.add_done_callback(request.app.state.audit_tasks.discard)

        async def _wait_for_audit() -> None:
            await task

        background.add_task(_wait_for_audit)
        return JSONResponse({"run_id": run_id}, status_code=202)

    @app.get("/api/audit/status")
    def get_audit_status(request: Request, run_id: str | None = None) -> dict[str, object]:
        payload = audit_status(request.app.state.db, run_id=run_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Audit run not found.")
        return _public_payload(request, payload)

    @app.get("/api/audit/latest")
    def get_audit_latest(request: Request) -> dict[str, object]:
        return _public_payload(request, latest_summary(request.app.state.db))

    @app.post("/api/holds/shared-like/resolve")
    def post_shared_like(request: Request, body: SharedLikeIn):
        with _locked_sync_state_change(request.app.state.db) as conn:
            try:
                return resolve_shared_like(conn, body)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    @app.get("/api/holds", response_model=LikeHoldsOut)
    @app.get("/api/likes/holds", response_model=LikeHoldsOut)
    def get_like_holds(
        request: Request,
        q: str = "",
        kind: str = "all",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        try:
            payload = list_like_holds(
                request.app.state.db, q=q, kind=kind, limit=limit, offset=offset
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _public_payload(request, payload)

    @app.get("/api/history", response_model=HistoryOut)
    def get_history(
        request: Request,
        q: str = "",
        kind: str = "all",
        canonical_id: str = "",
        provider: str = "",
        scope: str = "",
        limit: int = 25,
        offset: int = 0,
        event_limit: int = 50,
        event_offset: int = 0,
    ) -> dict[str, object]:
        try:
            payload = list_history(
                request.app.state.db,
                q=q,
                kind=kind,
                canonical_id=canonical_id,
                provider=provider,
                scope=scope,
                limit=limit,
                offset=offset,
                event_limit=event_limit,
                event_offset=event_offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _public_payload(request, payload)

    @app.post("/api/tracks/{source_canonical_id}/merge")
    def post_track_merge(
        source_canonical_id: str, body: MergeTracksIn, request: Request
    ) -> dict[str, object]:
        with _review_errors():
            payload = merge_tracks(
                request.app.state.db, source_canonical_id, body.target_canonical_id,
                expected_bindings=body.expected_bindings, primary_overrides=body.primary_overrides,
                allow_aliases=body.allow_aliases, override_exclusions=body.override_exclusions,
            )
        return _public_payload(request, payload)

    @app.get("/api/audit/split-release-candidates")
    def split_candidates(
        request: Request, q: str = "", classification: str = "all", source: str = "all",
        limit: int = 100, offset: int = 0,
    ):
        with _review_errors(), request.app.state.db.connect() as conn:
            conn.execute("BEGIN")
            result = list_split_release_candidates(
                conn, q=q, classification=classification, source=source, limit=limit, offset=offset
            )
        return _public_payload(request, result)

    @app.post("/api/tracks/{canonical_id}/split-release/preview")
    def preview_release(canonical_id: str, body: SplitReleasePreviewIn, request: Request):
        with _review_errors(), request.app.state.db.connect() as conn:
            conn.execute("BEGIN")
            result = preview_split_release(conn, canonical_id, **body.model_dump())
        return _public_payload(request, result)

    @app.post("/api/tracks/{canonical_id}/split-release")
    def split_release(canonical_id: str, body: SplitReleaseIn, request: Request):
        with _review_errors():
            result = execute_split_release(request.app.state.db, canonical_id, **body.model_dump())
        return _public_payload(request, result)

    @app.post("/api/tracks/{canonical_id}/alias-links")
    def link_alias(canonical_id: str, body: LinkCanonicalAliasIn, request: Request):
        with _review_errors():
            result = link_canonical_aliases(
                request.app.state.db, canonical_id, body.target_canonical_id,
                auto_fill_unavailable=body.auto_fill_unavailable,
                expected_group_revisions=body.expected_group_revisions,
                override_exclusions=body.override_exclusions,
            )
        return _public_payload(request, result)

    @app.delete("/api/tracks/{canonical_id}/alias-links")
    def unlink_alias(
        canonical_id: str,
        request: Request,
        expected_group_id: str | None = None,
        expected_group_revision: int | None = None,
    ):
        with _review_errors():
            return unlink_canonical_alias(
                request.app.state.db,
                canonical_id,
                expected_group_id=expected_group_id,
                expected_group_revision=expected_group_revision,
            )

    @app.put("/api/tracks/{canonical_id}/fallbacks/{provider}")
    def set_fill_in(
        canonical_id: str, provider: str, body: SetProviderFallbackIn, request: Request,
    ):
        with _review_errors():
            return set_provider_fallback(
                request.app.state.db,
                canonical_id,
                provider,
                body.via_canonical_id,
                expected_group_id=body.expected_group_id,
                expected_group_revision=body.expected_group_revision,
            )

    @app.delete("/api/tracks/{canonical_id}/fallbacks/{provider}")
    def clear_fill_in(
        canonical_id: str,
        provider: str,
        request: Request,
        expected_group_id: str | None = None,
        expected_group_revision: int | None = None,
    ):
        with _review_errors():
            return clear_provider_fallback(
                request.app.state.db,
                canonical_id,
                provider,
                expected_group_id=expected_group_id,
                expected_group_revision=expected_group_revision,
            )

    @app.get("/api/audit/tracks")
    def get_audit_tracks(
        request: Request,
        q: str = "",
        provider: str | None = None,
        overlap: str = "all",
        release_state: str = "all",
        liked_only: bool = False,
        ytm_uploads_only: bool = False,
        songs: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        try:
            payload = search_tracks(
                request.app.state.db,
                q=q,
                provider=provider,
                overlap=overlap,
                release_state=release_state,
                liked_only=liked_only,
                ytm_uploads_only=ytm_uploads_only,
                songs=songs,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _public_payload(request, payload)

    @app.get("/api/audit/playlists")
    def get_audit_playlists(request: Request) -> dict[str, object]:
        return _public_payload(request, playlist_audit(request.app.state.db))

    @app.get("/api/doubles")
    def get_doubles(request: Request):
        return _public_payload(request, {"cards": double_cards.cards(request.app.state.settings)})

    @app.post("/api/doubles/{video}", status_code=204)
    def answer_double(video: str, body: double_cards.AnswerIn, request: Request) -> None:
        try:
            double_cards.save_answer(request.app.state.settings, video, body)
        except double_cards.NoSuchCard as exc:
            raise HTTPException(409, "This pair has changed. Reload the page.") from exc

    @app.get("/api/doubles/{video}/audio")
    def double_audio(video: str, request: Request) -> FileResponse:
        if (path := double_cards.audio(request.app.state.settings, video)) is None:
            raise HTTPException(404, "There is no sound for this copy.")
        return FileResponse(
            path, media_type="audio/mp4", headers={"Cache-Control": "private, no-cache"}
        )

    @app.get("/api/clean-ups")
    def get_clean_ups(request: Request):
        with request.app.state.db.connect() as conn:
            return _public_payload(request, {
                "cards": clean_ups.cards(conn), "by_hand": by_hand.cards(conn),
            })

    @app.post("/api/clean-ups/{playlist_id}", status_code=204)
    def answer_clean_up(playlist_id: str, body: clean_ups.AnswerIn, request: Request) -> None:
        db: Database = request.app.state.db
        # A sync that is running has read the answers already.
        fd = try_acquire_job_lock(db.db_path.parent)
        if fd is None:
            raise HTTPException(409, "A sync is running. Try again in a few minutes.")
        try:
            with db.transaction(immediate=True) as conn:
                clean_ups.save_answer(conn, playlist_id, body)
        except clean_ups.Changed as exc:
            raise HTTPException(409, "These songs have changed. Reload the page.") from exc
        finally:
            release_job_lock(fd)

    @app.post("/api/clean-ups/{playlist_id}/{provider}", status_code=204)
    def leave_there(
        playlist_id: str, provider: str, body: by_hand.LeaveIn, request: Request
    ) -> None:
        db: Database = request.app.state.db
        fd = try_acquire_job_lock(db.db_path.parent)
        if fd is None:
            raise HTTPException(409, "A sync is running. Try again in a few minutes.")
        try:
            with db.transaction(immediate=True) as conn:
                if not by_hand.leave(conn, playlist_id, provider, body):
                    raise HTTPException(409, "These songs have changed. Reload the page.")
        finally:
            release_job_lock(fd)

    @app.get("/api/swipe")
    def get_swipe_deck(request: Request) -> dict[str, object]:
        state = request.app.state
        with state.db.connect() as conn:
            return _public_payload(request, vibes.deck(conn))

    @app.get("/api/swipe/{song}/sample", response_model=ApplePreviewOut)
    async def swipe_sample(song: str, request: Request) -> ApplePreviewOut:
        """For a card whose song has no number in Apple's store, such as an upload."""
        state = request.app.state

        def named() -> Named | None:
            with state.db.connect() as conn:
                found = vibes.labels(conn, song)
            return found and Named(*found)

        if (wanted := await asyncio.to_thread(named)) is None:
            raise HTTPException(404, "This card has gone. Reload the page.")
        return await state.apple_previews.get(state.db, wanted)

    @app.post("/api/swipe/{song}", status_code=204)
    def answer_swipe(song: str, body: vibes.AnswerIn, request: Request) -> None:
        with request.app.state.db.transaction(immediate=True) as conn:
            if not vibes.answer(conn, song, body.lists, unlike=body.unlike):
                raise HTTPException(409, "These cards have changed. Reload the page.")

    @app.get("/api/review-questions")
    def get_review_questions(request: Request, summary: bool = False):
        state = request.app.state
        with state.db.connect() as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            result = review_questions.inbox(conn, state.settings.data_dir, summary=summary)
        return _public_payload(request, result)

    @app.get("/api/review-questions/covers/{digest:path}")
    def get_review_cover(request: Request, digest: str) -> Response:
        data = review_questions.cover(request.app.state.settings.data_dir, digest)
        if data is None:
            raise HTTPException(404, "Cover not found.")
        return Response(
            content=data, media_type="image/jpeg",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=86400",
            },
        )

    @app.get("/api/review-questions/{question_id:path}/listen/ytm")
    def listen_to_review_upload(question_id: str, request: Request) -> Response:
        headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
        missing = Response(status_code=404, headers=headers)
        if (
            request.scope["query_string"]
            or request.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in request.headers
        ):
            return missing
        state = request.app.state
        try:
            uri = state.db.db_path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.execute("PRAGMA query_only=ON")
                url = review_pairs.playback_url(conn, state.settings.data_dir, question_id)
        except sqlite3.Error:
            return missing
        if url is None:
            return missing
        return RedirectResponse(url, status_code=302, headers=headers)

    @app.post("/api/review-questions/{question_id}/answer")
    def post_review_answer(
        question_id: str, body: review_questions.AnswerRequest, request: Request
    ):
        return save_review_answers(request, (question_id, body))

    @app.post("/api/review-questions/album-answer")
    def post_album_answer(body: review_questions.AlbumAnswerRequest, request: Request):
        return save_review_answers(request, body)

    def save_review_answers(request, edit):
        state = request.app.state
        with _locked_sync_state_change(state.db) as conn:
            conn.execute("PRAGMA query_only=ON")
            try:
                result = review_questions.inbox(conn, state.settings.data_dir, edit=edit)
            except review_questions.StaleQuestion as exc:
                raise HTTPException(409, "This question has changed. Refresh Review.") from exc
            except review_questions.InvalidAnswer as exc:
                raise HTTPException(422, "Invalid answer for this question.") from exc
            except review_questions.AnswerSaveUncertain as exc:
                raise HTTPException(
                    503, "The answer may have been saved. Reload Review to check before retrying."
                ) from exc
            except review_questions.AnswersUnavailable as exc:
                raise HTTPException(503, "Private review answers are unavailable.") from exc
        return _public_payload(request, result)

    @app.get("/api/audit/reviews")
    @app.get("/api/reviews")
    def get_reviews(
        request: Request,
        status: str = "pending",
        review_id: str | None = None,
        reason: str | None = None,
        q: str = "",
        scope: ReviewScope = "all",
        confidence: ReviewConfidence = "all",
        decision: ReviewDecision = "all",
        with_research: bool = False,
        sort: ReviewSort = "confidence_desc",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        try:
            payload = list_reviews(
                request.app.state.db,
                review_id=review_id,
                status=status,
                reason=reason,
                q=q,
                scope=scope,
                confidence=confidence,
                decision=decision,
                with_research=with_research,
                sort=sort,
                limit=limit,
                offset=offset,
                store=request.app.state.secrets,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _public_payload(request, payload)

    @app.put("/api/reviews/{review_id}/research")
    def put_research(review_id: str, body: ReviewResearchIn, request: Request) -> dict[str, object]:
        with _review_errors():
            payload = put_review_research(
                request.app.state.db, review_id, body, store=request.app.state.secrets
            )
        return _public_payload(request, payload)

    @app.post("/api/reviews/{review_id}/resolve")
    def post_resolve_review(
        review_id: str,
        body: ResolveReviewIn,
        request: Request,
    ) -> dict[str, object]:
        result = _resolve(
            request.app.state.db, review_id, body, individual=True, store=request.app.state.secrets
        )
        return _public_payload(request, result)

    @app.post("/api/reviews/batch-resolve")
    def batch_resolve_reviews(
        body: BatchResolveReviewsRequest, request: Request
    ) -> dict[str, object]:
        succeeded = []
        failed = []
        for item in body.items:
            try:
                succeeded.append(
                    _resolve(
                        request.app.state.db,
                        item.review_id,
                        item,
                        store=request.app.state.secrets,
                    )
                )
            except HTTPException as exc:
                failed.append(
                    {
                        "review_id": item.review_id,
                        "status_code": exc.status_code,
                        "detail": exc.detail,
                    }
                )
            except sqlite3.Error:
                failed.append(
                    {
                        "review_id": item.review_id,
                        "status_code": 500,
                        "detail": "Could not update the review.",
                    }
                )
        return _public_payload(request, {"succeeded": succeeded, "failed": failed})

    @app.post("/api/reviews/{review_id}/undo")
    def post_undo_review(
        review_id: str, request: Request, body: UndoReviewIn | None = None
    ) -> dict[str, object]:
        with _review_errors():
            payload = undo_review(
                request.app.state.db, review_id,
                expected_choice_revision=body.expected_choice_revision if body else None,
            )
        return _public_payload(request, payload)

    @app.get("/api/settings/reconciliation")
    def get_reconciliation(request: Request) -> dict[str, object]:
        db: Database = request.app.state.db
        with db.connect() as conn:
            payload = read_sync_settings(conn)
        return _public_payload(request, payload)

    @app.put("/api/settings/reconciliation")
    def put_reconciliation(body: ReconciliationIn, request: Request) -> dict[str, object]:
        db: Database = request.app.state.db
        with db.transaction(immediate=True) as conn:
            if live_job_running(conn):
                raise HTTPException(409, "Live sync is using these settings. Retry after the run.")
            payload = write_sync_settings(
                conn,
                initial_drift_policy=body.initial_drift_policy,
                apple_likes_mapping=body.apple_likes_mapping,
                max_deletes_per_run=body.max_deletes_per_run,
                max_delete_ratio=body.max_delete_ratio,
            )
        return _public_payload(request, payload)

    @app.patch("/api/playlists/{playlist_id}")
    def patch_playlist(
        playlist_id: str,
        body: PlaylistModeIn,
        request: Request,
    ) -> dict[str, object]:
        db: Database = request.app.state.db
        with _locked_sync_state_change(db) as conn:
            row = conn.execute(
                f"""
                SELECT p.name, p.sync_mode, {ytm_mirror_sql("p.playlist_id")} AS from_ytm_eligible
                FROM playlists AS p
                WHERE p.playlist_id = ? AND p.deleted_at IS NULL
                """,
                (playlist_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Playlist not found.")
            if body.sync_mode == "from_ytm" and not row["from_ytm_eligible"]:
                raise HTTPException(
                    409,
                    "Link a YouTube Music playlist and existing copies you own on Spotify "
                    "and Apple Music. The Apple Music copy must be non-collaborative.",
                )
            modes = {body.sync_mode, row["sync_mode"]}
            if len(modes) > 1:
                # What either sync remembers belongs to the old mode. It
                # starts again from the copies as they are.
                if body.sync_mode == "ignored":
                    conn.execute(
                        "DELETE FROM playlist_sync_state WHERE playlist_id=?", (playlist_id,)
                    )
                else:
                    engine.restart(conn, playlist_id)
            if len(modes) > 1 and "from_ytm" in modes:
                # Never carry deletion authority between sync directions.
                conn.execute(
                    "DELETE FROM pending_removal_evidence "
                    "WHERE source_scope=? OR destination_scope=?",
                    (f"playlist:{playlist_id}", f"playlist:{playlist_id}"),
                )
            conn.execute(
                """
                UPDATE playlists
                SET sync_mode = ?, sync_mode_locked = 1, updated_at = ?
                WHERE playlist_id = ? AND deleted_at IS NULL
                """,
                (body.sync_mode, utcnow(), playlist_id),
            )
        return _public_payload(
            request,
            {
                "playlist_id": playlist_id,
                "name": row["name"],
                "sync_mode": body.sync_mode,
                "sync_mode_locked": True,
            },
        )

    @app.get("/api/sync/automatic")
    def get_automatic_sync(request: Request):
        state = request.app.state
        return _public_payload(request, {
            **sync_status.overview(state.settings, state.db),
            "spotify_requests": sync_status.spotify_requests(state.db),
        })

    @app.get("/api/report")
    def get_report(request: Request):
        state = request.app.state
        return _public_payload(request, library_report(state.settings, state.db))

    @app.get("/", response_model=None)
    def index(request: Request) -> FileResponse | JSONResponse:
        return _spa(request.app.state.settings, "")

    @app.get("/{full_path:path}", response_model=None)
    def spa(full_path: str, request: Request) -> FileResponse | JSONResponse:
        return _spa(request.app.state.settings, full_path)


def _resolve(
    db: Database, review_id: str, body: ResolveReviewIn, *,
    individual: bool = False, store: SecretsStore | None = None,
) -> dict[str, object]:
    with _review_errors():
        expected = (
            {"expected_research_catalog_id": body.expected_research_catalog_id}
            if "expected_research_catalog_id" in body.model_fields_set else {}
        )
        return resolve_review(
            db,
            review_id,
            body.action,
            body.target_canonical_id,
            body.target_provider,
            body.target_catalog_id,
            body.research_catalog_id,
            body.expected_source_canonical_id,
            individual=individual,
            manual_release_choice=body.manual_release_choice,
            expected_choice_revision=body.expected_choice_revision,
            allow_aliases=body.allow_aliases,
            primary_overrides=body.primary_overrides,
            override_exclusions=body.override_exclusions,
            split_provider=body.split_provider,
            store=store,
            **expected,
        )


@contextmanager
def _locked_sync_state_change(db: Database) -> Iterator[sqlite3.Connection]:
    # Automatic sync holds the job lock while planning, before it has a live run row.
    busy = "A sync or audit is using these settings. Retry after the run."
    fd = try_acquire_job_lock(db.db_path.parent)
    if fd is None:
        raise HTTPException(409, busy)
    try:
        with db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM sync_runs WHERE status='running'").fetchone():
                raise HTTPException(409, busy)
            yield conn
    finally:
        release_job_lock(fd)


@contextmanager
def _review_errors() -> Iterator[None]:
    try:
        yield
    except TrackNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except ReviewNotFound as exc:
        raise HTTPException(status_code=404, detail="Review not found.") from exc
    except ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
    except ReviewRejected as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


def _public_payload(request: Request, payload: dict[str, object]) -> dict[str, object]:
    store: SecretsStore = request.app.state.secrets
    secrets: list[dict[str, object]] = []
    for provider in ("spotify", "apple", "ytm"):
        data = store.read(provider)
        if isinstance(data, dict):
            secrets.append(data)
    cleaned = scrub(payload, collect_secret_strings(secrets))
    if isinstance(cleaned, dict):
        return cleaned
    return {"has_audit": False}


def _validation_response(errors: object) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": VALIDATION_DETAIL, "fields": public_validation_fields(errors)},
    )


def _database_ok(db: Database) -> bool:
    try:
        with db.connect() as conn:
            row = conn.execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return False
    return row is not None and int(row[0]) == 1


def _spotify_status_after_save(
    conn: sqlite3.Connection,
    payload: dict[str, object],
    client_changed: bool,
) -> str:
    if client_changed or not payload.get("refresh_token"):
        return "configured"
    row = conn.execute(
        "SELECT auth_status FROM provider_accounts WHERE provider = 'spotify'"
    ).fetchone()
    previous = row["auth_status"] if row is not None else "unconfigured"
    if previous in {"connected", "expired", "error"}:
        return str(previous)
    return "configured"


def _credential_result(store: SecretsStore, provider: str, auth_status: str) -> CredentialSaveOut:
    return CredentialSaveOut(
        provider=provider,
        auth_status=auth_status,
        secrets=SecretSummary(**store.get_masked_summary(provider)),
    )


def resolve_dist_file(dist: Path, full_path: str) -> Path | None:
    """Return a file inside ``dist``, or None when the path escapes it."""
    if not full_path or full_path.endswith("/"):
        return None
    if ".." in Path(full_path).parts:
        return None
    root = dist.resolve()
    candidate = (root / full_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


def _spa(settings: Settings, full_path: str) -> FileResponse | JSONResponse:
    if (
        full_path == "api"
        or full_path.startswith("api/")
        or full_path == "auth"
        or full_path.startswith("auth/")
    ):
        raise HTTPException(status_code=404, detail="Not found")
    index = settings.frontend_dist / "index.html"
    if not index.is_file():
        return JSONResponse(
            {
                "message": "Music Brain API is running, but the frontend is not built yet.",
                "hint": "cd frontend && npm install && npm run build",
                "read_only_mode": bool(settings.read_only),
                "health": "/api/health",
            }
        )
    asset = resolve_dist_file(settings.frontend_dist, full_path)
    if asset is None:
        suffix = Path(full_path).suffix.lower()
        if suffix in _ASSET_SUFFIXES or ".." in Path(full_path).parts:
            raise HTTPException(status_code=404, detail="Not found")
    elif asset != index.resolve():
        # The build names these files after their content, so a new version has a new name.
        kept = {"Cache-Control": "private, max-age=31536000, immutable"}
        return FileResponse(asset, headers=kept if full_path.startswith("assets/") else None)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


app = create_app()
