-- Music Brain canonical schema (migration 1).
-- Idempotent: every CREATE uses IF NOT EXISTS. Tombstones use deleted_at.
-- Provider rows keep both catalog ids and library/playlist item ids.

CREATE TABLE IF NOT EXISTS tracks (
    canonical_id TEXT PRIMARY KEY,
    isrc TEXT,
    norm_artist TEXT NOT NULL DEFAULT '',
    norm_title TEXT NOT NULL DEFAULT '',
    norm_album TEXT NOT NULL DEFAULT '',
    display_artist TEXT NOT NULL DEFAULT '',
    display_title TEXT NOT NULL DEFAULT '',
    display_album TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER,
    source_type TEXT DEFAULT 'catalog' CHECK (
        source_type IS NULL OR source_type IN ('catalog', 'upload', 'local')
    ),
    local_file_path TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    artwork_url TEXT
);

CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks (isrc);
CREATE INDEX IF NOT EXISTS idx_tracks_norm_artist_title ON tracks (norm_artist, norm_title);

CREATE TABLE IF NOT EXISTS track_provider_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    catalog_id TEXT,
    library_item_id TEXT,
    match_tier TEXT NOT NULL DEFAULT 'unmatched' CHECK (
        match_tier IN ('isrc', 'strict_meta', 'manual', 'unmatched')
    ),
    match_confidence REAL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'unavailable', 'needs_review')
    ),
    raw_json TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (canonical_id, provider)
);

CREATE INDEX IF NOT EXISTS idx_tpm_provider_catalog
    ON track_provider_map (provider, catalog_id);
CREATE INDEX IF NOT EXISTS idx_tpm_provider_library
    ON track_provider_map (provider, library_item_id);

CREATE TABLE IF NOT EXISTS likes (
    canonical_id TEXT PRIMARY KEY REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    is_liked INTEGER NOT NULL DEFAULT 1 CHECK (is_liked IN (0, 1)),
    liked_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS playlists (
    playlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sync_mode TEXT NOT NULL DEFAULT 'two_way' CHECK (
        sync_mode IN ('two_way', 'ignored', 'from_ytm')
    ),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT,
    sync_mode_locked INTEGER NOT NULL DEFAULT 0 CHECK (sync_mode_locked IN (0, 1))
);

CREATE TABLE IF NOT EXISTS playlist_provider_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL REFERENCES playlists (playlist_id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    provider_playlist_id TEXT NOT NULL,
    is_owner INTEGER NOT NULL DEFAULT 1 CHECK (is_owner IN (0, 1)),
    is_collaborative INTEGER NOT NULL DEFAULT 0 CHECK (is_collaborative IN (0, 1)),
    snapshot_id TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (provider, provider_playlist_id),
    UNIQUE (playlist_id, provider)
);

-- The same recording may appear more than once. ``id`` is the occurrence.
-- Provider item ids live in playlist_item_provider_map, one row per occurrence.
CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL REFERENCES playlists (playlist_id) ON DELETE CASCADE,
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    added_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    deleted_at TEXT,
    provider_item_meta_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_playlist_items_playlist
    ON playlist_items (playlist_id, position);

CREATE TABLE IF NOT EXISTS playlist_item_provider_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_item_id INTEGER NOT NULL REFERENCES playlist_items (id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    provider_item_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (playlist_item_id, provider),
    UNIQUE (provider, provider_item_id)
);

CREATE TABLE IF NOT EXISTS sync_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    scope TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    captured_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    latest_read_complete INTEGER NOT NULL DEFAULT 1 CHECK (latest_read_complete IN (0, 1)),
    UNIQUE (provider, scope)
);

CREATE TABLE IF NOT EXISTS review_queue (
    review_id TEXT PRIMARY KEY,
    source_provider TEXT NOT NULL CHECK (source_provider IN ('spotify', 'apple', 'ytm')),
    target_provider TEXT NOT NULL CHECK (target_provider IN ('spotify', 'apple', 'ytm')),
    canonical_id TEXT REFERENCES tracks (canonical_id) ON DELETE SET NULL,
    source_track_json TEXT NOT NULL,
    candidates_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'resolved', 'skipped')
    ),
    resolution_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    resolved_at TEXT,
    research_json TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('audit', 'dry_run', 'live')),
    status TEXT NOT NULL CHECK (
        status IN ('running', 'succeeded', 'paused_safety', 'paused_auth', 'failed')
    ),
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    finished_at TEXT,
    backup_path TEXT,
    summary_json TEXT,
    error_message TEXT
);

-- At most one running job across audit, dry run, and live sync.
CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_runs_single_running
    ON sync_runs (status) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS provider_accounts (
    provider TEXT PRIMARY KEY CHECK (provider IN ('spotify', 'apple', 'ytm')),
    account_label TEXT,
    storefront TEXT,
    apple_likes_mapping TEXT NOT NULL DEFAULT 'undecided' CHECK (
        apple_likes_mapping IN ('undecided', 'favorites', 'library', 'both')
    ),
    auth_status TEXT NOT NULL DEFAULT 'unconfigured' CHECK (
        auth_status IN ('unconfigured', 'configured', 'connected', 'expired', 'error')
    ),
    last_verified_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    catalog_cooldown_until TEXT
);

INSERT INTO provider_accounts (provider) VALUES ('spotify') ON CONFLICT (provider) DO NOTHING;
INSERT INTO provider_accounts (provider) VALUES ('apple') ON CONFLICT (provider) DO NOTHING;
INSERT INTO provider_accounts (provider) VALUES ('ytm') ON CONFLICT (provider) DO NOTHING;

-- Ordered provider pairs the user chose to keep distinct. (a, b) and (b, a) share one row.
CREATE TABLE IF NOT EXISTS manual_exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_a TEXT NOT NULL CHECK (provider_a IN ('spotify', 'apple', 'ytm')),
    catalog_id_a TEXT NOT NULL,
    provider_b TEXT NOT NULL CHECK (provider_b IN ('spotify', 'apple', 'ytm')),
    catalog_id_b TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (provider_a, catalog_id_a, provider_b, catalog_id_b)
);

-- Which resolved reviews still support an exclusion. Undo drops one link.
CREATE TABLE IF NOT EXISTS manual_exclusion_reviews (
    exclusion_id INTEGER NOT NULL REFERENCES manual_exclusions (id) ON DELETE CASCADE,
    review_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (exclusion_id, review_id)
);

CREATE TABLE IF NOT EXISTS sync_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_drift_policy TEXT NOT NULL DEFAULT 'union' CHECK (
        initial_drift_policy IN ('union', 'prefer_spotify', 'prefer_apple', 'prefer_ytm')
    ),
    apple_likes_mapping TEXT NOT NULL DEFAULT 'favorites' CHECK (
        apple_likes_mapping IN ('favorites', 'library', 'both')
    ),
    max_deletes_per_run INTEGER NOT NULL DEFAULT 25,
    max_delete_ratio REAL NOT NULL DEFAULT 0.10,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

INSERT INTO sync_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- Durable intent for non-idempotent playlist requests awaiting a receipt.
CREATE TABLE IF NOT EXISTS pending_playlist_writes (
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    remote_id TEXT,
    entries_json TEXT NOT NULL,
    PRIMARY KEY (provider, scope)
);

-- Migration 20. Upgrades use this DDL up to, but excluding, the Migration 22 marker.
CREATE TABLE IF NOT EXISTS track_provider_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    catalog_id TEXT NOT NULL CHECK (trim(catalog_id, ' ' || char(9) || char(10) || char(13)) != ''),
    library_item_id TEXT,
    raw_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (provider, catalog_id)
);
CREATE INDEX IF NOT EXISTS idx_alias_owner ON track_provider_aliases (canonical_id, provider);
CREATE INDEX IF NOT EXISTS idx_alias_library ON track_provider_aliases (provider, library_item_id);

-- Known identities. Negative IDs distinguish aliases from mutable primary rows.
-- A binding alone does not authorize adding a copy. The planner checks each target.
CREATE VIEW IF NOT EXISTS track_provider_bindings AS
SELECT id, canonical_id, provider, catalog_id, library_item_id, raw_json, status, match_tier, updated_at
FROM track_provider_map
UNION ALL
SELECT -id, canonical_id, provider, catalog_id, library_item_id, raw_json, 'active', 'manual', updated_at
FROM track_provider_aliases;

-- Reserve provisional ids too. Even an inactive claim must never change owners silently.
CREATE TRIGGER IF NOT EXISTS alias_insert_owner BEFORE INSERT ON track_provider_aliases
WHEN EXISTS (SELECT 1 FROM track_provider_map
             WHERE provider=NEW.provider AND catalog_id=NEW.catalog_id)
BEGIN SELECT RAISE(ABORT, 'Catalog ID already has a primary binding'); END;
CREATE TRIGGER IF NOT EXISTS alias_update_owner BEFORE UPDATE OF provider, catalog_id ON track_provider_aliases
WHEN EXISTS (SELECT 1 FROM track_provider_map
             WHERE provider=NEW.provider AND catalog_id=NEW.catalog_id)
BEGIN SELECT RAISE(ABORT, 'Catalog ID already has a primary binding'); END;
CREATE TRIGGER IF NOT EXISTS primary_insert_owner BEFORE INSERT ON track_provider_map
WHEN EXISTS (SELECT 1 FROM track_provider_aliases
             WHERE provider=NEW.provider AND catalog_id=NEW.catalog_id)
BEGIN SELECT RAISE(ABORT, 'Catalog ID already has an alias binding'); END;
CREATE TRIGGER IF NOT EXISTS primary_update_owner BEFORE UPDATE OF provider, catalog_id ON track_provider_map
WHEN EXISTS (SELECT 1 FROM track_provider_aliases
             WHERE provider=NEW.provider AND catalog_id=NEW.catalog_id)
BEGIN SELECT RAISE(ABORT, 'Catalog ID already has an alias binding'); END;

-- Migration 22. Recording alias groups, per-provider fill-in pointers, and fallback Like claims.
CREATE TABLE IF NOT EXISTS recording_groups (
    group_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS recording_group_members (
    canonical_id TEXT PRIMARY KEY REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    group_id TEXT NOT NULL REFERENCES recording_groups (group_id) ON DELETE CASCADE,
    fallback_rank INTEGER NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_rgm_group
    ON recording_group_members (group_id, fallback_rank, canonical_id);

CREATE TABLE IF NOT EXISTS recording_group_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('link', 'unlink', 'merge_groups', 'set_fallback', 'clear_fallback', 'undo')),
    review_id TEXT,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- Explicit per-provider fill-in pointer: when canonical_id lacks an exact match on provider,
-- via_canonical_id (in the same recording_group) supplies its active exact binding on provider.
CREATE TABLE IF NOT EXISTS track_provider_fallbacks (
    canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    via_canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (canonical_id, provider),
    CHECK (canonical_id != via_canonical_id)
);

CREATE INDEX IF NOT EXISTS idx_tpf_via
    ON track_provider_fallbacks (provider, via_canonical_id);

-- Reference-counted logical Like claims backed by a physical provider Like.
CREATE TABLE IF NOT EXISTS like_fallback_claims (
    provider TEXT NOT NULL CHECK (provider IN ('spotify', 'apple', 'ytm')),
    scope TEXT NOT NULL,
    physical_catalog_id TEXT NOT NULL,
    binding_canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    logical_canonical_id TEXT NOT NULL REFERENCES tracks (canonical_id) ON DELETE CASCADE,
    representation TEXT NOT NULL CHECK (representation IN ('exact', 'recording_fallback', 'detached')),
    group_id TEXT,
    group_revision INTEGER,
    library_item_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (provider, scope, physical_catalog_id, logical_canonical_id)
);

CREATE INDEX IF NOT EXISTS idx_lfc_logical
    ON like_fallback_claims (provider, scope, logical_canonical_id);

-- Migration 23. Last complete shared Like losses and outstanding user choices.
CREATE TABLE IF NOT EXISTS shared_like_absences (
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    physical_catalog_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (provider, scope, physical_catalog_id)
);

CREATE TABLE IF NOT EXISTS shared_like_resolutions (
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    physical_catalog_id TEXT NOT NULL,
    owners_json TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('keep_one','unlike_all')),
    keep_canonical_id TEXT,
    canonical_id TEXT NOT NULL REFERENCES tracks(canonical_id) ON DELETE CASCADE,
    resolved_at TEXT NOT NULL,
    destination TEXT NOT NULL,
    destination_scope TEXT NOT NULL,
    target_json TEXT,
    PRIMARY KEY (canonical_id, destination, destination_scope)
);

-- Staging retires a lost fallback before dispatching removals to its peers.
-- These identities are recovery evidence only, never active ownership claims.
CREATE TABLE IF NOT EXISTS pending_like_sources (
    canonical_id TEXT NOT NULL REFERENCES pending_like_writes ON DELETE CASCADE,
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    binding_canonical_id TEXT NOT NULL,
    physical_catalog_id TEXT NOT NULL,
    library_item_id TEXT,
    PRIMARY KEY (canonical_id, provider, scope)
);

INSERT OR IGNORE INTO shared_like_absences
SELECT c.provider,c.scope,c.physical_catalog_id,s.captured_at
FROM like_fallback_claims c JOIN sync_snapshots s
ON c.provider=s.provider AND c.scope=s.scope AND s.latest_read_complete
WHERE NOT EXISTS (SELECT 1 FROM json_each(s.snapshot_json) j
                  WHERE j.value->>'catalog_id'=c.physical_catalog_id)
GROUP BY c.provider,c.scope,c.physical_catalog_id HAVING count(*)>1;

-- Migration 24. Concert discovery has its own cache, lock and usage ledger.
CREATE TABLE IF NOT EXISTS concert_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    location_name TEXT NOT NULL DEFAULT 'Chicago, IL',
    latitude REAL NOT NULL DEFAULT 41.85,
    longitude REAL NOT NULL DEFAULT -87.65,
    radius_miles INTEGER NOT NULL DEFAULT 25,
    jambase_metro_id TEXT NOT NULL DEFAULT '',
    track_scope TEXT NOT NULL DEFAULT 'all_active',
    refresh_cadence TEXT NOT NULL DEFAULT 'monthly',
    lookahead_days INTEGER NOT NULL DEFAULT 180,
    jambase_monthly_budget INTEGER NOT NULL DEFAULT 850,
    last_refresh_at TEXT,
    jambase_since TEXT,
    jambase_through TEXT,
    jambase_full_at TEXT
);
INSERT OR IGNORE INTO concert_settings(id) VALUES (1);

CREATE TABLE IF NOT EXISTS concert_feeds (
    feed_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'auto',
    enabled INTEGER NOT NULL DEFAULT 1,
    etag TEXT,
    last_modified TEXT,
    last_success_at TEXT
);
CREATE TABLE IF NOT EXISTS concert_favorite_venues (
    venue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    norm_city TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    city TEXT NOT NULL DEFAULT '',
    calendar_url TEXT,
    feed_id INTEGER REFERENCES concert_feeds(feed_id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(norm_name, norm_city)
);
CREATE TABLE IF NOT EXISTS concert_events (
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    feed_id INTEGER REFERENCES concert_feeds(feed_id) ON DELETE CASCADE,
    start_date TEXT NOT NULL,
    event_json TEXT NOT NULL,
    PRIMARY KEY(source, source_event_id)
);
CREATE INDEX IF NOT EXISTS concert_dates ON concert_events(start_date);
CREATE TABLE IF NOT EXISTS concert_artist_ignores (
    norm_artist TEXT NOT NULL,
    source TEXT NOT NULL,
    source_artist_key TEXT NOT NULL,
    PRIMARY KEY(norm_artist, source, source_artist_key)
);
CREATE TABLE IF NOT EXISTS concert_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    progress TEXT,
    results TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS concert_one_running ON concert_runs(status)
    WHERE status = 'running';
CREATE TABLE IF NOT EXISTS concert_api_usage (
    source TEXT NOT NULL,
    period_key TEXT NOT NULL,
    period_end TEXT,
    calls INTEGER NOT NULL DEFAULT 0,
    remaining INTEGER,
    PRIMARY KEY(source, period_key)
);

-- Migration 26. Perceptual fingerprints of public album thumbnails.
CREATE TABLE IF NOT EXISTS artwork_fingerprints (
    url TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    dhash TEXT,
    vhash TEXT,
    rgb4 TEXT,
    width INTEGER,
    height INTEGER,
    fetched_at TEXT NOT NULL
);

-- Migration 27. Read-only catalog release evidence, scoped to the storefront.
CREATE TABLE IF NOT EXISTS album_tracklists (
    provider TEXT NOT NULL,
    album_id TEXT NOT NULL,
    storefront TEXT NOT NULL DEFAULT '',
    album_name TEXT NOT NULL DEFAULT '',
    album_type TEXT,
    track_count INTEGER NOT NULL,
    tracks_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok','error','incomplete')),
    error TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (provider, album_id, storefront)
);
CREATE TABLE IF NOT EXISTS track_album_refs (
    provider TEXT NOT NULL,
    catalog_id TEXT NOT NULL,
    storefront TEXT NOT NULL DEFAULT '',
    album_id TEXT,
    disc_number INTEGER,
    track_number INTEGER,
    total_tracks INTEGER,
    album_type TEXT,
    status TEXT NOT NULL CHECK (status IN ('ok','error','not_found')),
    error TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (provider, catalog_id, storefront)
);
CREATE INDEX IF NOT EXISTS idx_track_album_refs_album
    ON track_album_refs(provider, album_id, storefront);
