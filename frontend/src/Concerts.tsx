import { Badge, Button, Checkbox, Dialog, Flex, Select, TextField } from "@radix-ui/themes";
import { ChevronLeft, ChevronRight, ExternalLink, Heart, ListFilter, RefreshCw, Search, Settings, X } from "lucide-react";
import { Fragment, useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "./api";
import { CityBar, type City, type Place } from "./ConcertCities";
import "./concerts.css";

type Preferences = {
  track_scope: string; refresh_cadence: string; lookahead_days: number; jambase_monthly_budget: number;
};
type Feed = { feed_id: number; city_id: number; name: string; enabled: boolean };
type Ignore = { norm_artist: string; source: string; source_artist_key: string };
type Artist = {
  display_name: string; norm_artist: string; active_track_count: number; liked_track_count: number;
  playlist_track_count: number; sample_tracks: string[]; concert_count: number;
};
type ArtistTrack = {
  canonical_id: string; display_artist: string; display_title: string; display_album: string;
  artwork_url: string | null; is_liked: boolean; playlists: string[];
};
type SelectedArtist = Pick<Artist, "norm_artist" | "display_name" | "active_track_count">;
type Show = {
  source: string; source_event_id: string; title: string; start_date: string; start?: string;
  venue: string; city: string; distance_miles: number | null; sources: string[];
  ticket_links: {url: string; name: string; primary?: boolean}[]; matched_artists: (Artist & {keys: Ignore[]})[];
  price_min?: number; price_max?: number;
};
type Outcome = {error?: string};
// Results are grouped by city. "refresh" holds an error for the run as a whole.
type Run = {
  run_id?: number; finished_at?: string; status: string; progress?: string; city_id?: number;
  results: {refresh?: Outcome} & Record<string, Record<string, Outcome>>;
};
type Sources = {jambase: {configured: boolean; cached?: boolean; usage: {calls: number}}; seatgeek: {configured: boolean}};
type Config = {prefs: Preferences; cities: City[]; feeds: Feed[]; sources: Sources; ignores: Ignore[]};
const root = "/api/concerts";
const cityKey = "music-brain-concert-city";
const scopes = {all_active: "All active tracks", liked_only: "Liked only"};
const providers = {jambase: "JamBase", seatgeek: "SeatGeek"};
const date = new Intl.DateTimeFormat("en-US", {weekday: "short", month: "short", day: "numeric"});
const monthShort = new Intl.DateTimeFormat("en-US", {month: "short"});
const monthFull = new Intl.DateTimeFormat("en-US", {month: "long", year: "numeric"});

function formatClock(start?: string) {
  const m = start?.match(/[T ](\d{2}):(\d{2})/);
  if (!m) return "";
  const hour24 = Number(m[1]);
  const hour12 = hour24 % 12 || 12;
  return `${hour12}:${m[2]} ${hour24 >= 12 ? "PM" : "AM"}`;
}

function monthLabel(key: string, includeYear: boolean) {
  const sample = new Date(key + "-15T12:00:00");
  return includeYear ? `${monthShort.format(sample)} '${key.slice(2, 4)}` : monthShort.format(sample);
}

function monthHeading(key: string) {
  return monthFull.format(new Date(key + "-15T12:00:00"));
}

function Picker({label, options, value, change, name}: {
  label: string; options: Record<string, string>; value: string; change?: (value: string) => void; name?: string;
}) {
  return <Select.Root name={name} {...(change ? {value, onValueChange: change} : {defaultValue: value})}>
    <Select.Trigger aria-label={label} />
    <Select.Content>{Object.entries(options).map(([k, v]) => <Select.Item key={k} value={k}>{v}</Select.Item>)}</Select.Content>
  </Select.Root>;
}

function send<T>(path: string, method: string, body?: unknown) {
  return api<T>(root + path, {method, body: JSON.stringify(body)});
}

function storedCity() {
  try { return Number(localStorage.getItem(cityKey)); } catch { return 0; }
}

function Configure({config, city, feeds, reload, running, active, onRefresh}: {
  config: Config; city: City; feeds: Feed[]; reload: () => void; running: boolean; active: boolean; onRefresh: () => void;
}) {
  const {prefs, sources, ignores} = config;
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  async function save(path: string, method: string, body?: unknown, form?: HTMLFormElement) {
    setBusy(true);
    setNotice("");
    try {
      const result = await send<{events: number}>(path, method, body);
      if (path.endsWith("/test")) setNotice(`Found ${result.events} events.`);
      else {
        setNotice(method === "DELETE" ? "Removed." : "Saved. Refresh shows to fetch new listings.");
        if (method === "POST") form?.reset();
        reload();
      }
    } catch (e) { setNotice((e as Error).message); }
    finally { setBusy(false); }
  }
  function submit(path: string, method = "POST") {
    return (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      const form = e.currentTarget;
      void save(path, method, Object.fromEntries(new FormData(form)), form);
    };
  }
  return <Dialog.Root>
    <Dialog.Trigger>
      <Button size="2" variant="soft" color="gray" aria-label="Configure sources & settings">
        <Settings size={15}/>Settings
      </Button>
    </Dialog.Trigger>
    <Dialog.Content maxWidth="650px" className="concert-config" aria-describedby={undefined}>
      <Flex justify="between" align="center">
        <Dialog.Title mb="0">Concert settings</Dialog.Title>
        <Dialog.Close><Button aria-label="Close settings" color="gray" variant="ghost"><X size={18}/></Button></Dialog.Close>
      </Flex>
      <div className="concert-status-box">
        <Badge color="gray">JamBase · {sources.jambase.usage.calls} / {prefs.jambase_monthly_budget} calls this billing period</Badge>
        <p>A full refresh downloads every {city.name} listing again. Use it if shows look wrong or missing.</p>
        <Button size="2" disabled={running || !active} variant="soft" onClick={onRefresh}>
          <RefreshCw size={14}/>{running ? "Refreshing…" : "Full refresh"}
        </Button>
      </div>
      {import.meta.env.MODE === "demo" && <p>Concert settings are disabled in the demo.</p>}
      <fieldset disabled={busy || import.meta.env.MODE === "demo"}>
        <form className="concert-fields" onSubmit={submit("/settings", "PUT")}>
          {([
            ["lookahead_days", "Days ahead", 1, 180],
            ["jambase_monthly_budget", "JamBase calls per month", 0, 999],
          ] as const).map(([key, label, min, max]) => <label key={key}>{label}
            <TextField.Root name={key} required type="number" min={min} max={max} defaultValue={prefs[key]}/>
          </label>)}
          <label>Refresh schedule<Picker label="Schedule" name="refresh_cadence" value={prefs.refresh_cadence}
            options={{monthly: "Monthly", weekly: "Weekly", manual: "Manual"}}/></label>
          <label>Default library<Picker label="Default library" name="track_scope" value={prefs.track_scope} options={scopes}/></label>
          <Button>Save settings</Button>
        </form>
        {(["jambase", "seatgeek"] as const).map(key => <section key={key}>
          <h3>{providers[key]} {sources[key].configured && <Badge color="green">Configured</Badge>}</h3>
          <form onSubmit={submit("/sources/" + key)}>
            {key === "jambase" ? <TextField.Root required name="api_key" type="password" autoComplete="off" placeholder="API key" aria-label="JamBase API key"/>
              : <><TextField.Root required name="client_id" type="password" autoComplete="off" placeholder="Client ID" aria-label="SeatGeek client ID"/>
                <TextField.Root name="client_secret" type="password" autoComplete="off" placeholder="Client secret (optional)" aria-label="SeatGeek client secret"/></>}
            <Button>Save</Button>
            {sources[key].configured && <Button type="button" variant="soft" color="red" onClick={() => save("/sources/" + key, "DELETE")}>Disconnect</Button>}
          </form>
        </section>)}
        <section>
          <h3>Local calendars for {city.name}</h3>
          <p>Use public calendars and listings only. Feed URLs are stored in the library database.</p>
          {feeds.map(f => {
            const path = "/feeds/" + f.feed_id;
            return <Flex key={path} align="center" gap="2" wrap="wrap" my="3">
              <strong>{f.name}</strong>
              <Button size="1" variant="soft" onClick={() => save(path + "/test", "POST")}>Test</Button>
              <Button size="1" variant="soft" onClick={() => save(path, "PUT", {enabled: !f.enabled})}>{f.enabled ? "Disable" : "Enable"}</Button>
              <Button size="1" variant="ghost" color="red" onClick={() => save(path, "DELETE")}>Delete</Button>
            </Flex>;
          })}
          <form onSubmit={submit("/feeds")}>
            <input type="hidden" name="city_id" value={city.city_id}/>
            <TextField.Root name="name" required placeholder="Venue name" aria-label="Venue name"/>
            <TextField.Root name="url" required type="url" placeholder="https://…" aria-label="Feed URL"/>
            <Picker label="Format" name="format" options={{
              auto: "Auto", jsonld: "JSON-LD", ical: "iCal", rss: "RSS / Atom",
              wp_tribe: "WordPress Events",
            }} value="auto"/>
            <Button>Add feed</Button>
          </form>
        </section>
        <section>
          <h3>Hidden matches ({ignores.length})</h3>
          {ignores.map(item => <Flex key={JSON.stringify(item)} justify="between" my="2">
            {item.norm_artist} · {item.source} · {item.source_artist_key}
            <Button size="1" variant="soft" onClick={() => save("/ignores", "DELETE", item)}>Restore</Button>
          </Flex>)}
        </section>
      </fieldset>
      {(busy || notice) && <div role="status" className="concert-notice">{busy ? "Working…" : notice}</div>}
    </Dialog.Content>
  </Dialog.Root>;
}

function FiltersDialog({scope, defaultScope, setScope, sort, setSort, minimum, setMinimum, source, setSource, names, tributes, setTributes, activeCount, onReset}: {
  scope: string; defaultScope: string; setScope: (v: string) => void;
  sort: string; setSort: (v: string) => void; minimum: string; setMinimum: (v: string) => void;
  source: string; setSource: (v: string) => void; names: Record<string, string>;
  tributes: boolean; setTributes: (v: boolean) => void; activeCount: number; onReset: () => void;
}) {
  return <Dialog.Root>
    <Dialog.Trigger>
      <Button size="2" variant={activeCount > 0 ? "solid" : "soft"} color={activeCount > 0 ? undefined : "gray"}>
        <ListFilter size={15}/>Filters{activeCount > 0 ? ` (${activeCount})` : ""}
      </Button>
    </Dialog.Trigger>
    <Dialog.Content className="concert-config" maxWidth="420px" aria-describedby={undefined}>
      <Flex justify="between" align="center" mb="3">
        <Dialog.Title mb="0">Filters</Dialog.Title>
        <Dialog.Close><Button aria-label="Close filters" color="gray" variant="ghost"><X size={18}/></Button></Dialog.Close>
      </Flex>
      <div className="concert-filter-form">
        <label>Library scope<Picker label="Track scope" options={scopes} value={scope || defaultScope} change={setScope}/></label>
        <label>Sort by<Picker label="Sort" options={{date: "Soonest", tracks: "Most tracks", distance: "Closest"}} value={sort} change={setSort}/></label>
        <label>Minimum tracks<Picker label="Minimum tracks" options={{1: "1+ tracks", 2: "2+ tracks", 5: "5+ tracks", 10: "10+ tracks"}} value={minimum} change={setMinimum}/></label>
        <label>Source<Picker label="Source" options={{all: "All sources", ...names}} value={source} change={setSource}/></label>
        <Flex asChild align="center" gap="2" mt="1"><label className="concert-check-row">
          <Checkbox checked={tributes} onCheckedChange={value => setTributes(value === true)}/>Include tributes
        </label></Flex>
        <Flex justify="between" mt="2">
          <Button type="button" variant="soft" color="gray" disabled={activeCount === 0} onClick={onReset}>Reset</Button>
          <Dialog.Close><Button type="button">Done</Button></Dialog.Close>
        </Flex>
      </div>
    </Dialog.Content>
  </Dialog.Root>;
}

function ArtistTracksDialog({artist, scope, onClose}: {
  artist: SelectedArtist | null; scope: string; onClose: () => void;
}) {
  const [tracks, setTracks] = useState<ArtistTrack[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!artist) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setTracks([]);
    api<ArtistTrack[]>(
      `${root}/artists/${encodeURIComponent(artist.norm_artist)}/tracks?scope=${encodeURIComponent(scope)}`,
      {signal: controller.signal},
    )
      .then(rows => { if (!controller.signal.aborted) setTracks(rows); })
      .catch(e => { if (!controller.signal.aborted) setError((e as Error).message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [artist, scope]);
  return <Dialog.Root open={!!artist} onOpenChange={open => { if (!open) onClose(); }}>
    <Dialog.Content className="concert-config" maxWidth="540px" aria-describedby={undefined}>
      <Flex justify="between" align="center" mb="3" gap="2">
        <Flex align="center" gap="2" wrap="wrap">
          <Dialog.Title mb="0">{artist?.display_name}</Dialog.Title>
          {artist && <Badge color="gray">{artist.active_track_count} {artist.active_track_count === 1 ? "track" : "tracks"}</Badge>}
        </Flex>
        <Dialog.Close><Button aria-label="Close artist tracks" color="gray" variant="ghost"><X size={18}/></Button></Dialog.Close>
      </Flex>
      {error && <p role="alert">{error}</p>}
      {loading ? <p role="status">Loading tracks…</p> : !tracks.length ? <p>No matching tracks in this scope.</p> :
        <div className="artist-track-list">
          {tracks.map(t => <div key={t.canonical_id} className="artist-track-row">
            {t.artwork_url && <img src={t.artwork_url} alt="" className="artist-track-art" loading="lazy"/>}
            <div className="artist-track-info">
              <div className="artist-track-title">
                <strong>{t.display_title}</strong>
                {t.is_liked && <span className="artist-track-liked" title="Liked song" aria-label="Liked song"><Heart size={13} fill="currentColor"/></span>}
              </div>
              <p>{[t.display_artist, t.display_album].filter(Boolean).join(" · ")}</p>
              {t.playlists.length > 0 && <Flex gap="1" wrap="wrap" mt="1">
                {t.playlists.map(pl => <Badge key={pl} size="1" color="gray">{pl}</Badge>)}
              </Flex>}
            </div>
          </div>)}
        </div>}
    </Dialog.Content>
  </Dialog.Root>;
}

function Listing({show, hide, onArtist}: {
  show: Show;
  hide: (keys: Ignore[]) => void; onArtist: (artist: SelectedArtist) => void;
}) {
  const clock = formatClock(show.start);
  const prices = Array.from(new Set([show.price_min, show.price_max].filter(v => v != null))).map(v => "$" + v);
  const primaryLink = show.ticket_links.find(l => l.primary)
    ?? show.ticket_links.find(l => l.name !== "Event details")
    ?? show.ticket_links[0];
  const extraLinks = primaryLink ? show.ticket_links.filter(l => l.url !== primaryLink.url) : [];
  return <article className="concert-row">
    <div className="concert-row-meta">
      <time dateTime={show.start ?? show.start_date}>
        <span>{date.format(new Date(show.start_date + "T12:00:00"))}</span>
        {clock && <span className="concert-clock">{clock}</span>}
      </time>
      {(primaryLink || prices.length > 0) && <div className="concert-links">
        {prices.length > 0 && <span className="concert-price">{prices.join("–")}</span>}
        {primaryLink && <a className="concert-ticket-link" target="_blank" rel="noreferrer" href={primaryLink.url}>
          {primaryLink.name === "Event details" ? "Details" : "Tickets"} <ExternalLink size={11}/>
        </a>}
        {extraLinks.length > 0 && <Dialog.Root>
          <Dialog.Trigger>
            <button type="button" className="concert-more-links" aria-label={`More ticket links for ${show.title}`}>
              +{extraLinks.length}
            </button>
          </Dialog.Trigger>
          <Dialog.Content className="concert-config" maxWidth="420px" aria-describedby={undefined}>
            <Flex justify="between" align="center" mb="3">
              <Dialog.Title mb="0">Ticket & event links</Dialog.Title>
              <Dialog.Close><Button aria-label="Close links" color="gray" variant="ghost"><X size={18}/></Button></Dialog.Close>
            </Flex>
            <p>{show.title}</p>
            <div className="concert-link-list">
              {show.ticket_links.map(link => <a key={link.url} target="_blank" rel="noreferrer" href={link.url}>
                <span>{link.name}</span><ExternalLink size={13}/>
              </a>)}
            </div>
          </Dialog.Content>
        </Dialog.Root>}
      </div>}
    </div>
    <div className="concert-row-body">
      <h3>{show.title}</h3>
      <p className="concert-venue-line">
        {[show.venue, show.city, show.distance_miles != null && show.distance_miles.toFixed(1) + " mi"].filter(Boolean).join(" · ")}
      </p>
      {show.matched_artists.length > 0 && <div className="concert-chips">
        {show.matched_artists.map(a => <span className="concert-chip" key={a.norm_artist}>
          <button type="button" className="concert-chip-label"
            aria-label={`View ${a.display_name} tracks (${a.active_track_count})`}
            onClick={() => onArtist(a)}>
            {a.display_name} · {a.active_track_count}
          </button>
          <button type="button" title="Hide false match" aria-label={"Hide false match for " + a.display_name} onClick={() => hide(a.keys)}><X size={12}/></button>
        </span>)}
      </div>}
    </div>
  </article>;
}

export function Concerts({revision}: {revision: number}) {
  const [config, setConfig] = useState<Config>();
  const [cityId, setCityId] = useState(storedCity);
  const [run, setRun] = useState<Run>();
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const searchInput = useRef<HTMLInputElement>(null);
  const [sort, setSort] = useState("date");
  const [month, setMonth] = useState("");
  const [scope, setScope] = useState("");
  const [minimum, setMinimum] = useState("1");
  const [source, setSource] = useState("all");
  const [tributes, setTributes] = useState(false);
  const [shows, setShows] = useState<Show[]>([]);
  const [selectedArtist, setSelectedArtist] = useState<SelectedArtist | null>(null);
  const [loading, setLoading] = useState(true);
  const running = run?.status === "running";
  const reload = () => setVersion(v => v + 1);
  const fail = (e: Error) => setError(e.message);
  useEffect(() => {
    const trimmed = search.trim();
    if (trimmed === query) return;
    const timer = window.setTimeout(() => setQuery(trimmed), 250);
    return () => clearTimeout(timer);
  }, [search, query]);
  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      if (event.key !== "/" || event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey ||
          !(event.target instanceof Element) ||
          event.target.closest("input, textarea, select, [contenteditable], [role=combobox], [role=dialog], [role=listbox]")) return;
      event.preventDefault();
      searchInput.current?.focus();
    }
    document.addEventListener("keydown", focusSearch);
    return () => document.removeEventListener("keydown", focusSearch);
  }, []);
  useEffect(() => {
    let live = true;
    Promise.all([api<Preferences>(root + "/settings"), api<Feed[]>(root + "/feeds"),
      api<Sources>(root + "/sources"), api<Ignore[]>(root + "/ignores"), api<City[]>(root + "/cities")])
      .then(([prefs, feeds, sources, ignores, cities]) => {
        if (live) setConfig({prefs, feeds, sources, ignores, cities});
      })
      .catch(fail);
    return () => { live = false; };
  }, [version]);
  const completed = useRef<Run>();
  const fetching = useRef<number>();
  useEffect(() => {
    const controller = new AbortController();
    const {signal} = controller;
    let timer: number;
    async function poll() {
      try {
        const next = await api<Run>(root + "/refresh/status", {signal});
        if (signal.aborted) return;
        setRun(next);
        const last = completed.current;
        if (next.finished_at && next.run_id != null &&
            (!last || next.run_id > last.run_id! ||
              (next.run_id === last.run_id && next.finished_at > last.finished_at!))) {
          completed.current = next;
          reload();
        } else if (next.city_id && fetching.current && next.city_id !== fetching.current) {
          // One city of several is done.
          reload();
        }
        fetching.current = next.city_id;
      } catch (e) {
        if (!signal.aborted) fail(e as Error);
      } finally {
        if (!signal.aborted) timer = window.setTimeout(poll, running ? 1500 : 30000);
      }
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [running]);
  const city = config?.cities.find(c => c.city_id === cityId) ?? config?.cities[0];
  const shownCity = city?.city_id;
  useEffect(() => {
    if (!config || !shownCity) return;
    const controller = new AbortController();
    const params = new URLSearchParams({
      city: String(shownCity),
      q: query,
      scope: scope || config.prefs.track_scope,
      sort,
      min_tracks: minimum,
      include_tributes: String(tributes),
      ...(source === "all" ? {} : {source}),
    });
    setLoading(true);
    setError("");
    api<Show[]>(root + "?" + params, {signal: controller.signal})
      .then(setShows)
      .catch(e => { if (!controller.signal.aborted) fail(e); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [query, sort, scope, minimum, source, tributes, config, shownCity, revision]);
  if (!config || !city) return <p role="status">{error || "Loading concerts…"}</p>;
  const {prefs, sources, cities} = config;
  const feeds = config.feeds.filter(f => f.city_id === city.city_id);
  const names: Record<string, string> = {...providers, ...Object.fromEntries(feeds.map(f => ["feed:" + f.feed_id, f.name]))};
  const active = sources.jambase.configured || sources.seatgeek.configured || feeds.some(f => f.enabled);
  const monthCounts = new Map<string, number>();
  for (const show of shows) {
    const key = show.start_date.slice(0, 7);
    monthCounts.set(key, (monthCounts.get(key) ?? 0) + 1);
  }
  const monthKeys = Array.from(monthCounts.keys()).sort();
  const baseYear = monthKeys[0]?.slice(0, 4);
  const months = monthKeys.map((key, idx) => ({
    key,
    count: monthCounts.get(key)!,
    short: monthLabel(key, key.slice(0, 4) !== baseYear && (idx === 0 || key.slice(0, 4) !== monthKeys[idx - 1].slice(0, 4))),
    full: monthHeading(key),
  }));
  const activeMonth = month && monthCounts.has(month) ? month : "";
  const monthIndex = activeMonth ? monthKeys.indexOf(activeMonth) : -1;
  const visibleShows = activeMonth ? shows.filter(s => s.start_date.startsWith(activeMonth)) : shows;
  const activeFilterCount =
    ((scope && scope !== prefs.track_scope) ? 1 : 0) +
    (sort !== "date" ? 1 : 0) +
    (minimum !== "1" ? 1 : 0) +
    (source !== "all" ? 1 : 0) +
    (tributes ? 1 : 0);
  function resetFilters() {
    setScope("");
    setSort("date");
    setMinimum("1");
    setSource("all");
    setTributes(false);
  }
  function selectCity(id: number) {
    if (id === city!.city_id) return;
    setCityId(id);
    setShows([]);
    setSource("all");
    try { localStorage.setItem(cityKey, String(id)); } catch { /* ignore blocked storage */ }
  }
  // Poll right away. The server starts the refresh for a new or larger area.
  const watch = () => setRun({status: "running", results: {}});
  function refresh(mode: string) {
    setError("");
    send<Run>("/refresh", "POST", {mode, city_id: city!.city_id}).then(watch).catch(fail);
  }
  async function addCity(place: Place) {
    const added = await send<City>("/cities", "POST", place);
    selectCity(added.city_id);
    watch();
    reload();
  }
  function removeCity() {
    const index = cities.indexOf(city!);
    send(`/cities/${city!.city_id}`, "DELETE").then(() => {
      selectCity((cities[index - 1] ?? cities[index + 1]).city_id);
      reload();
    }).catch(fail);
  }
  function resizeCity(radius_miles: number) {
    setError("");
    send(`/cities/${city!.city_id}`, "PUT", {radius_miles}).then(() => {
      if (radius_miles > city!.radius_miles) watch();
      reload();
    }).catch(fail);
  }
  const fetchingCity = cities.find(c => c.city_id === run?.city_id);
  const problems = {...run?.results[city.city_id], ...(run?.results.refresh && {refresh: run.results.refresh})};
  const waiting = running && !city.last_refresh_at;
  return <div className="concerts">
    <CityBar cities={cities} city={city} feedCount={feeds.length} running={running} active={active}
      select={selectCity} add={addCity} remove={removeCity} resize={resizeCity} refresh={() => refresh("incremental")}/>
    <div className="concerts-top">
      <form role="search" className="library-search concert-search"
        onSubmit={e => { e.preventDefault(); setQuery(search.trim()); }}>
        <Search size={17} aria-hidden="true" />
        <input ref={searchInput} enterKeyHint="search"
          aria-label="Search concerts, artists, venues"
          placeholder="Search concerts, artists, venues…"
          value={search} onChange={e => setSearch(e.target.value)}
          onKeyDown={e => { if (e.key === "Escape") { setSearch(""); setQuery(""); } }} />
        {search ? (
          <button type="button" aria-label="Clear search" onClick={() => { setSearch(""); setQuery(""); searchInput.current?.focus(); }}>
            <X size={16} />
          </button>
        ) : <kbd aria-hidden="true">/</kbd>}
      </form>
      <div className="concerts-actions-right">
        <FiltersDialog
          scope={scope} defaultScope={prefs.track_scope} setScope={setScope}
          sort={sort} setSort={setSort} minimum={minimum} setMinimum={setMinimum}
          source={source} setSource={setSource} names={names}
          tributes={tributes} setTributes={setTributes}
          activeCount={activeFilterCount} onReset={resetFilters}
        />
        <Configure config={config} city={city} feeds={feeds} running={running} active={active}
          onRefresh={() => refresh("full")}
          reload={() => { setScope(""); setSource("all"); reload(); }}/>
      </div>
    </div>
    {running && <div className="concert-notice" role="status">
      Getting {fetchingCity?.name ?? city.name} shows{names[run.progress ?? ""] && ` from ${names[run.progress ?? ""]}`}…
    </div>}
    {Object.entries(problems).map(([k, result]) => result.error &&
      <p key={k} role="alert">{names[k] ?? k} · {result.error}</p>)}
    {run?.status === "skipped" && !active && <p>No enabled sources.</p>}
    {!loading && months.length > 0 && <div className="month-bar" role="group" aria-label="Filter by month">
      <button type="button" className="month-step" aria-label="Previous month"
        disabled={!activeMonth}
        onClick={() => setMonth(monthIndex <= 0 ? "" : monthKeys[monthIndex - 1])}>
        <ChevronLeft size={16}/>
      </button>
      <div className="month-pills">
        <button type="button" className="month-pill" aria-pressed={!activeMonth} onClick={() => setMonth("")}>
          All · {shows.length}
        </button>
        {months.map(m => <button type="button" key={m.key} className="month-pill"
          aria-pressed={activeMonth === m.key} aria-label={`${m.full} (${m.count} ${m.count === 1 ? "show" : "shows"})`}
          onClick={() => setMonth(activeMonth === m.key ? "" : m.key)}>
          {m.short} · {m.count}
        </button>)}
      </div>
      <button type="button" className="month-step" aria-label="Next month"
        disabled={monthIndex >= monthKeys.length - 1}
        onClick={() => setMonth(monthKeys[monthIndex + 1])}>
        <ChevronRight size={16}/>
      </button>
    </div>}
    {error && <p role="alert">{error}</p>}
    {loading ? <p role="status">Finding matches…</p> :
      <div>{!visibleShows.length && !waiting && <div className="concert-empty">
        <h3>{active ? "No matching shows" : "Find shows by your library artists"}</h3>
        <p>{active ? "Try a broader filter or refresh the listings." : "Configure JamBase, SeatGeek or a local venue feed, then refresh."}</p>
      </div>}
      {visibleShows.map((show, idx) => {
        const key = show.start_date.slice(0, 7);
        const showHeading = sort === "date" && !activeMonth && months.length > 1 &&
          (idx === 0 || visibleShows[idx - 1].start_date.slice(0, 7) !== key);
        return <Fragment key={show.source + "/" + show.source_event_id}>
          {showHeading && <h2 className="concert-month-heading">{monthHeading(key)}</h2>}
          <Listing show={show} onArtist={setSelectedArtist}
            hide={keys => send("/ignores", "POST", keys).then(reload).catch(fail)}/>
        </Fragment>;
      })}
      </div>}
    <ArtistTracksDialog artist={selectedArtist} scope={scope || prefs.track_scope} onClose={() => setSelectedArtist(null)}/>
    {(sources.jambase.configured || sources.jambase.cached || shows.some(s => s.sources.includes("jambase"))) &&
      <a href="https://www.jambase.com" target="_blank" rel="nofollow noreferrer">Concert data by JamBase</a>}
  </div>;
}
