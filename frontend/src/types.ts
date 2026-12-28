export type AuthStatus = "unconfigured" | "configured" | "connected" | "expired" | "error";

export type Provider = "spotify" | "apple" | "ytm";

export interface SecretSummary {
  configured: boolean;
  has_client_id?: boolean;
  client_id_preview?: string | null;
  has_client_secret?: boolean;
  has_refresh_token?: boolean;
  has_access_token?: boolean;
  expires_at?: number | null;
  saved_at?: string | null;
}

export interface ProviderAccount {
  provider: Provider;
  account_label: string | null;
  storefront: string | null;
  apple_likes_mapping: string;
  auth_status: AuthStatus;
  last_verified_at: string | null;
  catalog_cooldown_until?: string | null;
  last_error: string | null;
  updated_at: string | null;
  secrets: SecretSummary;
}

export interface SyncRun {
  run_id: string;
  mode: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  backup_path: string | null;
  summary_json: unknown;
  error_message: string | null;
}

export interface StatusResponse {
  read_only_mode: boolean;
  public_url: string;
  spotify_redirect_uri: string;
  spotify_has_write_scopes: boolean;
  spotify_scopes: string[];
  counts: {
    tracks: number;
    likes: number;
    playlists: number;
    pending_reviews: number;
    sync_runs: number;
    /** Uploads on YouTube Music twice that wait for an answer; null without a list. */
    doubles?: number | null;
    clean_ups?: number;
    swipe?: number;
  };
  provider_accounts: ProviderAccount[];
  recent_sync_runs: SyncRun[];
}

export interface AuthorizeResponse {
  url: string;
  scopes: string[];
  redirect_uri: string;
}

export interface TestResponse {
  ok: boolean;
  auth_status: AuthStatus;
  detail?: string | null;
  account_label?: string | null;
  storefront?: string | null;
}

export interface AuditStatus {
  running: boolean;
  run_id: string | null;
  stage: string | null;
  detail: string | null;
  started_at: string | null;
  finished_at: string | null;
  status: string | null;
}

export interface OverlapCounts {
  all_three: number;
  spotify_apple: number;
  spotify_ytm: number;
  apple_ytm: number;
  spotify_only: number;
  apple_only: number;
  ytm_only: number;
}

export interface MissingTrack {
  canonical_id: string;
  artist: string;
  title: string;
  album: string;
}

export type PlaylistSyncMode = "two_way" | "from_ytm" | "ignored";

export interface PlaylistAuditRow {
  playlist_id: string;
  name: string;
  sync_mode: PlaylistSyncMode;
  sync_mode_locked?: boolean;
  drift_count: number;
  mirror_eligible?: boolean;
  from_ytm_eligible?: boolean;
  missing_providers?: string[];
  providers: {
    provider: string;
    track_count: number;
    is_owner: boolean;
    is_collaborative: boolean;
  }[];
  only_on_provider: Record<string, number>;
  missing_on: Record<string, MissingTrack[]>;
  warnings: string[];
}

export interface PlaylistsAudit {
  total: number;
  two_way: number;
  from_ytm?: number;
  ignored: number;
  drifted: number;
  playlists: PlaylistAuditRow[];
}

export interface LibraryReport {
  synced_at: string | null;
  songs: number;
  liked: number;
  playlists: number;
  services: OverlapCounts;
  likes: Record<Provider | "all_three", number> | null;
  waiting: Partial<Record<Provider, number>>;
}

export interface TrackProviderRef {
  apple_cloud_status?: "Matched" | "Uploaded" | "Purchased";
  distinct_album?: boolean;
  album?: string;
  artwork_url?: string | null;
  aliases?: {
    id: number;
    apple_cloud_status?: TrackProviderRef["apple_cloud_status"];
    catalog_id: string;
    library_item_id: string | null;
    title?: string;
    album?: string;
    artwork_url?: string | null;
    provider_url?: string | null;
  }[];
  provider: string;
  catalog_id: string | null;
  library_item_id: string | null;
  match_tier: string;
  status: string;
  provider_url?: string | null;
}

export type ProviderFallbacks = Partial<Record<Provider, {
  via_canonical_id: string;
  album: string;
  active: boolean;
}>>;

export type TrackSource = "catalog" | "upload" | "local";

export interface RecordingGroup {
  group_id: string;
  revision: number;
  siblings: {
    source_type?: TrackSource;
    has_ytm_upload?: boolean;
    canonical_id: string;
    title: string;
    album: string;
    artist: string;
    exact_providers: Provider[];
  }[];
  fillable_providers: Provider[];
  fallbacks: ProviderFallbacks;
  used_as_fallback_by: { canonical_id: string; album: string; provider: Provider }[];
}

interface LinkedRelease {
  source_type?: TrackSource;
  recording_group?: RecordingGroup | null;
  provider_fallbacks?: ProviderFallbacks;
}

export interface SplitPick {
  album: string;
  bindings: [Provider, string][];
}

export interface ListeningRecording {
  provider: Provider;
  catalog_id: string;
  album: string;
  title: string;
  duration_ms: number | null;
  provider_url: string;
}

export interface AuditTrack extends LinkedRelease {
  can_split_release?: boolean;
  split_picks?: SplitPick[];
  listening_comparisons?: { review_id: string; note: string; recordings: ListeningRecording[] }[];
  canonical_id: string;
  artist: string;
  title: string;
  album: string;
  isrc: string | null;
  duration_ms: number | null;
  artwork_url?: string | null;
  liked: boolean;
  overlap: string;
  providers: TrackProviderRef[];
  /** The other releases of the song, when the list has one row for each song. */
  releases?: AuditTrack[];
}

export type ReleaseState = "all" | "linked" | "fallbacks" | "split_candidates";

export interface TrackPage {
  total: number;
  limit: number;
  offset: number;
  tracks: AuditTrack[];
}

export type PrimaryOverrides = Partial<Record<Provider, string>>;
export type ReviewBinding = ReviewTrack & { provider: Provider; catalog_id: string; is_alias: boolean };

export interface ReviewTrack extends LinkedRelease {
  apple_cloud_status?: "Matched" | "Purchased" | "Uploaded";
  mixed_release?: { track_count: number; position: number; other_provider: Provider; other_count: number };
  link_fallback?: "confirm" | "set";
  ordered_durations_match?: boolean;
  cover_confirmed_release?: boolean;
  individual_bind_only?: boolean;
  manual_bind_available?: boolean;
  manual_link_available?: boolean;
  owned_link_available?: boolean;
  artwork_match?: "same" | "different" | "unknown";
  artwork_similarity?: number | null;
  tracklist_verdict?: "same" | "different" | "unknown";
  tracklist_overlap?: number | null;
  source_track_count?: number | null;
  candidate_track_count?: number | null;
  requires_alias_link?: boolean;
  album_match?: "same" | "different" | "unknown";
  bindings?: ReviewBinding[];
  in_likes?: boolean;
  playlists?: string[];
  distinct_album?: boolean;
  link_exclusion_blocked?: boolean;
  link_blocking_exclusions?: ReviewTrack["blocking_exclusions"];
  exclusion_blocked?: boolean;
  blocking_exclusions?: {
    exclusion_id: number; provider_a: Provider; catalog_id_a: string; provider_b: Provider; catalog_id_b: string;
  }[];
  merge_aliases?: { provider: Provider; catalog_id: string; primary_catalog_id: string }[];
  canonical_id?: string | null;
  comparison_reason?: string;
  provider?: string | null;
  catalog_id?: string | null;
  artist: string;
  title: string;
  album: string;
  duration_ms?: number | null;
  isrc?: string | null;
  artwork_url?: string | null;
  provider_url?: string | null;
  explicit?: boolean | null;
  content_rating?: string | null;
  audio_traits?: string[];
}

export type ReviewDecision = "all" | "bind_release" | "link_group" | "binding_conflict";
export type ConfidenceTier = "high" | "medium" | "low";

export interface ReviewResearch {
  note: string;
  sources: string[];
  candidate: ReviewTrack | null;
  comparison_reason: string | null;
  resolution: {
    action: "merge";
    research_catalog_id: string;
    expected_source_canonical_id: string;
    target_canonical_id: string | null;
  } | null;
}

export interface ReviewItem extends LinkedRelease {
  decision_kind?: Exclude<ReviewDecision, "all">;
  binding_conflict_reason?: string;
  canonical_id?: string | null;
  choice_revision: string;
  confidence_tier: ConfidenceTier;
  confidence_score: number;
  best_delta_ms: number | null;
  in_likes: boolean;
  in_sync_scope: boolean;
  affected_playlists: string[];
  review_id: string;
  source_provider: string;
  target_provider: string;
  reason: string;
  status: string;
  resolution_action?: string | null;
  replaced_catalog_id?: boolean;
  created_at?: string | null;
  source_in_likes?: boolean;
  source_playlists?: string[];
  source_track: ReviewTrack;
  candidates: ReviewTrack[];
  research?: ReviewResearch | null;
}

export interface ReviewList {
  counts_by_decision?: Record<Exclude<ReviewDecision, "all">, number>;
  total: number;
  counts_by_confidence: Record<ConfidenceTier, number>;
  counts_by_status?: Record<string, number>;
  counts_by_reason?: Record<string, number>;
  reviews: ReviewItem[];
}

export interface ReconciliationSettings {
  initial_drift_policy: string;
  apple_likes_mapping: string;
  max_deletes_per_run: number;
  max_delete_ratio: number;
  updated_at?: string | null;
}

export type LikeHoldKind = "shared_like" | "routine_conflict" | "uncertain_write" | "spotify_save_veto";

export interface LinkedRecording {
  canonical_id: string;
  artist: string;
  title: string;
  source_type: TrackSource | null;
  in_library: boolean;
}

export interface RoutineConflictHold {
  kind: "routine_conflict";
  provider: Provider | null;
  scope: "likes" | "apple_library" | null;
  gain_captured_at: string | null;
  reason: string;
  guidance: string;
}

export interface UncertainWriteHold {
  kind: "uncertain_write";
  provider: Provider;
  scope: "likes" | "apple_library";
  action: "add" | "remove";
  role: "requested" | "alias";
  run_id: string;
  catalog_id: string;
  library_item_id: string | null;
  requested_canonical_id: string;
  aliases: LinkedRecording[];
  unresolved_catalog: boolean;
  identity_uncertain: boolean;
  reason: string;
  guidance: string;
}

export interface SpotifySaveVetoHold {
  kind: "spotify_save_veto";
  provider: "spotify";
  scope: "likes";
  action: "remove";
  persistence: "provisional" | "live" | "provisional_and_live";
  saved_at: string | null;
  save_time_unreadable: boolean;
  reason: string;
  guidance: string;
}

export interface SharedLikeHold {
  kind: "shared_like";
  provider: Provider;
  scope: "likes" | "apple_library";
  catalog_id: string;
  canonical_ids: string[];
  hold_revision: string;
  reason: string;
  guidance: string;
}

export type LikeHold = SharedLikeHold | RoutineConflictHold | UncertainWriteHold | SpotifySaveVetoHold;

export interface LikeHoldSong extends LinkedRecording {
  album: string;
  artwork_url?: string | null;
  liked: boolean | null;
  identity_uncertain: boolean;
  holds: LikeHold[];
}

export interface LikeHoldCounts {
  shared_like?: number;
  songs: number;
  routine_conflict: number;
  uncertain_write: number;
  spotify_save_veto: number;
  identity_uncertain: number;
}

export interface LikeHoldsPage {
  total: number;
  limit: number;
  offset: number;
  counts: LikeHoldCounts;
  warnings: string[];
  songs: LikeHoldSong[];
}

export type HistoryKind =
  | "observation"
  | "plan"
  | "preview"
  | "attempt"
  | "confirmed"
  | "uncertain"
  | "blocker";

export interface HistoryEvent {
  event_id: string;
  recorded_at: string;
  kind: HistoryKind;
  kind_label: string;
  action: "add" | "remove" | null;
  action_label: string | null;
  provider: Provider | null;
  provider_label: string | null;
  scope: string | null;
  place_label: string;
  reason: string | null;
  reason_label: string;
  hold_origin: "direct" | "other_scope" | null;
  hold_label: string | null;
  caused_by_label: string | null;
  explanation: string;
  run_mode: "dry_run" | "live" | "routine" | null;
  run_mode_label: string | null;
  matched_by: "recording" | "catalog" | "scope";
  recorded_artist?: string | null;
  recorded_title?: string | null;
}

export interface HistoryRecording {
  canonical_id: string | null;
  artist: string;
  title: string;
  album: string;
  in_library: boolean;
  matched_by: "recording" | "catalog" | "scope";
  current_library_title?: string;
  events_total?: number;
  events_offset?: number;
  events_truncated: boolean;
  events: HistoryEvent[];
}

export interface HistoryCounts {
  recordings: number;
  events: number;
  observation: number;
  plan: number;
  preview: number;
  attempt: number;
  confirmed: number;
  uncertain: number;
  blocker: number;
}

export interface HistoryPage {
  total: number;
  limit: number;
  offset: number;
  event_limit?: number;
  counts: HistoryCounts;
  limitations: string[];
  recordings: HistoryRecording[];
}

export interface SplitReleaseOptions {
  auto_fill_unavailable: boolean;
  bindings: [string, string][];
  link_as_alias: boolean;
  like_mode: "evidence" | "both" | "keep_original" | "move_to_extracted";
}

export interface SplitBinding {
  provider: Provider;
  catalog_id: string;
  album: string;
  artwork_url?: string | null;
  is_alias: boolean;
  promoted?: boolean;
}

interface SplitLikeChange {
  provider: Provider;
  scope: "likes" | "apple_library";
  catalog_id: string;
  canonical_id: string | null;
}

export interface SplitReleasePreview {
  reviews_effect: {
    review_id: string;
    source_provider: Provider;
    target_provider: Provider;
    reason: string;
    will_resolve: boolean;
  }[];
  split_revision: string;
  extracted_bindings: SplitBinding[];
  remaining_bindings: SplitBinding[];
  recording_group_effect: {
    link_as_alias: boolean;
    redirected_fallbacks: { provider: Provider; canonical_id: string }[];
    auto_fallbacks: { provider: Provider; canonical_id: string | null; via_canonical_id: string | null }[];
  };
  likes_effect: {
    projected_adds: SplitLikeChange[];
    projected_removes: SplitLikeChange[];
    original_liked: boolean;
    extracted_liked: boolean;
    remaining_providers: Provider[];
    extracted_providers: Provider[];
  };
  playlists_effect: {
    playlist_id: string;
    name: string;
    occurrences: {
      item_id: number;
      position: number;
      move: boolean;
      ambiguous: boolean;
      extracted_providers: Provider[];
    }[];
  }[];
  warnings: string[];
}
