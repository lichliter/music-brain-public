import { Button, Callout } from "@radix-ui/themes";
import { ChevronLeft, ChevronRight, Music, Search, ShieldAlert, ShieldCheck } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { api, ApiError } from "./api";
import type { LikeHold, LikeHoldCounts, LikeHoldSong, LikeHoldsPage, Provider, SharedLikeHold } from "./types";
import { formatTime, PROVIDER_NAME, TrackSourceBadge } from "./ui";
import "./holds.css";

const PAGE_SIZE = 25;
type HoldFilter = "all" | LikeHold["kind"];
const FILTERS: { kind: HoldFilter; label: string; count: keyof LikeHoldCounts }[] = [
  { kind: "all", label: "All", count: "songs" },
  { kind: "shared_like", label: "Shared Likes", count: "shared_like" },
  { kind: "routine_conflict", label: "Conflicting copies", count: "routine_conflict" },
  { kind: "uncertain_write", label: "Interrupted changes", count: "uncertain_write" },
  { kind: "spotify_save_veto", label: "Spotify save times", count: "spotify_save_veto" },
];
const KIND_TITLE = {
  shared_like: "Missing shared Like",
  routine_conflict: "Conflicting copies",
  uncertain_write: "Interrupted change",
  spotify_save_veto: "Spotify save time",
};
const PERSISTENCE = {
  provisional: "Provisional, for this checkpoint",
  live: "Live Liked songs checkpoint",
  provisional_and_live: "Provisional and live checkpoint",
};

export type HoldSummary = { count: number; incomplete: boolean } | "unavailable";

export function holdWarning(holds: HoldSummary | null) {
  return holds === "unavailable" ? "Hold count unavailable" : holds?.incomplete ? "Hold count incomplete" : null;
}

export function summarizeHolds(page: LikeHoldsPage): HoldSummary {
  if (!Number.isSafeInteger(page?.counts?.songs) || page.counts.songs < 0 || !Array.isArray(page.warnings)) {
    return "unavailable";
  }
  return { count: page.counts.songs, incomplete: page.warnings.length > 0 };
}

export function HoldsPanel({ query, clearSearch, onCount }: {
  query: string;
  clearSearch: () => void;
  onCount?: (count: HoldSummary) => void;
}) {
  const [kind, setKind] = useState<HoldFilter>("all");
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{ path: string; page?: LikeHoldsPage; error?: string }>();
  const list = useRef<HTMLElement>(null);
  const filters = `${kind}\n${query}`;
  const [lastFilters, setLastFilters] = useState(filters);
  if (lastFilters !== filters) {
    setLastFilters(filters);
    setOffset(0);
  }
  const params = new URLSearchParams({ kind, limit: String(PAGE_SIZE), offset: String(offset) });
  if (query) params.set("q", query);
  const path = "/api/likes/holds?" + params.toString();
  const loaded = result?.path === path ? result : undefined;
  const report = loaded?.page;
  const error = loaded?.error;

  useEffect(() => {
    const controller = new AbortController();
    api<LikeHoldsPage>(path, { signal: controller.signal }).then(next => {
      if (controller.signal.aborted) return;
      if (offset && offset >= next.total) {
        setOffset(0);
        return;
      }
      setResult({ path, page: next });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ path, error: "Couldn’t load Likes holds." });
    });
    return () => controller.abort();
  }, [path, offset, attempt]);

  useEffect(() => {
    if (error) onCount?.("unavailable");
    else if (report && kind === "all" && !query) onCount?.(summarizeHolds(report));
  }, [error, report, kind, query, onCount]);

  function changePage(next: number) {
    setOffset(next);
    list.current?.scrollIntoView({ block: "start" });
    list.current?.focus({ preventScroll: true });
  }

  const narrowed = Boolean(query) || kind !== "all";

  return (
    <section ref={list} className="holds-page" tabIndex={-1} aria-busy={!report && !error} aria-label="Likes holds">
      <p className="holds-lead">
        Each hold limits a different Likes change. A later Spotify save blocks removing the song from
        Spotify only. You can resolve a missing shared Like here. A preview leaves all holds in place.
      </p>
      <fieldset className="hold-filters">
        <legend>Hold type</legend>
        <div className="hold-options">
          {FILTERS.map(filter => (
            <label key={filter.kind}>
              <input
                type="radio"
                name="hold-kind"
                value={filter.kind}
                checked={kind === filter.kind}
                onChange={() => setKind(filter.kind)}
              />
              {filter.label}
              {report && <span className="hold-count">{(report.counts[filter.count] ?? 0).toLocaleString()}</span>}
            </label>
          ))}
        </div>
      </fieldset>
      {report && report.warnings.map(warning => (
        <Callout.Root key={warning} color="amber" role="status" mb="3">
          <Callout.Text>{warning}</Callout.Text>
        </Callout.Root>
      ))}
      {error && (
        <div role="alert" className="list-error">
          {error}
          <Button type="button" variant="soft" onClick={() => { setResult(undefined); setAttempt(value => value + 1); }}>
            Retry
          </Button>
        </div>
      )}
      {!report && !error && <p role="status" className="muted">Loading holds…</p>}
      {report && (
        <p className="holds-summary">
          {report.total.toLocaleString()} {report.total === 1 ? "song" : "songs"}
          {kind === "all" && report.counts.identity_uncertain > 0 && (
            <> · {report.counts.identity_uncertain.toLocaleString()} with uncertain identity</>
          )}
        </p>
      )}
      {report && kind !== "all" && report.total > 0 && (
        <p className="holds-keep">Other holds on these songs stay visible.</p>
      )}
      {report && report.songs.length === 0 && (
        <div className="empty-panel" role="status">
          {narrowed ? (
            <>
              <Search size={28} aria-hidden="true" />
              <h2>No matching songs</h2>
              <p>No held song matches this search or hold type.</p>
              <Button type="button" variant="soft" onClick={() => { setKind("all"); clearSearch(); }}>
                Clear search and filters
              </Button>
            </>
          ) : report.warnings.length > 0 ? (
            <>
              <ShieldAlert size={28} aria-hidden="true" />
              <h2>Holds could not be fully checked</h2>
              <p>
                No held songs were found in the records that could be read. That is not a confirmation
                that nothing is held.
              </p>
            </>
          ) : (
            <>
              <ShieldCheck size={28} aria-hidden="true" />
              <h2>No songs are held</h2>
              <p>Sync is not waiting on a conflicting Like, an interrupted Likes change, or a Spotify save-time veto.</p>
            </>
          )}
        </div>
      )}
      {report && report.songs.length > 0 && (
        <>
          <ul className="hold-list">
            {report.songs.map(song => <HoldCard key={song.canonical_id} song={song} onResolved={() => setAttempt(value => value + 1)} />)}
          </ul>
          {report.total > report.limit && (
            <div className="pagination">
              <Button type="button" variant="soft" color="gray" aria-label="Previous page" disabled={!offset}
                onClick={() => changePage(offset - report.limit)}>
                <ChevronLeft size={16} />
              </Button>
              <span>
                {(offset + 1).toLocaleString()}–{(offset + report.songs.length).toLocaleString()} of {report.total.toLocaleString()}
              </span>
              <Button type="button" variant="soft" color="gray" aria-label="Next page"
                disabled={offset + report.songs.length >= report.total}
                onClick={() => changePage(offset + report.limit)}>
                <ChevronRight size={16} />
              </Button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function HoldCard({ song, onResolved }: { song: LikeHoldSong; onResolved: () => void }) {
  const titleId = useId();
  const title = song.title || "Untitled recording";
  const artist = song.artist || (song.in_library ? "Unknown artist" : "No local metadata");
  return (
    <li>
      <article className="hold-card" aria-labelledby={titleId}>
        <div className="hold-heading">
          <span className="hold-mark" aria-hidden="true"><Music size={16} strokeWidth={1.7} /></span>
          <div>
            <h2 id={titleId}>{title}</h2>
            <p>{artist}{song.album ? ` · ${song.album}` : ""}</p>
            <p className="hold-state">
              {libraryState(song)} {song.in_library && <TrackSourceBadge source={song.source_type} />}
            </p>
            <p className="hold-id"><span className="visually-hidden">Recording ID </span>{song.canonical_id}</p>
            {song.identity_uncertain && <p className="hold-flag">Identity uncertain</p>}
          </div>
        </div>
        <div className="hold-holds">
          {song.holds.map(hold => <HoldDetail key={holdKey(hold)} hold={hold} song={song} onResolved={onResolved} />)}
        </div>
      </article>
    </li>
  );
}

function HoldDetail({ hold, song, onResolved }: {
  hold: LikeHold; song: LikeHoldSong; onResolved: () => void;
}) {
  const titleId = useId();
  const rows = facts(hold);
  return (
    <section className="hold-detail" aria-labelledby={titleId}>
      <h3 id={titleId}>{KIND_TITLE[hold.kind]}</h3>
      {rows.length > 0 && (
        <dl className="hold-facts">
          {rows.map(row => (
            <div key={row.label}>
              <dt>{row.label}</dt>
              <dd>{row.value}</dd>
            </div>
          ))}
        </dl>
      )}
      <p className="hold-reason">{hold.reason}</p>
      {hold.kind === "uncertain_write" && hold.aliases.length > 0 && (
        <>
          <h4>Other recordings</h4>
          <ul className="hold-links">
            {hold.aliases.map(alias => (
              <li key={alias.canonical_id}>
                <strong>{alias.title || alias.canonical_id}</strong>
                <span className="hold-link-artist">{alias.in_library ? (alias.artist || "Unknown artist") : "Not in the local library"}</span>
                {alias.in_library && <TrackSourceBadge source={alias.source_type} />}
              </li>
            ))}
          </ul>
        </>
      )}
      <div className="hold-resolve">
        <h4>How to resolve</h4>
        <p>{hold.guidance}</p>
        {hold.kind === "shared_like" && (
          <SharedLikeActions hold={hold} song={song} onResolved={onResolved} />
        )}
      </div>
    </section>
  );
}

function SharedLikeActions({ hold, song, onResolved }: {
  hold: SharedLikeHold; song: LikeHoldSong; onResolved: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function resolve(keep: boolean) {
    const label = keep ? `Keep only ${song.album || song.canonical_id} liked` : "Unlike every release listed here";
    if (!window.confirm(`${label}? The next sync will apply this choice across your services.`)) return;
    setPending(true);
    setError("");
    try {
      const { provider, scope, catalog_id, canonical_ids } = hold;
      await api("/api/holds/shared-like/resolve", {
        method: "POST",
        body: JSON.stringify({
          provider, scope, catalog_id, canonical_ids, expected_hold_revision: hold.hold_revision,
          action: keep ? "keep_one" : "unlike_all",
          keep_canonical_id: keep ? song.canonical_id : null,
        }),
      });
      onResolved();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) onResolved();
      setError(err instanceof Error ? err.message : "Couldn’t resolve the shared Like.");
      setPending(false);
    }
  }
  return (
    <>
      <Button type="button" disabled={pending} onClick={() => resolve(true)}>Keep only this release</Button>{" "}
      <Button type="button" disabled={pending} color="red" variant="soft" onClick={() => resolve(false)}>Unlike all</Button>
      {error && <p role="alert">{error}</p>}
    </>
  );
}

function facts(hold: LikeHold): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  if (hold.provider) rows.push({ label: "Service", value: PROVIDER_NAME[hold.provider] ?? hold.provider });
  const list = scopeLabel(hold.provider, hold.scope);
  if (list) rows.push({ label: "List", value: list });
  if (hold.kind === "uncertain_write" || hold.kind === "spotify_save_veto") {
    rows.push({
      label: hold.kind === "uncertain_write" ? "Interrupted action" : "Blocked action",
      value: hold.action === "add" ? "Add" : "Remove",
    });
  }
  if (hold.kind === "uncertain_write") {
    rows.push({
      label: "Role",
      value: hold.role === "alias" ? "May belong to this recording" : "Interrupted request",
    });
    rows.push({ label: "Run", value: hold.run_id });
    if (hold.catalog_id) rows.push({ label: "Catalog ID", value: hold.catalog_id });
    if (hold.library_item_id) rows.push({ label: "Library item ID", value: hold.library_item_id });
  }
  if (hold.kind === "spotify_save_veto") {
    rows.push({ label: "Recorded as", value: PERSISTENCE[hold.persistence] });
    const saved = shownTime(hold.saved_at);
    if (saved) rows.push({ label: "Save time", value: saved });
  }
  if (hold.kind === "routine_conflict") {
    const captured = shownTime(hold.gain_captured_at);
    if (captured) rows.push({ label: "Checkpoint captured", value: captured });
  }
  return rows;
}

function shownTime(value: string | null | undefined): string | null {
  if (!value || !value.trim()) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  return formatTime(value);
}

function scopeLabel(provider: Provider | null, scope: "likes" | "apple_library" | null): string | null {
  if (scope === "apple_library") return "Library";
  if (scope === "likes" && provider === "apple") return "Favorites";
  if (scope === "likes") return "Liked songs";
  return null;
}

function libraryState(song: LikeHoldSong): string {
  if (!song.in_library) return "Not in the local library";
  return song.liked ? "Liked in Music Brain" : "Not currently liked in Music Brain";
}

function holdKey(hold: LikeHold): string {
  if (hold.kind === "shared_like") return `${hold.kind}:${hold.provider}:${hold.scope}:${hold.catalog_id}:${hold.hold_revision}`;
  if (hold.kind === "uncertain_write") {
    return `${hold.kind}:${hold.role}:${hold.requested_canonical_id}:${hold.provider}:${hold.scope}`;
  }
  return hold.kind;
}
