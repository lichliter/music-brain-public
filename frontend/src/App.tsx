import { Button, Callout, Dialog, Tooltip } from "@radix-ui/themes";
import {
  Activity, ChartNoAxesColumn, Ellipsis, GalleryHorizontalEnd, Layers, LibraryBig, ListMusic,
  LockKeyhole, Moon, RefreshCw, ScrollText, Settings, Sun, Ticket, X,
} from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { LibraryReport, useLibraryScan } from "./Audit";
import { AutomaticSync } from "./AutomaticSync";
import { Concerts } from "./Concerts";
import { HistoryPanel } from "./History";
import { summarizeHolds, type HoldSummary } from "./Holds";
import { Library } from "./Library";
import { PlaylistsPanel, usePlaylistChanges } from "./Playlists";
import { useQuestionInbox } from "./ReviewQuestions";
import { ReviewsPanel } from "./Reviews";
import { SearchBar } from "./SearchBar";
import { SetupPanel } from "./Setup";
import { Swipe } from "./Swipe";
import { useColorScheme } from "./theme";
import { AppleStorefront } from "./TrackPreview";
import type { LikeHoldsPage, Provider, StatusResponse } from "./types";

const Demo = import.meta.env.MODE === "demo" ? lazy(() => import("./demo/Welcome")) : null;

const PAGES = {
  overview: { label: "Library", icon: LibraryBig },
  playlists: { label: "Playlists", icon: ListMusic },
  concerts: { label: "Concerts", icon: Ticket },
  review: { label: "Review", icon: Layers },
  swipe: { label: "Swipe", icon: GalleryHorizontalEnd },
  audit: { label: "Analytics", icon: ChartNoAxesColumn },
  live: { label: "Activity", icon: Activity },
  // Not in the menu. It only helps to find out what happened to one song.
  history: { label: "Song history", icon: ScrollText },
  setup: { label: "Settings", icon: Settings },
} as const;

// Pages that moved, so that old bookmarks still work.
const MOVED: Record<string, Route> = { holds: "review/holds", runs: "live", likes: "overview/liked" };

type Page = keyof typeof PAGES;
type Route = Page | "overview/liked" | `review/item/${string}` | "review/research" | "review/splits" | "review/holds" | "review/doubles" | "review/questions" | `setup/${Provider}`;

function isPage(value: string | null): value is Page {
  return !!value && Object.hasOwn(PAGES, value);
}

function readRoute(): Route {
  const hash = window.location.hash.slice(1);
  if (Object.hasOwn(MOVED, hash)) return MOVED[hash];
  if (/^review\/item\/[\w-]+$/.test(hash)) return hash as Route;
  if (isPage(hash) || hash === "overview/liked" || hash === "review/research" || hash === "review/splits" || hash === "review/holds" ||
      hash === "review/doubles" || hash === "review/questions" ||
      hash === "setup/spotify" || hash === "setup/apple" || hash === "setup/ytm") return hash;
  const params = new URLSearchParams(window.location.search);
  if (params.has("spotify")) return "setup/spotify";
  const requested = params.get("tab");
  if (requested && Object.hasOwn(MOVED, requested)) return MOVED[requested];
  return isPage(requested) ? requested : "overview";
}

function Brand({ onHome }: { onHome: () => void }) {
  return <a href="#overview" className="brand" onClick={onHome}>
    <img src={import.meta.env.BASE_URL + "mark.svg"} width="35" height="35" alt="" />Music Brain
  </a>;
}

function Navigation({ page, pending, onHome }: { page: Page; pending: Partial<Record<Page, number>>; onHome: () => void }) {
  const [more, setMore] = useState(false);
  function item(id: Page) {
    const { icon: Icon, label } = PAGES[id];
    return (
      <a href={`#${id}`} key={id} aria-current={page === id ? "page" : undefined} onClick={() => {
        setMore(false);
        if (id === page) onHome();
      }}>
        <Icon size={20} aria-hidden="true" />
        {label}
        <Count of={pending[id]} />
      </a>
    );
  }
  return (
    <>
      <aside className="sidebar">
        <Brand onHome={onHome} />
        <nav className="menu-list" aria-label="Main">
          {item("overview")}
          {item("playlists")}
          {item("concerts")}
          <span className="group-label">Manage</span>
          {item("review")}
          {item("swipe")}
          {item("live")}
          {item("audit")}
          <div className="settings-nav">{item("setup")}</div>
        </nav>
      </aside>
      <nav className="mobile-nav" aria-label="Main">
        {item("overview")}
        {item("concerts")}
        {item("review")}
        {item("swipe")}
        <Dialog.Root open={more} onOpenChange={setMore}>
          <Dialog.Trigger>
            <button className={["playlists", "live", "audit", "history", "setup"].includes(page) ? "active" : ""}>
              <Ellipsis size={20} aria-hidden="true" />More
            </button>
          </Dialog.Trigger>
          <Dialog.Content maxWidth="360px" className="more-dialog" aria-describedby={undefined}>
            <Dialog.Title>More</Dialog.Title>
            <Dialog.Close><button className="round-control dialog-close" aria-label="Close menu"><X size={19} /></button></Dialog.Close>
            <nav className="menu-list" aria-label="More">{item("playlists")}{item("live")}{item("audit")}{item("setup")}</nav>
          </Dialog.Content>
        </Dialog.Root>
      </nav>
    </>
  );
}

function Count({ of = 0 }: { of?: number }) {
  return of > 0 && <span className="pending-count" title={of.toLocaleString()}>{of > 99 ? "99+" : of}</span>;
}

function TopBar({ status, focusedReview, questions, page, search, changeSearch, onSearch, onHome }: {
  status: StatusResponse | null;
  focusedReview: boolean;
  questions: boolean;
  page: Page;
  search: string;
  changeSearch: (value: string) => void;
  onSearch: () => void;
  onHome: () => void;
}) {
  const { theme, toggle } = useColorScheme();
  const toggleLabel = theme === "dark" ? "Switch to light mode" : "Switch to dark mode";
  // The library has it next to its tracks.
  const hideSearch = page === "overview" || page === "concerts" || page === "swipe" || focusedReview;
  const searchLabel = questions ? "Search questions" : page === "review" ? "Search reviews"
    : page === "history" ? "Search song history"
    : "Search library";
  const locked = status?.read_only_mode;

  return (
    <header className="top-bar">
      <Brand onHome={onHome} />
      {!hideSearch && <SearchBar label={searchLabel} value={search} onChange={changeSearch} onSubmit={onSearch} />}
      <div className="utilities">
        {status && (
          <Tooltip content={locked ? "Remote changes are disabled" : "The sync can make changes on your services"}>
            <a className={locked ? "mode" : "mode enabled"} href="#live">
              {locked ? <LockKeyhole size={14} /> : <RefreshCw size={14} />}
              {locked ? "Read-only" : "Writes enabled"}
            </a>
          </Tooltip>
        )}
        <Tooltip content={toggleLabel}>
          <button type="button" onClick={toggle} aria-label={toggleLabel} className="round-control">
            {theme === "dark" ? <Sun size={19} /> : <Moon size={19} />}
          </button>
        </Tooltip>
      </div>
    </header>
  );
}

export function App() {
  const [route, setRoute] = useState<Route>(readRoute);
  const reviewId = route.startsWith("review/item/") ? route.split("/")[2] : undefined;
  const page = route.split("/")[0] as Page;
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [questionRevision, setQuestionRevision] = useState(0);
  const questions = route === "review/questions";
  const inbox = useQuestionInbox(questionRevision, questions && !!status, page === "review");
  const [holdSummary, setHoldSummary] = useState<HoldSummary | null>(null);
  const holdCount = holdSummary && holdSummary !== "unavailable" ? holdSummary.count : 0;
  // Review shows these next to the matches.
  const otherCards = (status?.counts.clean_ups ?? 0) + (status?.counts.doubles ?? 0) + inbox.pending + holdCount;
  const holdRevision = useRef(0);
  const updateHolds = useCallback((summary: HoldSummary) => {
    ++holdRevision.current;
    setHoldSummary(summary);
  }, []);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [oauthNotice] = useState(() => readOauthNotice(new URLSearchParams(window.location.search)));
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const inLibrary = page === "overview";
  const searchHere = inLibrary || page === "review" || page === "history";
  const latestRequest = useRef(0);
  const reload = useCallback(async () => {
    const request = ++latestRequest.current;
    const revision = holdRevision.current;
    try {
      let hasQuestions = false;
      const next = await api<StatusResponse>("/api/status", undefined, headers => {
        hasQuestions = headers.get("X-Music-Brain-Review-Questions") === "1";
      });
      if (request !== latestRequest.current) return;
      if (!next?.counts || !Array.isArray(next.provider_accounts)) throw new Error("Music Brain is unavailable.");
      setStatus(next);
      setQuestionRevision(n => hasQuestions ? n + 1 : 0);
      setLoadError(null);
    } catch (error) {
      if (request === latestRequest.current) {
        setLoadError(error instanceof Error ? error.message : "Could not load your library.");
      }
    }
    try {
      const holds = await api<LikeHoldsPage>("/api/likes/holds?limit=1");
      if (request === latestRequest.current && revision === holdRevision.current) setHoldSummary(summarizeHolds(holds));
    } catch {
      if (request === latestRequest.current && revision === holdRevision.current) setHoldSummary("unavailable");
    }
  }, []);

  const activeAudit = status?.recent_sync_runs.find(run => run.mode === "audit" && run.status === "running");
  const appleStorefront = status?.provider_accounts.find(a => a.provider === "apple")?.storefront?.trim().toLowerCase() || "us";
  const scan = useLibraryScan(reload, page === "audit", activeAudit?.run_id);
  const playlistChanges = usePlaylistChanges(scan.revision);

  useEffect(() => {
    if (window.location.search) {
      window.history.replaceState({}, "", `${window.location.pathname}#${readRoute()}`);
    }
    function navigate() {
      const next = readRoute();
      setRoute(next);
      if (next.split("/")[0] !== page || (next === "review/questions") !== questions) {
        setSearch("");
        setQuery("");
      }
    }
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, [page, questions]);

  useEffect(() => { void reload(); }, [reload]);

  // An app that stays open, as on a phone, still says how many cards wait.
  useEffect(() => {
    let last = Date.now();
    function look() {
      if (document.visibilityState !== "visible" || Date.now() - last < 60_000) return;
      last = Date.now();
      api<StatusResponse>("/api/status")
        .then(next => setStatus(old => old && next?.counts ? { ...old, counts: next.counts } : old)).catch(() => undefined);
    }
    document.addEventListener("visibilitychange", look);
    return () => document.removeEventListener("visibilitychange", look);
  }, []);

  useEffect(() => {
    document.title = PAGES[page].label + " · Music Brain";
    window.scrollTo(0, 0);
  }, [page, questions]);

  useEffect(() => {
    if (!searchHere || search.trim() === query) return;
    const timer = window.setTimeout(() => setQuery(search.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [search, searchHere, query]);

  function submitSearch() {
    if (!searchHere) {
      window.history.pushState({}, "", "#overview");
      setRoute("overview");
    }
    setQuery(search.trim());
  }

  function clearSearch() {
    setSearch("");
    setQuery("");
  }

  function returnToTop() {
    clearSearch();
    window.scrollTo(0, 0);
  }

  return (
    <div className="app-shell">
      <a className="skip-link" href="#content" onClick={event => {
        event.preventDefault();
        document.getElementById("content")?.focus();
      }}>Skip to content</a>
      <Navigation page={page} onHome={returnToTop}
        pending={{ review: (status?.counts.pending_reviews ?? 0) + otherCards, swipe: status?.counts.swipe }} />
      <div className="workspace">
        <TopBar focusedReview={!!reviewId} questions={questions} page={page} status={status} search={search} changeSearch={setSearch} onSearch={submitSearch} onHome={returnToTop} />
        <main id="content" tabIndex={-1}>
          {Demo && <Suspense fallback={null}><Demo home={inLibrary} reload={reload} /></Suspense>}
          {loadError && !status && (
            <section className="library-hero" role="alert">
              <h1>Your library</h1>
              <p>Music Brain couldn’t load your library.</p>
              <button className="hero-action" onClick={() => void reload()}><RefreshCw size={17} />Retry</button>
            </section>
          )}
          {loadError && status && (
            <Callout.Root color="red" mb="4" role="alert">
              <Callout.Text>{loadError}</Callout.Text>
              <Button variant="soft" onClick={() => void reload()}>Retry</Button>
            </Callout.Root>
          )}
          {!status && !loadError && <p role="status" className="muted">Loading library…</p>}
          {status && (
            <AppleStorefront.Provider value={appleStorefront}>
              {page !== "overview" && <h1 className="page-title">{PAGES[page].label}</h1>}
              {inLibrary && (scan.starting || scan.running) &&
                <Callout.Root color="gray" mb="4" role="status">
                  <Callout.Text>Scanning your music… <a href="#audit">View progress</a></Callout.Text>
                </Callout.Root>}
              {inLibrary && !!holdCount && (
                <a className="holds-note" href="#review/holds">
                  {holdSummary && holdSummary !== "unavailable" && holdSummary.incomplete ? "At least " : ""}
                  {holdCount.toLocaleString()} {holdCount === 1 ? "song is" : "songs are"} held.
                  {" "}See which Likes change sync is blocking.
                </a>
              )}
              {inLibrary && <Library onMerged={reload} status={status} likedOnly={route === "overview/liked"}
                onLikedOnlyChange={enabled => { window.location.hash = enabled ? "overview/liked" : "overview"; }}
                query={query} revision={scan.revision}
                clearSearch={clearSearch} searchBar={<SearchBar label="Search library" placeholder="Search songs, artists, albums…"
                  value={search} onChange={setSearch} onSubmit={submitSearch} />} />}
              {page === "history" && <HistoryPanel query={query} clearSearch={clearSearch} />}
              {page === "audit" && <LibraryReport status={status} scan={scan} />}
              {page === "setup" && <SetupPanel status={status} reload={reload} oauthNotice={oauthNotice}
                selected={route.split("/")[1]} />}
              {page === "review" && <ReviewsPanel reviewId={reviewId}
                onPendingChange={delta => setStatus(old => old && ({ ...old,
                  counts: { ...old.counts, pending_reviews: Math.max(0, old.counts.pending_reviews + delta) },
                }))}
                withResearch={route === "review/research"} reload={reload}
                query={query} clearSearch={clearSearch} holdSummary={holdSummary} onHoldsCount={updateHolds}
                inbox={inbox} others={otherCards} doubles={status.counts.doubles}
                onDoublesWaiting={doubles => setStatus(old => old && ({ ...old, counts: { ...old.counts, doubles } }))}
                onCleanUpsWaiting={clean_ups => setStatus(old => old && ({ ...old, counts: { ...old.counts, clean_ups } }))}
                workflow={questions ? "questions" : route === "review/splits" ? "splits" : route === "review/holds" ? "holds"
                  : route === "review/doubles" ? "doubles" : undefined}
                onResearchChange={enabled => { window.location.hash = enabled ? "review/research" : "review"; }} />}
              {page === "playlists" && <PlaylistsPanel changes={playlistChanges} />}
              {page === "concerts" && <Concerts revision={scan.revision} />}
              {page === "swipe" && <Swipe onWaiting={swipe => setStatus(old => old && ({ ...old, counts: { ...old.counts, swipe } }))} />}
              {page === "live" && <AutomaticSync />}
            </AppleStorefront.Provider>
          )}
        </main>
      </div>
    </div>
  );
}

function readOauthNotice(params: URLSearchParams): { tone: "ok" | "err"; text: string } | null {
  if (params.get("spotify") === "connected") {
    return { tone: "ok", text: "Spotify authorization completed." };
  }
  if (params.get("spotify") !== "error") return null;
  const reasons: Record<string, string> = {
    state_mismatch: "That Spotify login session expired or did not match. Start the connection again.",
    missing_code: "Spotify did not return an authorization code.",
    token_exchange_failed: "Spotify rejected the authorization code.",
    profile_failed: "Spotify signed in, but the read-only profile check failed.",
    not_configured: "Save a client ID and secret before connecting.",
    access_denied: "Spotify authorization was denied.",
    denied: "Spotify authorization was denied.",
  };
  const reason = params.get("reason") || "";
  return { tone: "err", text: reasons[reason] || "Spotify connection failed." };
}
