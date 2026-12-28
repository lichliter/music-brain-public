import { ArrowRight, Check, ChevronDown, Copy, Inbox, LockKeyhole, RefreshCw, Undo2, ZoomIn, ZoomOut } from "lucide-react";
import { type MouseEvent, type ReactNode, useEffect, useId, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { ProviderIcon } from "./ProviderIcon";
import type { Provider } from "./types";
import { Artwork, formatDuration, formatTime, OpenLink, PROVIDER_NAME, safeHttpsUrl } from "./ui";
import "./reviewQuestions.css";

type Track = {
  provider: Provider;
  title: string;
  artist: string;
  album: string;
  duration_ms: number | null;
  artwork_url: string | null;
  url: string | null;
  label: string | null;
};
const albumChoices = ["bind", "link", "separate"] as const;
type AlbumChoice = typeof albumChoices[number];
const labels = {
  keep: "Keep this Like", remove: "Remove this Like", unsure: "Unsure",
  bind: "Bind · Same recording and release", link: "Link · Same performance, different edition",
  separate: "Keep separate · Different recordings",
};
type Choice = keyof typeof labels;
type Question = {
  id: string;
  revision: string;
  kind: "spotify_like" | "recording";
  album_group?: string | null;
  ytm_library_only?: boolean;
  optional: boolean;
  tracks: Track[];
  context: string | null;
  answer: Choice | null;
};
type AlbumItem = Pick<Question, "id" | "revision"> & { previous: Choice | null };
type AlbumUndo = { album_group: string; answer: null; items: (AlbumItem & { previous_revision: string })[] };
type Submission = { question: Question; answer: Choice | null }
  | { album_group: string; answer: AlbumChoice; items: AlbumItem[] }
  | AlbumUndo;
type PlaylistCheck =
  | { kind: "differences"; provider: Provider; current_only: number; saved_only: number }
  | { kind: "count_gap"; provider: "ytm"; received: number; declared: number }
  | { kind: "repeated"; provider: Provider; tracks: number }
  | { kind: "incomplete" | "unidentified"; provider: Provider }
  | { kind: "private_copy"; provider?: Provider };
type HeldPlaylist = { name: string; providers: Provider[]; checks?: PlaylistCheck[] };
type InboxData = {
  pending: number;
  optional: number;
  answered: number;
  observed_at: string | null;
  items: Question[];
  held_playlists: HeldPlaylist[];
  warnings: string[];
};
const endpoint = "/api/review-questions";
const sections = { pending: "Priority", optional: "Optional", answered: "Answered" };
type Section = keyof typeof sections;
const sectionKeys = Object.keys(sections) as Section[];
const sectionFor = (q: Question): Section => q.answer ? "answered" : q.optional ? "optional" : "pending";
const pageSize = 8;
const opaqueId = /^[a-f0-9]{64}$/;

// Add each album at its first occurrence, before slicing into pages.
function albumCards(questions: Question[], answered: Question[], reviewed: string[]) {
  const cards: Question[][] = [];
  const albums = new Map<string, Question[]>();
  for (const q of [...questions, ...answered]) {
    const group = q.album_group;
    if (q.kind !== "recording" || q.tracks[0].provider !== "ytm" || q.tracks[1].provider !== "apple" ||
        !q.optional || !group || reviewed.includes(group) || !opaqueId.test(group) ||
        !opaqueId.test(q.id) || !opaqueId.test(q.revision)) {
      if (!q.answer) cards.push([q]);
      continue;
    }
    let members = albums.get(group);
    if (!members) {
      if (q.answer) continue;
      members = [];
      albums.set(group, members);
      cards.push(members);
    }
    members.push(q);
  }
  return cards;
}

function checkInbox(data: InboxData, full: boolean) {
  if (!data || !sectionKeys.every(key => Number.isSafeInteger(data[key]) && data[key] >= 0) ||
      !Array.isArray(data.items) || !Array.isArray(data.held_playlists) || !Array.isArray(data.warnings) ||
      (full && (data.items.some(q => !q.id || !q.revision || !q.tracks?.[0] ||
        (q.kind === "recording" && !q.tracks[1])) ||
        sectionKeys.some(key => data.items.filter(q => sectionFor(q) === key).length !== data[key])))) {
    throw new Error("Incomplete questions");
  }
  return data;
}

// Keep the badge and the full list on the same revision, including when a save
// finishes after navigation. Never replace a successful save with an older GET.
export function useQuestionInbox(revision: number, full: boolean, reviewing: boolean) {
  const enabled = revision > 0 || full;
  const [result, setResult] = useState<{ data: InboxData; full: boolean }>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [lastAlbum, setLastAlbum] = useState<AlbumUndo>();
  const [saving, setSaving] = useState("");
  const [refresh, setRefresh] = useState(0);
  const writing = useRef(false);
  const loading = useRef<AbortController>();

  function reload() {
    setRefresh(n => n + 1);
  }

  useEffect(() => {
    if (!enabled) setResult(undefined);
    if (!enabled || writing.current) return;
    const controller = new AbortController();
    loading.current = controller;
    setError("");
    setNotice("");
    setLastAlbum(undefined);
    if (full) setResult(old => old && { ...old, full: false });
    api<InboxData>(endpoint + (full ? "" : "?summary=true"), { signal: controller.signal })
      .then(data => {
        if (!controller.signal.aborted) setResult({ data: checkInbox(data, full), full });
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setResult(undefined);
        setError("Couldn’t load your questions.");
      });
    return () => controller.abort();
  }, [enabled, revision, full, reviewing, refresh]);

  async function answer(submission: Submission) {
    if (writing.current || !result?.full || error) return;
    const album = "album_group" in submission;
    const choice = submission.answer;
    writing.current = true;
    loading.current?.abort();
    setSaving(album ? submission.album_group : submission.question.id);
    setNotice("");
    try {
      const path = album ? "/album-answer" : "/" + encodeURIComponent(submission.question.id) + "/answer";
      const data = await api<InboxData>(endpoint + path, {
        method: "POST", body: JSON.stringify(album ? submission : { revision: submission.question.revision, answer: choice }),
      });
      checkInbox(data, true);
      const updated = new Map(data.items.map(q => [q.id, q]));
      if (album) {
        const items = submission.items.map(({ id, revision, previous }) => {
          const current = updated.get(id);
          if (!current || current.answer !== (choice ?? previous) ||
              !opaqueId.test(current.revision) || current.revision === revision) {
            throw new Error("Album answer not confirmed");
          }
          return { id, previous, previous_revision: revision, revision: current.revision };
        });
        setLastAlbum(choice ? { album_group: submission.album_group, answer: null, items } : undefined);
        const count = items.length + (items.length === 1 ? " track" : " tracks");
        setNotice(choice ? `Saved locally for ${count}. Edit individual tracks in Answered.` : `Restored previous answers for ${count}.`);
      } else {
        if (updated.get(submission.question.id)?.answer !== choice) throw new Error("Answer not confirmed");
        if (lastAlbum?.items.some(item => updated.get(item.id)?.revision !== item.revision)) setLastAlbum(undefined);
        setNotice(choice ? "Answer saved locally. Edit or undo in Answered." : "Answer undone. Question reopened.");
      }
      setResult({ data, full: true });
      return true;
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409
        ? "This question changed. Reload to see the latest answers before choosing again."
        : "Couldn’t confirm your answer. Reload to check whether it was saved.");
      return false;
    } finally {
      writing.current = false;
      setSaving("");
    }
  }

  return {
    enabled, pending: enabled ? result?.data.pending ?? 0 : 0,
    data: full && !result?.full ? undefined : result?.data,
    saving, error, notice, reload, answer, lastAlbum,
  };
}

export type QuestionInbox = ReturnType<typeof useQuestionInbox>;

/** Cards in Review that open on a page of their own. */
export function MoreCards({ href, icon, title, count, action, children }: {
  href: string; icon: ReactNode; title: string; count?: number; action: string; children: ReactNode;
}) {
  return (
    <a className="more-cards" href={href}>
      {icon}
      <div>
        <strong>{title}</strong>
        {count !== undefined && <b>{count.toLocaleString()}</b>}
        <p>{children}</p>
      </div>
      <span>{action} <ArrowRight size={17} aria-hidden="true" /></span>
    </a>
  );
}

export function QuestionSummary({ inbox: { data, error } }: { inbox: QuestionInbox }) {
  if (!error && !data?.pending && !data?.optional) return null;
  return (
    <MoreCards href="#review/questions" icon={<Inbox size={23} aria-hidden="true" />} title="Questions for you"
      count={data?.pending} action="Open questions">
      {!data ? "Questions unavailable. Open to reload." : <>
        {data.pending > 0 && "Which Spotify Likes should stay? · "}{data.optional} optional comparisons
      </>}
    </MoreCards>
  );
}

// A single playlist can have several observations. Group it once, retaining
// each service's evidence without turning a first read into a sync decision.
const playlistGroups = {
  differences: ["Entries differ from the saved list",
    "Music Brain compares each entry again. An entry missing from one read may still be in the playlist."],
  count_gap: ["Track counts don’t match",
    "Music Brain checks the full playlist against the total reported by YouTube Music."],
  incomplete: ["Playlist unavailable for comparison",
    "Music Brain needs a complete list from the service before it can compare the tracks."],
  repeated: ["Tracks appear more than once",
    "Music Brain checks each copy separately so it can preserve intentional repeats."],
  private_copy: ["Private recordings to verify",
    "Music Brain checks which saved entry belongs to each private copy before syncing the playlist."],
  unidentified: ["Tracks to identify",
    "Music Brain needs enough information to match each entry to the right recording."],
  unknown: ["Waiting for another check",
    "The last report has no further details. Music Brain checks the playlist again during routine sync."],
};
type PlaylistGroup = keyof typeof playlistGroups;
const playlistOrder = Object.keys(playlistGroups) as PlaylistGroup[];

function checkLabel(check: PlaylistCheck) {
  const count = (n: number) => Number.isInteger(n) && n >= 0 && n <= 2 ** 31 - 1;
  switch (check.kind) {
    case "differences":
      if (!count(check.current_only) || !count(check.saved_only)) return;
      return [
        check.current_only && `${check.current_only} only in this read`,
        check.saved_only && `${check.saved_only} only in the saved list`,
      ].filter(Boolean).join(", ");
    case "count_gap":
      if (count(check.received) && count(check.declared) && check.received !== check.declared)
        return `${check.received} received, ${check.declared} reported`;
      return;
    case "repeated":
      if (count(check.tracks) && check.tracks > 0)
        return check.tracks === 1 ? "1 track repeats" : `${check.tracks} tracks repeat`;
      return;
    case "incomplete": return "list unavailable";
    case "private_copy": return "private copy check";
    case "unidentified": return "unidentified tracks";
  }
}

function HeldPlaylists({ playlists }: { playlists: HeldPlaylist[] }) {
  const groups = new Map<PlaylistGroup, { name: string; details: string }[]>();
  for (const { name, providers, checks } of playlists) {
    const kinds = new Set<PlaylistGroup>();
    const evidence = new Map<Provider | undefined, string[]>();
    for (const check of Array.isArray(checks) ? checks : []) {
      if (!check || (check.provider === undefined
        ? check.kind !== "private_copy" : !providers.includes(check.provider))) continue;
      const label = checkLabel(check);
      if (!label) continue;
      kinds.add(check.kind);
      evidence.set(check.provider, [...(evidence.get(check.provider) ?? []), label]);
    }
    const details = providers.map(p => {
      const labels = evidence.get(p);
      return PROVIDER_NAME[p] + (labels ? ` (${labels.join(", ")})` : "");
    });
    details.push(...(evidence.get(undefined) ?? []));
    const key = playlistOrder.find(k => kinds.has(k)) ?? "unknown";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push({ name, details: details.join(" · ") });
  }
  return <details className="rq-held">
    <summary>{playlists.length} {playlists.length === 1 ? "playlist" : "playlists"} on hold · No action needed</summary>
    <p>Routine sync rechecks these playlists. One issue can pause several services.
      Each playlist appears once, even when checks overlap.</p>
    {playlistOrder.map(key => {
      const rows = groups.get(key);
      if (!rows) return null;
      const [title, explanation] = playlistGroups[key];
      return <section key={key}>
        <h3>{title} · {rows.length}</h3>
        <p>{explanation}</p>
        <ul>
          {rows.map(({ name, details }, i) => <li key={i}>{name} <span>{details}</span></li>)}
        </ul>
      </section>;
    })}
  </details>;
}

function coverUrl(track: Track) {
  const url = track.artwork_url;
  return url && /^\/api\/review-questions\/covers\/[a-fA-F0-9]{64}$/.test(url) ? url : safeHttpsUrl(url);
}

function AppleLibraryActions({ title }: { title: string }) {
  const [message, setMessage] = useState("");

  async function copyTitle() {
    try {
      await navigator.clipboard.writeText(title);
      setMessage("Title copied.");
    } catch {
      setMessage("Couldn’t copy. Select the title above to copy it manually.");
    }
  }

  return <>
    <div className="rq-library">
      <a href="https://music.apple.com/library/songs" target="_blank" rel="noopener noreferrer">Open Apple library</a>
      <button type="button" onClick={copyTitle}><Copy size={14} aria-hidden="true" />Copy title</button>
    </div>
    <span role="status">{message}</span>
  </>;
}

function catalogLink(track: Track) {
  const url = track.provider === "apple" && safeHttpsUrl(track.url);
  return url && /^https:\/\/music\.apple\.com\/(?:[a-z]{2}\/)?(?:album|song)\//.test(url) ? url : null;
}

function TrackCover({ track }: { track: Track }) {
  const cover = coverUrl(track);
  const [failed, setFailed] = useState<string>();
  return cover && failed !== cover
    ? <img className="artwork" alt={`Cover for ${track.album || track.title}`} width={50} height={50}
        src={cover} loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(cover)} />
    : <Artwork size={50} />;
}

function CoverZoom({ large, toggle }: { large: boolean; toggle: () => void }) {
  return <button className="rq-zoom" onClick={toggle}>
    {large ? <ZoomOut size={16} aria-hidden="true" /> : <ZoomIn size={16} aria-hidden="true" />}
    {large ? "Shrink covers" : "Enlarge covers"}
  </button>;
}

function TrackRow({ track, role, titleId, uploadId, libraryOnly, savedApple = false, grouped, showCover = !grouped }: {
  track: Track; role: string; titleId?: string; uploadId?: string; savedApple?: boolean; grouped?: boolean;
  libraryOnly?: boolean; showCover?: boolean;
}) {
  const catalogUrl = catalogLink(track);
  return (
    <div className="rq-track" data-grouped={grouped}>
      {showCover && <TrackCover track={track} />}
      <div>
        {!grouped && <div className="rq-service"><ProviderIcon provider={track.provider} size={15} />{role}</div>}
        <strong id={titleId}>{track.title}</strong>
        <p>{[track.artist, !grouped && track.album, formatDuration(track.duration_ms)].filter(Boolean).join(" · ")}</p>
        {track.label && track.label !== role && <p>{track.label}</p>}
        {track.provider === "ytm" && uploadId && (libraryOnly ? <>
          <a href="https://music.youtube.com/library" target="_blank" rel="noopener noreferrer">Open YouTube library</a>
          <p>Find this title in Uploads.</p>
        </> : opaqueId.test(uploadId) &&
          <a href={`${endpoint}/${uploadId}/listen/ytm`} target="_blank" rel="noopener noreferrer">Open YouTube upload</a>)}
        {savedApple && track.provider === "apple" && <>
          <AppleLibraryActions title={track.title} />
          {!grouped && !catalogUrl && <p>Search for this title under Your Library.</p>}
        </>}
        {catalogUrl && <>
          <a href={catalogUrl} target="_blank" rel="noopener noreferrer">Open Apple catalog</a>
          {savedApple && !grouped && <p>Catalog audio may differ from your saved copy.</p>}
        </>}
        {track.provider === "spotify" && <OpenLink href={track.url} provider={track.provider} />}
      </div>
    </div>
  );
}

function QuestionTracks({ question, titleId, grouped, showCovers }: {
  question: Question; titleId?: string; grouped?: boolean; showCovers?: boolean;
}) {
  const { tracks, context } = question;
  const like = question.kind === "spotify_like";
  return (
    <>
      <div className="rq-tracks">
        <TrackRow track={tracks[0]} titleId={titleId} grouped={grouped} role={like ? "This Spotify copy" : "YouTube Music upload"}
          showCover={showCovers} libraryOnly={question.ytm_library_only}
          uploadId={question.kind === "recording" ? question.id : undefined} />
        {like ? tracks.slice(1).map((track, i) =>
          <TrackRow key={i} track={track} role="Also saved on Spotify" />)
          : <TrackRow savedApple grouped={grouped} showCover={showCovers} track={tracks[2] ? { ...tracks[1], url: null } : tracks[1]}
              role={tracks[1].label || "Apple Music library"} />}
      </div>
      {!like && tracks[2] && <details>
        <summary>Catalog reference only · Outside this pair</summary>
        <TrackRow track={tracks[2]} role={tracks[2].label || PROVIDER_NAME[tracks[2].provider] + " catalog"} />
      </details>}
      {!grouped && context && <p className="rq-context">{context}</p>}
    </>
  );
}

function tally(choices: (Choice | null)[]) {
  const counts = new Map<string, number>();
  for (const choice of choices) {
    const label = choice ? labels[choice].split(" · ")[0] : "No suggestion";
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return Array.from(counts, ([label, count]) => count + " " + label).join(", ");
}

function AlbumCard({ members, disabled, saving, onSave }: {
  members: Question[];
  disabled: boolean;
  saving: boolean;
  onSave: (value: AlbumChoice, selected: Question[]) => void;
}) {
  const id = useId();
  const [excluded, setExcluded] = useState<string[]>([]);
  const [choice, setChoice] = useState<AlbumChoice | null>(null);
  const selected = members.filter(q => !excluded.includes(q.id));
  const count = selected.length;
  const replacing = selected.filter(q => q.answer).length;
  // Keep the two sides together even if only partial artwork is available.
  const pairs = members.map(q => q.tracks.slice(0, 2));
  const covers = pairs.find(pair => pair.every(coverUrl)) ?? pairs.find(pair => pair.some(coverUrl)) ?? pairs[0];
  const different = pairs.map(pair => pair.some((track, i) => coverUrl(track) !== coverUrl(covers[i])));
  const varies = covers.some((_, i) => new Set(pairs.map(pair => coverUrl(pair[i])).filter(Boolean)).size > 1);
  const [large, setLarge] = useState(false);
  const prior = members.flatMap(q => q.answer ? [q.answer] : []);
  const rows = members.map((q, index) =>
    <div className="rq-member" key={q.id}>
      <div className="rq-head">
        <strong>Track pair {index + 1}{q.answer && <> · Previous answer · {labels[q.answer]}</>}</strong>
        <label>
          <input type="checkbox" disabled={disabled} checked={excluded.includes(q.id)}
            aria-label={(q.answer ? "Keep previous answer" : "Review separately") + " · " + q.tracks[0].title}
            onChange={event => {
              setExcluded(event.target.checked ? [...excluded, q.id] : excluded.filter(item => item !== q.id));
              setChoice(null);
            }} />
          {q.answer ? "Keep previous answer" : "Review separately"}
        </label>
      </div>
      <QuestionTracks question={q} grouped showCovers={different[index]} />
    </div>);
  return (
    <article className="rq-card rq-album" data-question={members[0].album_group} data-large={large} tabIndex={-1}
      aria-labelledby={`${id} ${id}-0 ${id}-1`}>
      <h3 id={id}>Compare albums · {members.length} track pairs</h3>
      <div className="rq-tracks">
        {covers.map((track, i) => <div key={track.provider} className="rq-track">
          <TrackCover track={track} />
          <div>
            <div className="rq-service"><ProviderIcon provider={track.provider} size={15} />
              {track.label || (i === 0 ? "YouTube Music upload" : "Apple Music library")}</div>
            <strong id={`${id}-${i}`}>{track.album}</strong>
          </div>
        </div>)}
      </div>
      {covers.some(coverUrl) && <CoverZoom large={large} toggle={() => setLarge(value => !value)} />}
      {different.includes(true) && <p className="rq-context">
        <strong>{varies ? "Cover art varies across tracks." : "Some tracks are missing cover art."}</strong>
        {" "}The comparison above shows track pair {pairs.indexOf(covers) + 1}. Check individual pairs before saving.
      </p>}
      {members[0].context && <p className="rq-context">{members[0].context}</p>}
      {!!prior.length && <p>Previous answers · {tally(prior)}.{" "}
        <strong>Saving replaces earlier answers on selected tracks.</strong></p>}
      <p className="rq-caption">Find saved copies by title under Your Library.
        {members.some(q => catalogLink(q.tracks[1])) && " Catalog audio may differ from your saved copy."}</p>
      {rows[0]}
      <details className="rq-more">
        <summary>Compare {members.length - 1} more {members.length === 2 ? "track" : "tracks"} and mark exceptions</summary>
        {rows.slice(1)}
      </details>
      {!!excluded.length && <p className="rq-caption">Left unchanged · {members.filter(q => excluded.includes(q.id))
        .map(q => q.tracks[0].title + (q.answer ? " (saved)" : " (unanswered)")).join(", ")}</p>}
      <p role="status">{count} of {members.length} selected · {excluded.length} unchanged
        {replacing > 0 && <> · Replaces {replacing} earlier {replacing === 1 ? "answer" : "answers"}</>}</p>
      <div className="rq-choices" role="group" aria-label="Choose an album answer">
        {albumChoices.map(value =>
          <button key={value} aria-pressed={choice === value} disabled={disabled || !count}
            onClick={() => setChoice(value)}>
            {choice === value && <Check size={16} aria-hidden="true" />}
            {labels[value]}
          </button>)}
      </div>
      <button className="rq-save-album" disabled={disabled || !choice || !count}
        onClick={() => choice && onSave(choice, selected)}>
        {saving ? "Saving locally…" : `Save locally for ${count} ${count === 1 ? "track" : "tracks"}`}
      </button>
    </article>
  );
}

function QuestionCard({ question, disabled, saving, onAnswer }: {
  question: Question;
  disabled: boolean;
  saving: boolean;
  onAnswer: (value: Choice | null) => void;
}) {
  const id = useId();
  const [large, setLarge] = useState(false);
  const { tracks, answer } = question;
  const like = question.kind === "spotify_like";
  const choices: Choice[] = like ? ["keep", "remove", "unsure"] : ["bind", "link", "separate", "unsure"];
  return (
    <article className="rq-card" data-question={question.id} data-large={large} tabIndex={-1} aria-labelledby={id + " " + id + "-track"}>
      <h3 id={id}>{like ? "Keep this copy in Spotify Liked Songs?" : "How do these two recordings compare?"}</h3>
      {like && <p>Removed locally, still saved on Spotify.{tracks.length > 1 && " Only the first copy is in question."}</p>}
      {tracks.some(coverUrl) && <CoverZoom large={large} toggle={() => setLarge(value => !value)} />}
      <QuestionTracks question={question} titleId={id + "-track"} />
      <p className="rq-caption">Save a local answer</p>
      <div className="rq-choices" role="group" aria-label={"Save a local answer for " + tracks[0].title}>
        {choices.map(choice =>
          <button key={choice} disabled={disabled || answer === choice} aria-pressed={answer === choice}
            onClick={() => onAnswer(choice)}>
            {answer === choice && <Check size={16} aria-hidden="true" />}
            {labels[choice]}
          </button>)}
      </div>
      {saving ? <p role="status">Saving locally…</p> : answer && <div className="rq-saved">
        <strong>Saved · {labels[answer]}</strong>
        <button disabled={disabled} onClick={() => onAnswer(null)}><Undo2 size={16} aria-hidden="true" />Undo answer</button>
      </div>}
    </article>
  );
}

export function ReviewQuestions({ inbox, query, clearSearch }: {
  inbox: QuestionInbox;
  query: string;
  clearSearch: () => void;
}) {
  const { data, saving, error, notice, lastAlbum } = inbox;
  const [section, setSection] = useState<Section | null>("pending");
  const [page, setPage] = useState(0);
  const [byAlbum, setByAlbum] = useState(true);
  const [reviewed, setReviewed] = useState<string[]>([]);
  const list = useRef<HTMLDivElement>(null);
  const feedback = useRef<HTMLDivElement>(null);
  const controls = useRef<HTMLDivElement>(null);
  const lastPress = useRef<{ question: string; time: number }>();
  const resultsId = useId();
  const filtered = !!query;
  const groups: Record<Section, Question[]> = { pending: [], optional: [], answered: [] };
  for (const q of data?.items ?? []) {
    if (query && ![q.context, ...q.tracks.flatMap(t => [t.artist, t.album, t.title, t.label, PROVIDER_NAME[t.provider]])]
      .join(" ").toLowerCase().includes(query.toLowerCase())) continue;
    groups[sectionFor(q)].push(q);
  }
  const questions = section ? groups[section] : [];
  const albums = section === "optional" && !filtered ? albumCards(questions, groups.answered, reviewed) : [];
  const hasAlbums = albums.some(card => card.length > 1);
  const items = hasAlbums && byAlbum ? albums : questions.map(q => [q]);
  const lastPage = Math.max(0, Math.ceil(items.length / pageSize) - 1);
  const current = Math.min(lastPage, page);
  const start = current * pageSize;
  const visibleItems = items.slice(start, start + pageSize);

  useEffect(() => {
    setPage(0);
    if (filtered) setSection(old => old && groups[old].length ? old : sectionKeys.find(k => groups[k].length) ?? "pending");
  }, [query, !!data]);

  useEffect(() => {
    if (error) feedback.current?.focus();
  }, [error]);

  function reload() {
    setReviewed([]);
    inbox.reload();
  }

  // A save can move another answer or the sticky Undo under the pointer between taps.
  function guardPress(event: MouseEvent, question: string) {
    if (!event.detail) return;
    const last = lastPress.current;
    const time = event.timeStamp;
    if (event.detail > 1 || (last && time - last.time < 450 && question !== last.question)) {
      event.stopPropagation();
      return;
    }
    lastPress.current = { question, time };
  }

  async function save(submission: Submission, index: number) {
    const saved = await inbox.answer(submission);
    if (!saved) {
      // A failed save disables answers until reload. The next press starts a new interaction.
      lastPress.current = undefined;
      return;
    }
    const group = "album_group" in submission ? submission.album_group : submission.question.album_group;
    if (group && !submission.answer) setReviewed(old => old.filter(key => key !== group));
    else if ("album_group" in submission) setReviewed(old => [...old, submission.album_group]);
    requestAnimationFrame(() => {
      if (!list.current) return;
      if ("album_group" in submission) {
        feedback.current?.focus();
        return;
      }
      if (document.activeElement !== document.body) return;
      const cards = list.current.querySelectorAll<HTMLElement>(".rq-card");
      const next = cards[Math.min(index, cards.length - 1)];
      (next ?? feedback.current)?.focus();
    });
  }

  function changePage(next: number) {
    setPage(next);
    controls.current?.focus();
    controls.current?.scrollIntoView({ block: "start" });
  }

  return (
    <section className="rq" aria-label="Questions for you">
      <div className="rq-head">
        <h2>Questions for you</h2>
        <button disabled={!!saving} onClick={reload} aria-label="Reload questions">
          <RefreshCw size={16} aria-hidden="true" /><span>Reload questions</span>
        </button>
      </div>
      <div className="rq-note">
        <LockKeyhole size={17} aria-hidden="true" />
        <p><strong>Answers stay in Music Brain.</strong> Saving an answer won’t change any music service, Likes,
          playlists, links or bindings.</p>
      </div>
      {(error || notice) && <div ref={feedback} className="rq-feedback" tabIndex={-1} role={error ? "alert" : "status"}>
        {error || notice}
        {error && <button onClick={reload}>Reload</button>}
        {!error && lastAlbum && !filtered && <button disabled={!!saving}
          onClickCapture={event => guardPress(event, "undo-" + lastAlbum.album_group)}
          onClick={() => void save(lastAlbum, 0)}>
          <Undo2 size={16} aria-hidden="true" />Undo last album ({lastAlbum.items.length})
        </button>}
      </div>}
      {!data && !error && <p role="status">Loading questions…</p>}
      {data && <>
        {data.warnings.map((warning, i) => <p key={i} className="rq-warning" role="alert">{warning}</p>)}
        <div className="rq-overview">
          {data.observed_at && <p>Last checked {formatTime(data.observed_at)}</p>}
          {!!data.held_playlists.length && <HeldPlaylists playlists={data.held_playlists} />}
        </div>
        <div className="rq-controls" ref={controls} tabIndex={-1}>
          <div className="rq-sections" role="group" aria-label="Question lists">
            {sectionKeys.map(key => <button key={key} aria-expanded={section === key} aria-controls={resultsId}
              onClick={() => { setSection(section === key ? null : key); setPage(0); }}>
              <span>{sections[key]}</span> <b>{groups[key].length}</b><ChevronDown size={15} aria-hidden="true" />
            </button>)}
          </div>
          {filtered && <button onClick={() => { clearSearch(); }}>Clear filters</button>}
        </div>
        <div id={resultsId} ref={list} className="rq-list" hidden={!section}
          onClickCapture={event => {
            if (!(event.target instanceof Element) ||
                !event.target.closest(".rq-choices button, .rq-saved button, .rq-save-album")) return;
            const question = event.target.closest<HTMLElement>(".rq-card")?.dataset.question;
            if (question) guardPress(event, question);
          }}>
          {section && <>
            <p role="status">{!items.length ? filtered ? "No matching questions in this list." :
              section === "pending" ? "No priority questions to show." :
              section === "optional" ? "No optional comparisons to show." : "No saved answers to show."
              : <>{section === "optional" ? "Optional listening checks" : section === "answered"
                ? "Choose another answer to edit, or undo to reopen" : "Priority questions"}
                {" · "}{start + 1}–{Math.min(start + pageSize, items.length)} of {items.length}
                {hasAlbums && byAlbum && " cards"}</>}</p>
            {hasAlbums && <button className="rq-zoom" onClick={() => { setByAlbum(!byAlbum); setPage(0); }}>
              {byAlbum ? "Review individual tracks" : "Group by album"}
            </button>}
            {section === "optional" && filtered &&
              <p>Search and filters show individual tracks. Clear filters to review albums.</p>}
            {visibleItems.some(([q]) => q.kind === "recording") &&
              <p>To listen, sign in to YouTube Music and Apple Music with the accounts you used to save these tracks.</p>}
            {visibleItems.map((members, index) => {
              const q = members[0];
              const disabled = !!saving || !!error;
              if (members.length > 1 && q.album_group) {
                const group = q.album_group;
                return <AlbumCard key={group + members.map(m => m.id + m.revision).join("")}
                  members={members} saving={saving === group} disabled={disabled}
                  onSave={(answer, selected) => void save({
                    album_group: group, answer, items: selected.map(({ id, revision, answer: previous }) => ({ id, revision, previous })),
                  }, index)} />;
              }
              return <QuestionCard key={q.id} question={q} saving={saving === q.id} disabled={disabled}
                onAnswer={answer => void save({ question: q, answer }, index)} />;
            })}
            {lastPage > 0 && <div className="rq-pages">
              <button disabled={!current} onClick={() => changePage(current - 1)}>Previous</button>
              <span>Page {current + 1} of {lastPage + 1}</span>
              <button disabled={current === lastPage} onClick={() => changePage(current + 1)}>Next</button>
            </div>}
          </>}
        </div>
      </>}
    </section>
  );
}
