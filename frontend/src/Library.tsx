import { Badge, Button, Dialog, Popover, Select, Tooltip } from "@radix-ui/themes";
import {
  ArrowRight, ChartNoAxesColumn, ChevronLeft, ChevronRight, Clock3, Ellipsis, ExternalLink,
  Heart, LayoutGrid, Link2, List, Music2, Plus, Search, SlidersHorizontal, X,
} from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  api, ApiError, clearProviderFallback, linkAlias, mergeTracks,
  setProviderFallback, unlinkAlias,
} from "./api";
import { ReleaseSplit } from "./ReleaseSplit";
import { ProviderIcon } from "./ProviderIcon";
import { PreviewScope, useTrackPreview } from "./TrackPreview";
import type {
  AuditTrack, Provider, ProviderAccount, ReleaseState,
  StatusResponse, TrackPage, TrackProviderRef,
} from "./types";
import { Artwork, formatDuration, PROVIDER_NAME, useCatalogCooldown } from "./ui";
import "./library.css";

const SERVICE_STATE = {
  unconfigured: "Not connected", configured: "Ready to connect", connected: "Connected",
  expired: "Sign in again", error: "Connection error",
};
const SERVICE_FILTERS: Record<string, string> = { ...PROVIDER_NAME, ytm_uploads: "YouTube uploads" };
const MATCHES: Record<string, string> = {
  all: "Any number", all_three: "All three services", two_services: "Two services", single_service: "One service",
};
const RELEASES: Record<ReleaseState, string> = {
  all: "All releases", linked: "Linked releases", fallbacks: "Using fill-ins", split_candidates: "Split candidates",
};
const TIER: Record<string, string> = {
  isrc: "ISRC", strict_meta: "Metadata", manual: "Manual", unmatched: "Single",
};

function ServiceTile({ account }: { account: ProviderAccount }) {
  const cooldown = useCatalogCooldown(account.catalog_cooldown_until);
  const state = account.auth_status;
  return (
    <a className="service-tile" href={`#setup/${account.provider}`}>
      <ProviderIcon provider={account.provider} size={42} />
      <div>
        <strong>{PROVIDER_NAME[account.provider]}</strong>
        <span className={`service-state ${cooldown ? "expired" : state}`}>
          {cooldown ? `Cooling down until ${cooldown}` : SERVICE_STATE[state]}
        </span>
      </div>
      <span className="service-action">
        {state === "unconfigured" ? <Plus size={18} /> : <ChevronRight size={18} />}
      </span>
    </a>
  );
}

function LibraryHeader({ status, searching, likedOnly }: {
  status: StatusResponse; searching: boolean; likedOnly: boolean;
}) {
  const { counts, provider_accounts: accounts } = status;
  const connected = accounts.some(account => account.auth_status === "connected");
  const hasMusic = counts.tracks > 0 || counts.playlists > 0;
  // Settings has the services. They are only shown here while one needs a sign-in.
  const settled = hasMusic && accounts.every(account => account.auth_status === "connected");
  return (
    <>
      <section className={hasMusic ? "library-hero has-music" : "library-hero"} data-searching={searching} aria-labelledby="library-title">
        <h1 id="library-title">Your library</h1>
        {hasMusic ? (
          <p className="library-counts">
            {likedOnly
              ? <a href="#overview">{counts.tracks.toLocaleString()} {counts.tracks === 1 ? "track" : "tracks"}</a>
              : <span>{counts.tracks.toLocaleString()} {counts.tracks === 1 ? "track" : "tracks"}</span>}
            {likedOnly
              ? <strong aria-current="true">{counts.likes.toLocaleString()} liked</strong>
              : <a href="#overview/liked">{counts.likes.toLocaleString()} liked</a>}
            <a href="#playlists">{counts.playlists.toLocaleString()} {counts.playlists === 1 ? "playlist" : "playlists"}</a>
          </p>
        ) : (
          <p>{connected ? "Scan your connected services to bring in your music." : "All your songs and playlists in one place."}</p>
        )}
        {!hasMusic && (connected
          ? <a className="hero-action" href="#audit"><ChartNoAxesColumn size={18} />Scan library</a>
          : <a className="hero-action" href="#setup"><Plus size={19} />Connect a service</a>)}
      </section>
      {!settled && <section className="services" aria-label="Music services">
        <div className="section-heading">
          <h2>Music services</h2>
          <a className="manage-link" href="#setup">Manage <ArrowRight size={16} /></a>
        </div>
        <div className="service-tiles">
          {accounts.map(account => <ServiceTile key={account.provider} account={account} />)}
        </div>
      </section>}
    </>
  );
}

export function Library({ status, likedOnly, onLikedOnlyChange, query, searchBar, clearSearch, revision, onMerged }: {
  onMerged: () => void; searchBar: ReactNode; onLikedOnlyChange: (enabled: boolean) => void;
  status: StatusResponse; likedOnly: boolean; query: string; clearSearch: () => void; revision: number;
}) {
  const [service, setService] = useState("all");
  const [overlap, setOverlap] = useState("all");
  const [releaseState, setReleaseState] = useState<ReleaseState>("all");
  const [grid, setGrid] = useState(false);
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<{ path: string; page?: TrackPage; error?: string }>();
  const list = useRef<HTMLElement>(null);

  const filters = [service, overlap, releaseState].filter(value => value !== "all").length + (likedOnly ? 1 : 0);
  const params = new URLSearchParams({ limit: "50" });
  if (query) params.set("q", query);
  if (service === "ytm_uploads") params.set("ytm_uploads_only", "true");
  else if (service !== "all") params.set("provider", service);
  if (overlap !== "all") params.set("overlap", overlap);
  // One row for each song, unless the question is about its releases.
  if (releaseState === "all") params.set("songs", "true");
  else params.set("release_state", releaseState);
  if (likedOnly) params.set("liked_only", "true");
  // A new search or filter starts on the first page, including when a search is cleared.
  const search = params.toString();
  const [lastSearch, setLastSearch] = useState(search);
  if (lastSearch !== search) {
    setLastSearch(search);
    setOffset(0);
  }
  const path = `/api/audit/tracks?${search}&offset=${offset}`;
  const page = result?.path === path ? result.page : undefined;
  const error = result?.path === path ? result.error : undefined;

  useEffect(() => {
    const controller = new AbortController();
    api<TrackPage>(path, { signal: controller.signal }).then(next => {
      if (controller.signal.aborted) return;
      if (offset && offset >= next.total) {
        setOffset(0);
        return;
      }
      setResult({ path, page: next });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ path, error: "Couldn’t load tracks." });
    });
    return () => controller.abort();
  }, [path, offset, retry, revision]);

  function changePage(next: number) {
    setOffset(next);
    list.current?.scrollIntoView({ block: "start" });
    list.current?.focus({ preventScroll: true });
  }

  function reset() {
    setService("all");
    setOverlap("all");
    setReleaseState("all");
    if (likedOnly) onLikedOnlyChange(false);
  }

  return (
    <>
      <LibraryHeader status={status} searching={!!query} likedOnly={likedOnly} />
      <section ref={list} aria-label="Tracks" tabIndex={-1} className="track-browser">
        <div className="section-heading">
          <h2>{likedOnly && !query && filters === 1 ? "Liked songs" : query || filters ? "Tracks" : "All tracks"}
            {page && page.total > 0 && <span className="track-count">{page.total.toLocaleString()}</span>}
          </h2>
          {searchBar}
          <div className="list-tools">
            <Popover.Root>
              <Popover.Trigger>
                <button className="filter-trigger" aria-label="Filter tracks" data-active={filters > 0}>
                  <SlidersHorizontal size={16} /><span>Filters</span>{filters > 0 && <b>{filters}</b>}
                </button>
              </Popover.Trigger>
              <Popover.Content width="280px" aria-label="Track filters">
                <div className="track-filters">
                  <strong>Likes</strong>
                  <Select.Root value={likedOnly ? "liked" : "all"} onValueChange={value => onLikedOnlyChange(value === "liked")}>
                    <Select.Trigger aria-label="Likes" />
                    <Select.Content>
                      <Select.Item value="all">All tracks</Select.Item>
                      <Select.Item value="liked">Liked songs</Select.Item>
                    </Select.Content>
                  </Select.Root>
                  <strong>Music service</strong>
                  <Select.Root value={service} onValueChange={setService}>
                    <Select.Trigger aria-label="Music service" />
                    <Select.Content>
                      <Select.Item value="all">All services</Select.Item>
                      {Object.entries(SERVICE_FILTERS).map(([id, name]) => <Select.Item key={id} value={id}>{name}</Select.Item>)}
                    </Select.Content>
                  </Select.Root>
                  <strong>Available on</strong>
                  <Select.Root value={overlap} onValueChange={setOverlap}>
                    <Select.Trigger aria-label="Available on" />
                    <Select.Content>
                      {Object.entries(MATCHES).map(([id, name]) => <Select.Item key={id} value={id}>{name}</Select.Item>)}
                    </Select.Content>
                  </Select.Root>
                  <strong>Releases</strong>
                  <Select.Root value={releaseState} onValueChange={value => setReleaseState(value as ReleaseState)}>
                    <Select.Trigger aria-label="Releases" />
                    <Select.Content>
                      {Object.entries(RELEASES).map(([id, name]) => <Select.Item key={id} value={id}>{name}</Select.Item>)}
                    </Select.Content>
                  </Select.Root>
                  <div>
                    <Button color="gray" variant="soft" onClick={reset} disabled={!filters}>Reset</Button>
                    <Popover.Close><Button>Done</Button></Popover.Close>
                  </div>
                </div>
              </Popover.Content>
            </Popover.Root>
            <div className="view-options" role="group" aria-label="View">
              <button aria-label="List view" aria-pressed={!grid} onClick={() => setGrid(false)}><List size={18} /></button>
              <button aria-label="Grid view" aria-pressed={grid} onClick={() => setGrid(true)}><LayoutGrid size={16} /></button>
            </div>
          </div>
        </div>
        {!!filters && <div className="filter-chips">
          {likedOnly && <button onClick={() => onLikedOnlyChange(false)}>Liked songs<X size={14} /></button>}
          {service !== "all" && <button onClick={() => setService("all")}>{SERVICE_FILTERS[service]}<X size={14} /></button>}
          {overlap !== "all" && <button onClick={() => setOverlap("all")}>{MATCHES[overlap]}<X size={14} /></button>}
          {releaseState !== "all" && <button onClick={() => setReleaseState("all")}>{RELEASES[releaseState]}<X size={14} /></button>}
        </div>}
        {releaseState === "split_candidates" && !error && <p className="split-filter-note">
          Tracks with aliases or past merges that span multiple albums.
        </p>}
        {error && <div role="alert" className="list-error">{error}
          <Button variant="soft" onClick={() => { setResult(undefined); setRetry(n => n + 1); }}>Retry</Button>
        </div>}
        {!page && !error && <p className="muted" role="status">Loading tracks…</p>}
        {page && page.tracks.length === 0 && (
          <div className="empty-library" role="status">
            {likedOnly && !query && filters === 1 ? <>
              <div className="sleeves" aria-hidden="true"><Music2 size={27} /></div>
              <h3>No liked songs yet</h3>
              <p>Songs you like on your services will show up here.</p>
              <Button variant="soft" onClick={() => onLikedOnlyChange(false)}>Show all tracks</Button>
            </> : query || filters ? <>
              <Search size={30} />
              <h3>No matching tracks</h3>
              <Button variant="soft" onClick={() => { reset(); clearSearch(); }}>Clear search and filters</Button>
            </> : <>
              <div className="sleeves" aria-hidden="true"><Music2 size={27} /></div>
              <h3>No tracks yet</h3>
              <p>Your tracks will appear here after your first library scan.</p>
            </>}
          </div>
        )}
        {page && page.tracks.length > 0 && <>
          {!grid && <div aria-hidden="true" className="track-layout track-labels">
            <span>#</span><span>Title</span><span className="album">Album</span>
            <span>Services</span><Clock3 className="runtime" size={15} />
          </div>}
          <ol className={grid ? "track-grid" : "track-list"} start={offset + 1}>
            {page.tracks.map((track, index) => <Track key={track.canonical_id} track={track} number={offset + index + 1}
              onMerged={() => { setRetry(n => n + 1); onMerged(); }} />)}
          </ol>
          {page.total > page.limit && <div className="pagination">
            <Button variant="soft" color="gray" aria-label="Previous page" disabled={!offset}
              onClick={() => changePage(offset - page.limit)}><ChevronLeft size={16} /></Button>
            <span>{(offset + 1).toLocaleString()}–{(offset + page.tracks.length).toLocaleString()} of {page.total.toLocaleString()}</span>
            <Button variant="soft" color="gray" aria-label="Next page" disabled={offset + page.tracks.length >= page.total}
              onClick={() => changePage(offset + page.limit)}><ChevronRight size={16} /></Button>
          </div>}
        </>}
      </section>
    </>
  );
}

function isYouTubeUpload(binding: object) {
  return "is_ytm_upload" in binding && binding.is_ytm_upload === true;
}

type TrackBinding = TrackProviderRef | NonNullable<TrackProviderRef["aliases"]>[number];

function appleCloudStatus(item: TrackProviderRef, binding: TrackBinding) {
  if (item.provider !== "apple" || item.status !== "active") return;
  if ("provider" in binding && binding.provider !== "apple") return;
  if ("status" in binding && binding.status !== "active") return;
  const status = binding.apple_cloud_status;
  if (status === "Matched" || status === "Uploaded" || status === "Purchased") return status;
}

function bindingLabel(item: TrackProviderRef, binding: TrackBinding) {
  const status = appleCloudStatus(item, binding);
  if (status) return ` · ${status}`;
  return isYouTubeUpload(binding) ? " · Upload" : "";
}

function labels(track: AuditTrack) {
  return {
    title: track.title || "Untitled", artist: track.artist || "Unknown artist",
    length: formatDuration(track.duration_ms),
  };
}

function Tags({ tags }: { tags: ReturnType<typeof trackBadges> }) {
  return tags.map(({ label, color }) => <Badge key={label} color={color}>{label}</Badge>);
}

function trackBadges(track: AuditTrack) {
  const badges: { label: string; color: "ruby" | "violet" }[] = [];
  const statuses = new Set<string>();
  for (const item of track.providers) {
    for (const binding of [item, ...(item.aliases ?? [])]) {
      const status = appleCloudStatus(item, binding);
      if (status) statuses.add(status);
    }
  }
  for (const status of statuses) badges.push({ label: `Apple · ${status}`, color: "ruby" });
  if ("has_ytm_upload" in track && track.has_ytm_upload === true) {
    badges.push({ label: "YouTube upload", color: "violet" });
  } else if (!badges.length && track.source_type === "upload") {
    badges.push({ label: "Upload", color: "violet" });
  }
  return badges;
}

/** Where a song is: a linked release counts too, and a link to open it comes first. */
function songServices(releases: AuditTrack[]) {
  const bindings = releases.flatMap(release => release.providers);
  return Object.keys(PROVIDER_NAME).flatMap(provider => {
    const here = bindings.filter(binding => binding.provider === provider);
    return here.find(binding => binding.provider_url?.startsWith("https://")) ?? here.slice(0, 1);
  });
}

function Track({ track: song, number, onMerged }: { track: AuditTrack; number: number; onMerged: () => void }) {
  const [open, setOpen] = useState(false);
  const [shown, setShown] = useState("");
  const [conflict, setConflict] = useState("");
  function refreshConflict(message: string) {
    setConflict(message);
    onMerged();
  }
  const [activePreview, setActivePreview] = useState<string | null>(null);
  const releases = [song, ...song.releases ?? []];
  const liked = releases.some(release => release.liked);
  const songArtwork = releases.find(release => release.artwork_url)?.artwork_url;
  const songTags = [...new Map(releases.flatMap(trackBadges).map(tag => [tag.label, tag])).values()];
  const badgeLabel = songTags.map(({ label }) => label === "Upload" ? ", upload" : `, ${label}`).join("");
  // The details show one release at a time.
  const track = releases.find(release => release.canonical_id === shown) ?? song;
  const { title, artist, length } = labels(track);
  function close() {
    setOpen(false);
    setShown("");
    setConflict("");
    setActivePreview(null);
  }
  return (
    <li className="track-layout song">
      <span className="track-number">{number}</span>
      <Dialog.Root open={open} onOpenChange={next => next ? setOpen(true) : close()}>
        <Dialog.Trigger>
          <button className="song-title" aria-label={`Details for ${labels(song).title} by ${labels(song).artist}${badgeLabel}${song.recording_group ? ", linked releases" : ""}`}>
            <Artwork url={songArtwork} size={46} />
            <span>
              <strong>{labels(song).title}{song.recording_group &&
                <Link2 className="linked-icon" aria-label="Linked releases" size={14} />}</strong>
              <span>{labels(song).artist}</span>
              {songTags.length > 0 && <span className="song-badges"><Tags tags={songTags} /></span>}
            </span>
          </button>
        </Dialog.Trigger>
        <Dialog.Content maxWidth="440px" className="song-dialog">
          <Dialog.Close><button className="round-control dialog-close" aria-label="Close details"><X size={18} /></button></Dialog.Close>
          <Artwork url={track.artwork_url} size={140} />
          <Dialog.Title mt="4" mb="1">{title}</Dialog.Title>
          <Dialog.Description color="gray" size="2">
            {artist}{track.album && ` · ${track.album}`}{length && ` · ${length}`}
          </Dialog.Description>
          <div className="track-meta">
            <Tags tags={trackBadges(track)} />
            {track.liked && <span><Heart fill="currentColor" size={14} /> Liked</span>}
            {track.isrc && <span>ISRC {track.isrc}</span>}
          </div>
          <PreviewScope.Provider value={[activePreview, setActivePreview]}>
            {track.providers.map(item => <ProviderDetail key={item.provider} item={item} title={title} />)}
          </PreviewScope.Provider>
          {track.providers.flatMap(item => item.aliases?.map(alias => (
            <div className="provider-detail" key={alias.id}>
              <ProviderIcon provider={item.provider} />
              <div className="provider-match">
                <strong>{PROVIDER_NAME[item.provider]} alias{bindingLabel(item, alias)} · {alias.catalog_id}</strong>
                <span>{alias.title || title} · {alias.album || track.album}</span>
              </div>
              {alias.provider_url?.startsWith("https://") && (
                <a href={alias.provider_url} target="_blank" rel="noopener noreferrer"
                  aria-label={`Open alias ${alias.catalog_id}`}><ExternalLink size={17} /></a>
              )}
            </div>
          )) ?? [])}
          {conflict && <span role="alert">{conflict}</span>}
          <TrackActions key={track.canonical_id} source={track} onConflict={refreshConflict} onStart={() => setConflict("")}
            onShow={song.releases && (id => { setShown(id); setConflict(""); setActivePreview(null); })}
            onGroupChanged={() => { setConflict(""); onMerged(); }}
            onMerged={() => { close(); onMerged(); }} />
        </Dialog.Content>
      </Dialog.Root>
      <span className="album">{song.album || "—"}</span>
      <div className="song-services">
        {songServices(releases).map(({ provider, provider_url }) => {
          const icon = <ProviderIcon provider={provider} size={20} />;
          const label = PROVIDER_NAME[provider];
          return provider_url?.startsWith("https://") ? (
            <Tooltip key={provider} content={`Open in ${label}`}>
              <a href={provider_url} target="_blank" rel="noopener noreferrer" aria-label={`Open in ${label}`}>{icon}</a>
            </Tooltip>
          ) : <span key={provider} role="img" aria-label={label}>{icon}</span>;
        })}
      </div>
      <span className="runtime">{labels(song).length ?? "—"}</span>
      {liked && <Heart className="song-heart" aria-label="Liked" size={16} fill="currentColor" />}
      <Ellipsis className="song-more" size={19} aria-hidden="true" />
    </li>
  );
}

function ProviderDetail({ item, title }: { item: TrackProviderRef; title: string }) {
  const upload = isYouTubeUpload(item);
  const { toggle, player } = useTrackPreview(upload ? {} : item, title);
  const name = PROVIDER_NAME[item.provider];
  return (
    <div className="provider-detail">
      <ProviderIcon provider={item.provider} />
      <div className="provider-match">
        <strong>{name}{bindingLabel(item, item)}</strong>
        <span>{TIER[item.match_tier] ?? item.match_tier} · {item.catalog_id}</span>
      </div>
      {toggle}
      {item.provider_url?.startsWith("https://") && (
        <a href={item.provider_url} target="_blank" rel="noopener noreferrer" aria-label={`Open in ${name}`}>
          <ExternalLink size={17} />
        </a>
      )}
      {player}
    </div>
  );
}

function LinkedReleases({ track, onChanged, onConflict, onShow }: {
  track: AuditTrack; onChanged: () => void; onConflict: (message: string) => void; onShow?: (id: string) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const id = track.canonical_id;
  const group = track.recording_group;
  if (!group) return null;

  async function edit(action: () => Promise<unknown>) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await action();
      onChanged();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConfirm(false);
        onConflict(err.message);
      } else setError(err instanceof Error ? err.message : "Couldn’t save this change.");
    } finally {
      setBusy(false);
    }
  }

  return <section className="linked-releases" aria-label="Linked releases">
    <strong><Link2 size={15} /> Linked releases</strong>
    {group.siblings.map(sibling => {
      const text = <>
        {sibling.album || sibling.title} · {sibling.artist}
        {sibling.source_type === "upload" && <Badge ml="1" color="violet">Upload</Badge>}
      </>;
      return onShow ? <button key={sibling.canonical_id} className="linked-release" onClick={() => onShow(sibling.canonical_id)}>
        <span>{text}</span>
        {sibling.exact_providers.map(provider =>
          <span key={provider} role="img" aria-label={PROVIDER_NAME[provider]}><ProviderIcon provider={provider} size={16} /></span>)}
        <ChevronRight size={16} />
      </button> : <div key={sibling.canonical_id}>{text}</div>;
    })}
    {Object.entries(track.provider_fallbacks ?? {}).map(([provider, pointer]) => (
      <div className="release-row" key={provider}>
        <span>{PROVIDER_NAME[provider]} via {pointer.album || pointer.via_canonical_id}
          {!pointer.active && " (inactive)"}</span>
        <Button size="1" color="gray" variant="soft" disabled={busy}
          aria-label={`Clear ${PROVIDER_NAME[provider]} fill-in`}
          onClick={() => edit(() => clearProviderFallback(id, provider as Provider, group.group_id, group.revision))}>Clear fill-in</Button>
      </div>
    ))}
    {group.fillable_providers.map(provider => {
      const options = group.siblings.filter(s => s.source_type !== "local"
        && (provider !== "spotify" || (s.source_type ?? "catalog") === "catalog")
        && s.exact_providers.includes(provider)
        && track.provider_fallbacks?.[provider]?.via_canonical_id !== s.canonical_id);
      return options.length > 0 && <div key={provider} className="release-row">
        <span>{PROVIDER_NAME[provider]}</span>
        <Select.Root size="1" value="" disabled={busy} onValueChange={via => edit(() => setProviderFallback(id, provider, via, group.group_id, group.revision))}>
          <Select.Trigger aria-label={`Set ${PROVIDER_NAME[provider]} fill-in`} placeholder="Set fill-in…" />
          <Select.Content>
            {options.map(s => <Select.Item key={s.canonical_id} value={s.canonical_id}>{s.album || s.title}</Select.Item>)}
          </Select.Content>
        </Select.Root>
      </div>;
    })}
    {group.used_as_fallback_by.map(item => <span key={item.canonical_id + item.provider}>
      Fills in for {item.album || item.canonical_id} on {PROVIDER_NAME[item.provider]}
    </span>)}
    {confirm ? <>
      <span>Separate this release from the group? This clears all fill-ins to and from this release.</span>
      <div className="merge-actions">
        <Button size="1" color="gray" variant="soft" disabled={busy} onClick={() => setConfirm(false)}>Cancel</Button>
        <Button size="1" color="red" disabled={busy} onClick={() => edit(() => unlinkAlias(id, group.group_id, group.revision))}>Confirm separation</Button>
      </div>
    </> : <Button size="1" variant="ghost" color="red" disabled={busy} onClick={() => setConfirm(true)}>Separate from group</Button>}
    {error && <span role="alert">{error}</span>}
  </section>;
}

function TrackActions({ source, onMerged, onGroupChanged, onConflict, onStart, onShow }: {
  source: AuditTrack; onMerged: () => void; onGroupChanged: () => void;
  onConflict: (message: string) => void; onStart: () => void; onShow?: (id: string) => void;
}) {
  const [splitting, setSplitting] = useState(false);
  const [query, setQuery] = useState<string | null>(null);
  const [linking, setLinking] = useState(false);
  const [autoFill, setAutoFill] = useState(true);
  const [matches, setMatches] = useState<AuditTrack[]>();
  const [target, setTarget] = useState<AuditTrack>();
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (query === null || target) return;
    setMatches(undefined);
    setError("");
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const page = await api<TrackPage>(`/api/audit/tracks?limit=50&q=${encodeURIComponent(query)}`,
          { signal: controller.signal });
        if (!controller.signal.aborted) setMatches(page.tracks.filter(t =>
          t.canonical_id !== source.canonical_id && t.source_type !== "local" &&
          (linking || (t.source_type ?? "catalog") === (source.source_type ?? "catalog")) &&
          (!linking || !source.recording_group ||
            source.recording_group.group_id !== t.recording_group?.group_id)));
      } catch {
        if (!controller.signal.aborted) setError("Couldn’t search the library.");
      }
    }, 200);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query, source.canonical_id, source.source_type, source.recording_group, target, linking]);

  async function confirm() {
    if (!target || saving) return;
    setSaving(true);
    try {
      if (linking) await linkAlias(source, target, autoFill);
      else await mergeTracks(source, target);
      onMerged();
    } catch (err) {
      if (linking && err instanceof ApiError && err.status === 409) {
        setTarget(undefined);
        setQuery(null);
        onConflict(err.message);
      } else setError(err instanceof Error ? err.message : "Couldn’t save this change.");
      setSaving(false);
    }
  }

  function search(link: boolean) {
    onStart();
    setLinking(link);
    setQuery(source.title);
  }

  if (query === null) return <>
    {!splitting && <LinkedReleases track={source} onConflict={onConflict} onChanged={onGroupChanged} onShow={onShow} />}
    <ReleaseSplit track={source} onChanged={onMerged}
      onStart={() => { onStart(); setSplitting(true); }}
      onCancel={() => setSplitting(false)}
      onConflict={message => { setSplitting(false); onConflict(message); }} />
    {!splitting && source.source_type !== "local" && <section className="linked-releases" aria-label="Match another library track">
      <strong>Match another library track</strong>
      {!source.recording_group && <div className="auto-fill">
        <Button variant="soft" onClick={() => search(false)}>Bind</Button>
        <span>Combine copies of the same release.</span>
      </div>}
      <div className="auto-fill">
        <Button variant="soft" onClick={() => search(true)}>Link</Button>
        <span>Same recording on separate releases.</span>
      </div>
    </section>}
  </>;
  return (
    <div className="track-merge">
      {target && linking ? <>
        <strong>Link to {target.title} by {target.artist}</strong>
        <span>{target.album} · {target.canonical_id}</span>
        <span>Both releases keep their own likes and playlist entries. Existing linked releases join the same group.</span>
        <label className="auto-fill">
          <input type="checkbox" checked={autoFill} onChange={e => setAutoFill(e.target.checked)} />
          Set fill-ins for missing services
        </label>
        <div className="merge-actions">
          <Button variant="soft" color="gray" disabled={saving} onClick={() => setTarget(undefined)}>Back</Button>
          <Button disabled={saving} onClick={confirm}>{saving ? "Linking…" : "Confirm link"}</Button>
        </div>
      </> : target ? <>
        <strong>Bind to {target.title} by {target.artist}</strong>
        <span>{target.album} · {target.canonical_id}</span>
        {source.providers.map(binding => {
          const kept = target.providers.find(p => p.provider === binding.provider)?.catalog_id;
          return <div key={binding.provider}>
            <strong>{PROVIDER_NAME[binding.provider]}</strong>{" "}
            {kept && kept !== binding.catalog_id
              ? <>Keep {kept} as primary. Save {binding.catalog_id} as an alias.</>
              : <>Keep {binding.catalog_id} as primary.</>}
          </div>;
        })}
        {[source, target].flatMap(track => track.providers.flatMap(binding =>
          (binding.aliases ?? []).map(alias => (
            <span key={alias.id}>{PROVIDER_NAME[binding.provider]} · Keep {alias.catalog_id} as an alias.</span>
          ))))}
        <span>All playlist copies and existing aliases move to the selected track. This can’t be undone.</span>
        <span>Sync keeps existing copies in place. For new Likes and playlist entries, it can choose another verified audio copy.</span>
        <div className="merge-actions">
          <Button variant="soft" color="gray" disabled={saving} onClick={() => setTarget(undefined)}>Back</Button>
          <Button disabled={saving} onClick={confirm}>{saving ? "Binding…" : "Confirm bind"}</Button>
        </div>
      </> : <>
        <label>{linking ? "Find another release of this recording" : "Choose the copy of this release to keep"}
          <input type="search" autoFocus value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <div className="merge-results">
          {matches?.map(match => (
            <button key={match.canonical_id} onClick={() => setTarget(match)}>
              <strong>{match.title} · {match.artist}{match.source_type === "upload" && <Badge ml="1" color="violet">Upload</Badge>}</strong>
              <span>{match.album} · {formatDuration(match.duration_ms)} · {match.canonical_id}</span>
              {match.providers.map(p => <span key={p.provider}>{PROVIDER_NAME[p.provider]} · {p.catalog_id}</span>)}
            </button>
          ))}
          {!error && !matches?.length && <span role="status">{matches ? "No other tracks found." : "Searching…"}</span>}
        </div>
        <Button variant="soft" color="gray" onClick={() => setQuery(null)}>Cancel</Button>
      </>}
      {error && <span role="alert">{error}</span>}
    </div>
  );
}
