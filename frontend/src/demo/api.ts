import type { AuditTrack, OverlapCounts, PlaylistSyncMode, Provider, ReviewItem, TrackProviderRef } from "../types";
import type { Resolution } from "../reviewChoices";
import { cover } from "./covers";
import fixture from "./library.json";

const elapsed = Date.now() - Date.parse(fixture.now);
const data: typeof fixture = JSON.parse(JSON.stringify(fixture), (_, value) => {
  if (typeof value !== "string") return value;
  if (value.startsWith("https://i.scdn.co/demo/")) return cover(Number(value.split("/").pop()));
  if (/^\d{4}-\d\d-\d\dT.*Z$/.test(value)) return new Date(Date.parse(value) + elapsed).toISOString();
  return value;
});
// Preserve local show times, even across daylight saving changes.
for (const show of data.concerts) {
  const day = new Date(Date.parse(show.start_date + "T18:00:00Z") + elapsed);
  show.start_date = day.toISOString().slice(0, 10);
  show.start = show.start_date + show.start.slice(10);
}
for (const pair of data.doubles.cards) pair.goes.audio = pair.stays.audio = true;
const tracks = data["audit/tracks"].tracks as AuditTrack[];
const reviews = data.reviews.reviews as ReviewItem[];
const choices = new Map<string, Resolution>();
const swipes = new Map<string, { lists: string[]; unlike: boolean }>();
const inbox = data["review-questions"];
const clean = data["clean-ups"].cards;
const doubles = data.doubles.cards;
const holds = data["likes/holds"];
const hidden = new Set<string>();
const playlists = data["audit/playlists"];
const normalize = (s: string) => s.toLowerCase().normalize("NFD").replace(/\p{M}/gu, "");
const compare = (a: string, b: string) => a < b ? -1 : a > b ? 1 : 0;

function decide(id: string, choice?: Resolution) {
  const card = reviews.find(r => r.review_id === id)!;
  if (choice) choices.set(id, choice);
  else choices.delete(id);
  card.status = !choice ? "pending" : choice.action === "skip" ? "skipped" : "resolved";
  card.resolution_action = choice?.action;
  return { review_id: id };
}

// Project decisions over the original releases, so undo never has to reconstruct a track.
function library() {
  const rows = [...tracks];
  for (const [id, choice] of choices) {
    const card = reviews.find(r => r.review_id === id)!;
    const target = card.candidates.find(c => c.catalog_id === choice.target_catalog_id);
    if (!target?.provider || !target.catalog_id) continue;
    const index = rows.findIndex(t => t.canonical_id === card.canonical_id);
    const original = rows[index];
    const binding: TrackProviderRef = {
      provider: target.provider, catalog_id: target.catalog_id, library_item_id: null,
      provider_url: target.provider_url, album: target.album, artwork_url: target.artwork_url,
      status: "active", match_tier: "manual",
    };
    if (choice.action === "merge") {
      rows[index] = { ...original, providers: [...original.providers, binding], overlap: "two_services" };
    } else if (choice.action === "link_alias") {
      const release: AuditTrack = {
        ...original, canonical_id: "linked-" + id, source_type: "catalog", providers: [binding],
        album: target.album, title: target.title, artwork_url: target.artwork_url, liked: false,
        duration_ms: target.duration_ms ?? null, isrc: target.isrc ?? null,
      };
      function link(track: AuditTrack, other: AuditTrack) {
        const provider = other.providers[0].provider as Provider;
        const fallbacks = { [provider]: { active: true, via_canonical_id: other.canonical_id, album: other.album } };
        return { ...track, provider_fallbacks: fallbacks, recording_group: {
          group_id: id, revision: 1, fallbacks, fillable_providers: [provider], used_as_fallback_by: [],
          siblings: [{ ...other, exact_providers: [provider] }],
        }};
      }
      rows[index] = link(original, release);
      rows.push(link(release, original));
    }
  }
  return rows;
}

function report() {
  // Like receipts describe the last sync. Availability reflects today's Bind and Link choices.
  const services = { ...data.report.services };
  const keys = Object.keys(services) as (keyof OverlapCounts)[];
  for (const key of keys) services[key] = 0;
  const songs = new Map<string, Set<string>>();
  for (const track of library()) {
    const id = track.recording_group?.group_id ?? track.canonical_id;
    const available = songs.get(id) ?? new Set<string>();
    for (const ref of track.providers) available.add(ref.provider);
    songs.set(id, available);
  }
  for (const available of songs.values()) {
    const providers = ["spotify", "apple", "ytm"].filter(p => available.has(p));
    const key = providers.length === 3 ? "all_three" :
      providers.length === 1 ? providers[0] + "_only" : providers.join("_");
    services[key as keyof OverlapCounts]++;
  }
  return { ...data.report, services, liked: data.status.counts.likes };
}

function query(path: string, params: URLSearchParams) {
  const q = normalize(params.get("q")?.trim() ?? "");
  const matches = (...values: unknown[]) => !q || values.some(v => normalize(String(v ?? "")).includes(q));
  const selected = (name: string, value: string) => !params.has(name) || params.get(name) === "all" || params.get(name) === value;
  const limit = Number(params.get("limit") || 50), offset = Number(params.get("offset"));
  const page = (rows: unknown[]) => ({ limit, offset, total: rows.length });
  const slice = <T,>(rows: T[]) => rows.slice(offset, offset + limit);
  switch (path) {
    case "report": return report();
    case "status":
      return { ...data.status, counts: { ...data.status.counts,
        pending_reviews: reviews.filter(r => r.status === "pending").length,
        swipe: data.swipe.cards.length - swipes.size,
        doubles: doubles.filter(c => !c.answer).length, clean_ups: clean.filter(c => !c.answer).length,
      }};
    case "swipe":
      return { ...data.swipe, cards: data.swipe.cards.filter(c => !swipes.has(c.id)), done: swipes.size };
    case "sync/automatic":
      return { ...data[path], problems: clean.some(c => !c.answer) ? data[path].problems : [] };
    case "audit/tracks": {
      const songs = params.get("songs") === "true";
      const rows = library();
      const seen = new Set<string>();
      const found: AuditTrack[] = [];
      for (const t of rows) {
        if (params.has("provider") && !t.providers.some(p => p.provider === params.get("provider"))) continue;
        if (params.has("liked_only") && !t.liked) continue;
        if (params.has("ytm_uploads_only") && t.source_type !== "upload") continue;
        if (!matches(t.title, t.album, t.artist, t.isrc, t.canonical_id, ...t.providers.map(p => p.catalog_id))) continue;
        const group = t.recording_group?.group_id;
        const state = params.get("release_state");
        if ((state === "linked" && !group) || (state === "fallbacks" && !Object.keys(t.provider_fallbacks ?? {}).length)
          || (state === "split_candidates" && !t.can_split_release)) continue;
        if (songs && group && seen.has(group)) continue;
        const releases = songs && group ? rows.filter(r => r !== t && r.recording_group?.group_id === group) : [];
        const n = new Set([t, ...releases].flatMap(r => r.providers.map(p => p.provider))).size;
        if (!selected("overlap", ["", "single_service", "two_services", "all_three"][n])) continue;
        if (group) seen.add(group);
        found.push(songs ? { ...t, releases } : t);
      }
      found.sort((a,b) => compare(a.artist,b.artist) || compare(a.title,b.title) || compare(a.canonical_id,b.canonical_id));
      return { ...page(found), tracks: slice(found) };
    }
    case "reviews": {
      const all = reviews.filter(r => selected("review_id", r.review_id) &&
        (!params.has("with_research") || r.research) && selected("reason",r.reason) &&
        selected("confidence",r.confidence_tier) && selected("decision",r.decision_kind!) &&
        (params.get("scope") !== "likes_only" || r.in_likes) &&
        (params.get("scope") !== "likes_and_paired" || r.in_sync_scope) &&
        [r.source_track, ...r.candidates].some(t => matches(t.title,t.album,t.artist,t.isrc,t.catalog_id)));
      const rows = all.filter(r => selected("status", r.status));
      if (params.get("sort") === "reason") rows.sort((a,b) => compare(a.reason,b.reason));
      if (params.get("sort") === "created_asc") rows.sort((a,b) => compare(a.created_at!,b.created_at!));
      function counts(key: keyof ReviewItem, items = rows) {
        const result: Record<string, number> = {};
        for (const r of items) result[String(r[key])] = (result[String(r[key])] ?? 0) + 1;
        return result;
      }
      return { ...page(rows), reviews: slice(rows), counts_by_status: counts("status",all),
        counts_by_decision: counts("decision_kind"), counts_by_reason: counts("reason"),
        counts_by_confidence: counts("confidence_tier") };
    }
    case "likes/holds": {
      const rows = holds.songs.filter(t => matches(t.artist,t.album,t.title));
      const songs = rows.filter(t => t.holds.some(h => selected("kind",h.kind)));
      return { ...holds, ...page(songs), songs: slice(songs),
        counts: { ...holds.counts, songs: rows.length, shared_like: rows.length } };
    }
    case "history": {
      const found = data.history.recordings.filter(t => matches(t.title,t.artist,t.album));
      const rows = found.filter(t => t.events.some(e => selected("kind",e.kind)));
      const events = found.reduce((n,t) => n+t.events.length,0);
      return { ...data.history, ...page(rows), recordings: slice(rows),
        counts: { ...data.history.counts, recordings: found.length, events, confirmed: events } };
    }
    case "concerts": {
      const liked = params.get("scope") === "liked_only";
      const shows = data.concerts.map(show => {
        const artists = show.matched_artists.filter(a => !hidden.has(a.norm_artist)).map(a => ({ ...a,
          active_track_count: liked ? a.liked_track_count : a.active_track_count }));
        return { ...show, matched_artists: artists, track_count: artists.reduce((n,a) => n+a.active_track_count,0) };
      }).filter(s => matches(s.title,s.city,s.venue) && selected("source",s.source) &&
        s.track_count >= Number(params.get("min_tracks")) && s.distance_miles <= data["concerts/cities"][0].radius_miles);
      return shows.sort((a,b) => (params.get("sort") === "tracks" ? b.track_count-a.track_count :
        params.get("sort") === "distance" ? a.distance_miles-b.distance_miles : 0) || compare(a.start,b.start));
    }
  }
  if (path === "concerts/cities/search") return data["concerts/cities"].filter(c => matches(c.name));
  if (path.startsWith("concerts/artists/")) {
    const artist = path.split("/")[2] as keyof typeof data.artists;
    return data.artists[artist]?.filter(t => params.get("scope") !== "liked_only" || t.is_liked);
  }
  return Object.hasOwn(data, path) ? data[path as keyof typeof data] : undefined;
}

function change(path: string, body: string) {
  const input = JSON.parse(body || "{}");
  const [area,id,action] = path.split("/");
  switch (area) {
    case "reviews":
      if (id === "batch-resolve") return {
        succeeded: input.items.map((item: Resolution & {review_id: string}) => decide(item.review_id,item)), failed: [],
      };
      return decide(id, action === "undo" ? undefined : input);
    case "swipe":
      if (input.lists === null) swipes.delete(id);
      else swipes.set(id,input);
      return {};
    case "clean-ups":
      clean.find(c => c.playlist_id === id)!.answer = input.answer;
      return {};
    case "doubles":
      doubles.find(c => c.goes.video === id)!.answer = input.answer;
      return {};
    case "holds":
      for (const track of tracks) {
        if (input.canonical_ids.includes(track.canonical_id)) track.liked = track.canonical_id === input.keep_canonical_id;
      }
      if (!input.keep_canonical_id) data.status.counts.likes--;
      window.dispatchEvent(new Event("demo-likes"));
      holds.songs = holds.songs.filter(t => !input.canonical_ids.includes(t.canonical_id));
      return {};
    case "review-questions":
      for (const item of input.items ?? [{ id }]) {
        const q = inbox.items.find(q => q.id === item.id)!;
        q.answer = input.answer ?? item.previous ?? null;
        q.revision = (BigInt("0x"+q.revision) + 1n).toString(16).padStart(64,"0");
      }
      inbox.answered = inbox.items.filter(q => q.answer).length;
      inbox.optional = inbox.items.filter(q => q.optional && !q.answer).length;
      inbox.pending = inbox.items.length - inbox.answered - inbox.optional;
      return inbox;
    case "playlists": {
      const list = playlists.playlists.find(p => p.playlist_id === id)!;
      playlists[list.sync_mode as PlaylistSyncMode]--;
      list.sync_mode = input.sync_mode;
      list.sync_mode_locked = true;
      list.mirror_eligible = input.sync_mode === "two_way";
      playlists[list.sync_mode as PlaylistSyncMode]++;
      return list;
    }
    case "settings": return Object.assign(data["settings/reconciliation"], input);
    case "concerts":
      if (id === "ignores") {
        for (const key of input) hidden.add(key.norm_artist);
        return {};
      }
      if (id === "cities" && input.radius_miles) {
        data["concerts/cities"][0].radius_miles = input.radius_miles;
        return data["concerts/cities"];
      }
  }
}

export function respond(url: string, init?: RequestInit) {
  const { pathname, searchParams } = new URL(url, location.origin);
  const path = decodeURIComponent(pathname.slice("/api/".length));
  const answer = !init?.method || init.method === "GET"
    ? query(path, searchParams) : change(path, String(init.body ?? ""));
  if (answer === undefined) {
    window.dispatchEvent(new CustomEvent("demo-unhandled", { detail: path }));
    return Response.json({ detail: "This needs a connected library. It’s off in the demo." }, { status: 400 });
  }
  return Response.json(answer, { headers: { "X-Music-Brain-Review-Questions": "1" } });
}
