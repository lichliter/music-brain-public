"""API request and response models.

Response models list only non-secret fields. FastAPI uses them as a filter so a
handler cannot accidentally return a token, cookie, or client secret.
"""

import math
import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StrictBool,
    field_validator,
    model_validator,
)

from music_brain.ingest.artwork import provider_url, sanitize_artwork_url
from music_brain.matching.normalize import normalize_isrc


class SpotifyCredentialsIn(BaseModel):
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)
    clear_tokens: bool = False

    @field_validator("client_id", "client_secret")
    @classmethod
    def strip_required(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be blank")
        return text


class ApplePreviewOut(BaseModel):
    provider: Literal["apple"] = "apple"
    catalog_id: str
    available: bool
    preview_url: str | None = None
    reason: str | None = None


class SecretSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    configured: bool = False
    has_client_id: bool = False
    client_id_preview: str | None = None
    has_client_secret: bool = False
    has_refresh_token: bool = False
    has_access_token: bool = False
    expires_at: float | None = None
    saved_at: str | None = None


class ProviderAccountOut(BaseModel):
    provider: str
    account_label: str | None = None
    storefront: str | None = None
    apple_likes_mapping: str
    auth_status: str
    last_verified_at: str | None = None
    last_error: str | None = None
    updated_at: str | None = None
    catalog_cooldown_until: str | None = None
    secrets: SecretSummary


class CountsOut(BaseModel):
    tracks: int
    likes: int
    playlists: int
    pending_reviews: int
    sync_runs: int
    doubles: int | None = None  # cards without an answer, if there is a list
    clean_ups: int = 0  # playlists with removals that wait for the owner
    swipe: int = 0  # new likes that may fit a vibe


class SyncRunOut(BaseModel):
    run_id: str
    mode: str
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    backup_path: str | None = None
    summary_json: Any = None
    error_message: str | None = None


class StatusOut(BaseModel):
    read_only_mode: bool
    public_url: str
    spotify_redirect_uri: str
    spotify_has_write_scopes: bool
    spotify_scopes: list[str]
    counts: CountsOut
    provider_accounts: list[ProviderAccountOut]
    recent_sync_runs: list[SyncRunOut]


class AuthorizeOut(BaseModel):
    url: str
    scopes: list[str]
    redirect_uri: str


class CredentialSaveOut(BaseModel):
    provider: str
    auth_status: str
    secrets: SecretSummary


class ConnectionTestOut(BaseModel):
    ok: bool
    auth_status: str
    detail: str | None = None
    account_label: str | None = None
    storefront: str | None = None


class ClearCredentialsOut(BaseModel):
    provider: str
    cleared: bool
    auth_status: str


class ReconciliationIn(BaseModel):
    initial_drift_policy: Literal["union"]
    apple_likes_mapping: Literal["favorites", "library", "both"]
    max_deletes_per_run: int = Field(ge=1, le=1000)
    max_delete_ratio: float = Field(ge=0.01, le=1.0)

    @field_validator("max_deletes_per_run")
    @classmethod
    def reject_bool_cap(cls, value: int) -> int:
        if isinstance(value, bool):
            raise ValueError("must be an integer")
        return value

    @field_validator("max_delete_ratio")
    @classmethod
    def reject_non_finite_ratio(cls, value: float) -> float:
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("must be finite")
        return value


class PlaylistModeIn(BaseModel):
    sync_mode: Literal["two_way", "ignored", "from_ytm"]


def _public_source_url(value: str) -> str:
    if "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise ValueError("Invalid source URL.")
    url = HttpUrl(value)
    host = (url.host or "").rstrip(".")
    if (
        url.scheme != "https"
        or url.username
        or url.password
        or url.port != 443
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+", host)
        or host.endswith(
            (
                ".localhost",
                ".local",
                ".localdomain",
                ".internal",
                ".lan",
                ".home",
                ".arpa",
                ".test",
                ".invalid",
                ".example",
                ".onion",
            )
        )
    ):
        raise ValueError("Use a public HTTPS source URL.")
    return str(url)


class ResearchCandidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    provider: Literal["spotify", "apple", "ytm"]
    catalog_id: str = Field(min_length=1, max_length=64)
    artist: str = Field(min_length=1, max_length=1000)
    title: str = Field(min_length=1, max_length=1000)
    album: str = Field(min_length=1, max_length=1000)
    duration_ms: int = Field(gt=0, le=2_147_483_647)
    isrc: str | None = Field(default=None, max_length=32)
    artwork_url: str | None = Field(default=None, max_length=2083)
    explicit: bool | None = None
    content_rating: Literal["clean", "explicit"] | None = None
    playable: bool | None = None
    audio_traits: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=16
    )

    @model_validator(mode="after")
    def validate_recording(self) -> Self:
        if not provider_url(self.provider, self.catalog_id):
            raise ValueError("Invalid provider catalog ID.")
        if self.artwork_url is not None and not sanitize_artwork_url(self.artwork_url):
            raise ValueError("Invalid artwork URL.")
        if self.isrc is not None:
            normalized = normalize_isrc(self.isrc)
            if normalized is None:
                raise ValueError("Invalid ISRC.")
            self.isrc = normalized
        if self.explicit is not None and self.content_rating is not None:
            if self.explicit != (self.content_rating == "explicit"):
                raise ValueError("Conflicting content ratings.")
        return self


class ReviewResearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    note: str = Field(min_length=1, max_length=4000)
    candidate: ResearchCandidateIn | None = None
    sources: list[Annotated[str, Field(max_length=2083), AfterValidator(_public_source_url)]] = (
        Field(default_factory=list, max_length=5)
    )


type PrimaryOverrides = dict[Literal["spotify", "apple", "ytm"], str]


class MergeTracksIn(BaseModel):
    override_exclusions: bool = Field(default=False, strict=True)
    allow_aliases: bool = Field(default=True, strict=True)
    primary_overrides: PrimaryOverrides | None = None
    target_canonical_id: str = Field(min_length=1)
    expected_bindings: list[tuple[str, str, str, Literal["primary", "alias"]]] | None = None

    @model_validator(mode="after")
    def require_displayed_bindings(self):
        if self.expected_bindings is None and (
            self.primary_overrides is not None or self.override_exclusions
        ):
            raise ValueError("Refresh the library before changing bindings.")
        return self


class SplitReleasePreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bindings: list[tuple[str, str]]
    link_as_alias: bool = Field(default=True, strict=True)
    auto_fill_unavailable: bool = Field(default=True, strict=True)
    like_mode: Literal["evidence", "both", "keep_original", "move_to_extracted"] = "evidence"


class SplitReleaseIn(SplitReleasePreviewIn):
    expected_split_revision: str = Field(min_length=1)
    allow_remote_changes: bool = Field(default=False, strict=True)


class LinkCanonicalAliasIn(BaseModel):
    expected_group_revisions: dict[str, int] | None = None
    target_canonical_id: str = Field(min_length=1)
    auto_fill_unavailable: bool = Field(default=True, strict=True)
    override_exclusions: bool = Field(default=False, strict=True)


class SetProviderFallbackIn(BaseModel):
    expected_group_id: str | None = None
    expected_group_revision: int | None = None
    via_canonical_id: str = Field(min_length=1)


class UndoReviewIn(BaseModel):
    expected_choice_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ResolveReviewIn(BaseModel):
    manual_release_choice: StrictBool = False
    allow_aliases: bool = Field(default=False, strict=True)
    primary_overrides: PrimaryOverrides | None = None
    override_exclusions: bool = Field(default=False, strict=True)
    action: Literal[
        "merge", "link_alias", "keep_separate", "skip", "confirm_bindings", "split_provider"
    ]
    split_provider: Literal["spotify", "apple", "ytm"] | None = None
    target_canonical_id: str | None = None
    target_provider: Literal["spotify", "apple", "ytm"] | None = None
    target_catalog_id: str | None = None
    research_catalog_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_source_canonical_id: str | None = None
    expected_research_catalog_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_choice_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def manual_release_action(self) -> Self:
        if self.manual_release_choice and self.action not in {"merge", "link_alias"}:
            raise ValueError("Only Bind and Link can specify a manual release choice.")
        return self


class BatchReviewItem(ResolveReviewIn):
    action: Literal["merge", "link_alias", "keep_separate", "skip"]
    review_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def individual_decisions_only(self):
        if (
            self.manual_release_choice
            or self.override_exclusions
            or self.allow_aliases
            or self.primary_overrides is not None
            or self.split_provider is not None
        ):
            raise ValueError("Resolve binding changes and exclusion overrides individually.")
        return self


class BatchResolveReviewsRequest(BaseModel):
    items: list[BatchReviewItem] = Field(min_length=1, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def no_manual_release_choice(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("manual_release_choice", False) is not False:
            raise ValueError("A manual release choice requires an individual review.")
        return data


ReviewDecision = Literal["all", "bind_release", "link_group", "binding_conflict"]
ReviewScope = Literal["all", "likes_and_paired", "likes_only"]
ReviewConfidence = Literal["all", "high", "medium", "low"]
ReviewSort = Literal["confidence_desc", "created_asc", "reason"]
CatalogScope = Literal["likes_only", "likes_and_paired", "all_two_way", "owned_playlists"]


PUBLIC_CREDENTIAL_FIELDS = frozenset(
    {
        "client_id",
        "client_secret",
        "clear_tokens",
    }
)
VALIDATION_DETAIL = "Invalid request."


def public_validation_fields(errors: object) -> list[str]:
    """Allowlisted field names only. Submitted values are never returned."""
    if not isinstance(errors, list):
        return []
    found: list[str] = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        loc = error.get("loc")
        if not isinstance(loc, list | tuple):
            continue
        for part in reversed(loc):
            if isinstance(part, str) and part in PUBLIC_CREDENTIAL_FIELDS and part not in found:
                found.append(part)
                break
    return sorted(found)

class LinkedRecordingOut(BaseModel):
    canonical_id: str = Field(min_length=1)
    artist: str
    title: str
    source_type: Literal["catalog", "upload", "local"] | None = None
    in_library: bool


class RoutineConflictHoldOut(BaseModel):
    kind: Literal["routine_conflict"]
    provider: Literal["spotify", "apple", "ytm"] | None = None
    scope: Literal["likes", "apple_library"] | None = None
    gain_captured_at: str | None = None
    reason: str = Field(min_length=1)
    guidance: str = Field(min_length=1)


class UncertainWriteHoldOut(BaseModel):
    kind: Literal["uncertain_write"]
    provider: Literal["spotify", "apple", "ytm"]
    scope: Literal["likes", "apple_library"]
    action: Literal["add", "remove"]
    role: Literal["requested", "alias"]
    run_id: str = Field(min_length=1)
    catalog_id: str
    library_item_id: str | None = None
    requested_canonical_id: str = Field(min_length=1)
    aliases: list[LinkedRecordingOut]
    unresolved_catalog: bool
    identity_uncertain: bool
    reason: str = Field(min_length=1)
    guidance: str = Field(min_length=1)


class SpotifySaveVetoHoldOut(BaseModel):
    kind: Literal["spotify_save_veto"]
    provider: Literal["spotify"] = "spotify"
    scope: Literal["likes"] = "likes"
    action: Literal["remove"] = "remove"
    persistence: Literal["provisional", "live", "provisional_and_live"]
    saved_at: str | None = None
    save_time_unreadable: bool = False
    reason: str = Field(min_length=1)
    guidance: str = Field(min_length=1)


class SharedLikeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["spotify", "apple", "ytm"]
    scope: Literal["likes", "apple_library"]
    catalog_id: str = Field(min_length=1)
    canonical_ids: list[str] = Field(min_length=2)
    expected_hold_revision: str = Field(min_length=1)
    action: Literal["unlike_all", "keep_one"]
    keep_canonical_id: str | None = None


class SharedLikeHoldOut(BaseModel):
    kind: Literal["shared_like"]
    provider: Literal["spotify", "apple", "ytm"]
    scope: Literal["likes", "apple_library"]
    catalog_id: str
    canonical_ids: list[str]
    hold_revision: str
    reason: str
    guidance: str


LikeHoldOut = Annotated[
    RoutineConflictHoldOut | UncertainWriteHoldOut | SpotifySaveVetoHoldOut | SharedLikeHoldOut,
    Field(discriminator="kind"),
]


class LikeHoldSongOut(LinkedRecordingOut):
    album: str
    artwork_url: str | None = None
    liked: bool | None = None
    identity_uncertain: bool
    holds: list[LikeHoldOut]


class LikeHoldCountsOut(BaseModel):
    shared_like: int = Field(default=0, exclude_if=lambda count: not count)
    songs: int
    routine_conflict: int
    uncertain_write: int
    spotify_save_veto: int
    identity_uncertain: int


class LikeHoldsOut(BaseModel):
    total: int
    limit: int
    offset: int
    counts: LikeHoldCountsOut
    warnings: list[str]
    songs: list[LikeHoldSongOut]


HistoryKind = Literal[
    "observation", "plan", "preview", "attempt", "confirmed", "uncertain", "blocker"
]


class HistoryEventOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str
    recorded_at: str
    kind: HistoryKind
    kind_label: str
    action: Literal["add", "remove"] | None = None
    action_label: str | None = None
    provider: Literal["spotify", "apple", "ytm"] | None = None
    provider_label: str | None = None
    scope: str | None = None
    place_label: str
    reason: str | None = None
    reason_label: str
    hold_origin: Literal["direct", "other_scope"] | None = None
    hold_label: str | None = None
    caused_by_label: str | None = None
    explanation: str
    run_mode: Literal["dry_run", "live", "routine"] | None = None
    run_mode_label: str | None = None
    matched_by: Literal["recording", "catalog", "scope"]
    recorded_artist: str | None = None
    recorded_title: str | None = None


class HistoryRecordingOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    canonical_id: str | None = None
    artist: str
    title: str
    album: str
    in_library: bool
    matched_by: Literal["recording", "catalog", "scope"]
    current_library_title: str = ""
    events_total: int = 0
    events_offset: int = 0
    events_truncated: bool = False
    events: list[HistoryEventOut]


class HistoryCountsOut(BaseModel):
    recordings: int
    events: int
    observation: int
    plan: int
    preview: int
    attempt: int
    confirmed: int
    uncertain: int
    blocker: int


class HistoryOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    total: int
    limit: int
    offset: int
    event_limit: int = 50
    counts: HistoryCountsOut
    limitations: list[str]
    recordings: list[HistoryRecordingOut]
