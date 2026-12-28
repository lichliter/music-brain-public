import { Button } from "@radix-ui/themes";
import { Disc3, ExternalLink, GalleryHorizontalEnd, HeartOff, Pause, Play, Undo2 } from "lucide-react";
import { useContext, useEffect, useRef, useState, type CSSProperties, type MouseEvent, type PointerEvent } from "react";
import { api } from "./api";
import { ProviderIcon } from "./ProviderIcon";
import { AppleStorefront, findClip, loadClip } from "./TrackPreview";
import type { Provider } from "./types";
import { PROVIDER_NAME, safeHttpsUrl } from "./ui";
import "./swipe.css";

type Song = {
  id: string; title: string; artist: string; cover: string | null;
  guess: string[]; // playlists suggested by the artist’s other songs
  tags: string[]; // lists that it is on already, whatever the answer is
  apple: string | null; // its number there, for the sample
  provider: string | null; provider_url: string | null; // where else to hear it
};
type Deck = { lists: string[]; cards: Song[]; done: number };
type Side = "yes" | "no";

const FAR = 80; // pixels of a swipe that counts

/** One new like at a time: listen, light the vibes that fit, then swipe right. Left means that none does. */
export function Swipe({ onWaiting }: { onWaiting: (songs: number) => void }) {
  const storefront = useContext(AppleStorefront);
  const [deck, setDeck] = useState<Deck>();
  const [left, setLeft] = useState<Song[]>([]);
  const [past, setPast] = useState<Song[]>([]);
  const [gone, setGone] = useState<{ song: Song; side: Side; from: number }>();
  const [picks, setPicks] = useState<Record<string, string[]>>({}); // songs whose guess was changed
  const [error, setError] = useState("");
  const [silent, setSilent] = useState("");
  const [playing, setPlaying] = useState(false);
  const [heard, setHeard] = useState(0);
  const player = useRef<HTMLAudioElement>(null);
  const samples = useRef(new Map<string, string>());
  const wanted = useRef(false); // Play and Pause count for the next songs too, and it starts paused
  const song = left[0] as Song | undefined;
  const lit = song ? picks[song.id] ?? song.guess : [];
  const link = song && safeHttpsUrl(song.apple ? `https://music.apple.com/${storefront}/song/${song.apple}` : song.provider_url);
  const service = (song?.provider ?? "apple") as Provider;
  const full = link ? { link, service } : undefined;

  useEffect(() => {
    const controller = new AbortController();
    api<Deck>("/api/swipe", { signal: controller.signal })
      .then(found => { setDeck(found); setLeft(found.cards); })
      .catch(() => { if (!controller.signal.aborted) setError("Couldn’t load the songs. Reload the page."); });
    return () => controller.abort();
  }, []);

  useEffect(() => { if (deck) onWaiting(left.length); }, [deck, left.length]); // eslint-disable-line react-hooks/exhaustive-deps

  // The next two samples load ahead, sound and all. A phone lets one start by itself only during the swipe.
  const ahead = left.slice(0, 3);
  useEffect(() => {
    let current = true;
    setHeard(0);
    setSilent("");
    const near = [...ahead, past.at(-1)].map(other => other?.id);
    for (const [id, url] of samples.current) if (!near.includes(id)) {
      samples.current.delete(id);
      if (import.meta.env.MODE !== "demo") URL.revokeObjectURL(url);
    }
    ahead.forEach(async next => {
      let clip = next.apple ? await loadClip(storefront, next.apple) : null;
      if (!clip || "message" in clip) clip = await findClip(next.id);
      const url = "url" in clip ? clip.url : null;
      if (!current) return;
      if (url && !samples.current.has(next.id)) {
        samples.current.set(next.id, url);
        if (import.meta.env.MODE !== "demo" && next !== ahead[0]) download(next.id, url);
      }
      if (next !== ahead[0]) return;
      if (!url) setSilent("There’s no sample of this song.");
      else if (wanted.current) play(next);
      else cue(next);
    });
    return () => { current = false; };
  }, [storefront, song?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  function download(id: string, url: string) {
    fetch(url, { priority: "low" }).then(answer => answer.ok ? answer.arrayBuffer() : Promise.reject()).then(sound => {
      if (samples.current.has(id)) samples.current.set(id, URL.createObjectURL(new Blob([sound], { type: "audio/mp4" })));
    }).catch(() => {}); // It then loads when its turn comes.
  }

  /** Puts a song's sample into the player, unless it is there already. */
  function cue(next: Song | undefined) {
    const audio = player.current, url = next && samples.current.get(next.id);
    if (!audio || !url) return false;
    if (audio.dataset.song !== next.id) audio.src = url;
    audio.dataset.song = next.id;
    return true;
  }

  function play(next: Song | undefined) {
    const audio = player.current;
    if (!audio) return;
    if (!cue(next)) return audio.pause();
    audio.play().catch(err => {
      if (err?.name !== "AbortError" && err?.name !== "NotAllowedError") setSilent("This sample didn’t play.");
    });
  }

  function toggle() {
    wanted.current = !!player.current?.paused;
    if (wanted.current) play(song);
    else player.current?.pause();
  }

  function save(answered: Song, lists: string[] | null, unlike = false) {
    setError("");
    api(`/api/swipe/${encodeURIComponent(answered.id)}`, { method: "POST", body: JSON.stringify({ lists, unlike }) }).catch(err => {
      setError(`${answered.title}: ${err instanceof Error && err.message ? err.message : "Couldn’t save your answer."}`);
      setPast(songs => songs.filter(other => other !== answered));
      setLeft(songs => songs.includes(answered) ? songs : [answered, ...songs]);
    });
  }

  function answer(side: Side, from = 0, unlike = false) {
    if (!song) return;
    if (wanted.current) play(left[1]);
    save(song, side === "yes" ? lit : [], unlike);
    setGone({ song, side, from });
    setPast([...past, song]);
    setLeft(left.slice(1));
  }

  function back() {
    const last = past.at(-1);
    if (!last) return;
    save(last, null);
    setGone(undefined);
    setPast(past.slice(0, -1));
    setLeft([last, ...left]);
  }

  function skip() {
    if (!song) return;
    if (wanted.current) play(left[1]);
    setLeft([...left.slice(1), song]);
  }

  useEffect(() => {
    function key(event: KeyboardEvent) {
      if (!song || event.altKey || event.ctrlKey || event.metaKey || event.defaultPrevented) return;
      const inControl = event.target instanceof Element && !!event.target.closest("button, a, input, [role=dialog]");
      if (event.key === " " && !inControl) { event.preventDefault(); toggle(); }
      else if (event.key === "ArrowRight") answer("yes");
      else if (event.key === "ArrowLeft") answer("no");
    }
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  });

  if (!deck) return error ? <p role="alert">{error}</p> : <p className="muted" role="status">Loading songs…</p>;
  const done = deck.done + past.length;
  return (
    <div className="swipe">
      <audio ref={player} loop={import.meta.env.MODE === "demo"} playsInline preload="auto" onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)}
        onTimeUpdate={event => {
          const { currentTime, duration } = event.currentTarget;
          setHeard(duration ? currentTime / duration : 0);
        }}
        onError={() => setSilent("This sample didn’t play.")} />
      {!song && <div className="empty-panel">
        <GalleryHorizontalEnd size={34} />
        <h2>{done ? "That’s all for now" : "Nothing to swipe yet"}</h2>
        <p>{done ? "The next sync puts them on your playlists." : "New likes show up here if the app isn’t sure where they fit."}</p>
      </div>}
      {song && <>
        <div className="muted swipe-top">
          <Button variant="ghost" color="gray" disabled={!past.length} onClick={back}><Undo2 size={15} />Back</Button>
          <span>{left.length.toLocaleString()} left{!!done && <> · {done.toLocaleString()} done</>}</span>
          <Button variant="ghost" color="gray" disabled={left.length < 2} onClick={skip}>Skip</Button>
        </div>
        <div className="swipe-stage">
          {left[1] && <Card key={left[1].id} song={left[1]} under />}
          <Card key={song.id} song={song} playing={playing} heard={heard} silent={silent} full={full} onToggle={toggle} onSwipe={answer}
            onLeave={() => player.current?.pause()} />
          {gone && <Card key={"gone-" + gone.song.id} song={gone.song} leaving={gone.side} from={gone.from} onGone={() => setGone(undefined)} />}
        </div>
        {/* After a click the space bar goes back to playing and pausing. */}
        <div className="swipe-lists" role="group" aria-label={`What fits ${song.title}?`}
          onClick={event => { if (event.detail) (document.activeElement as HTMLElement | null)?.blur(); }}>
          {deck.lists.filter(list => !song.tags.includes(list)).map(list => {
            const on = lit.includes(list);
            return <Button key={list} variant="soft" color={on ? undefined : "gray"} aria-pressed={on}
              onClick={() => setPicks({ ...picks, [song.id]: on ? lit.filter(other => other !== list) : [...lit, list] })}>
              {list}
            </Button>;
          })}
        </div>
        <div className="swipe-choice">
          <Button size="3" variant="soft" color="gray" aria-label="Unlike" title="Unlike this song" onClick={() => answer("no", 0, true)}><HeartOff size={18} /></Button>
          <Button size="3" variant="soft" color="gray" onClick={() => answer("no")}>None</Button>
          <Button size="3" onClick={() => answer("yes")}>Save</Button>
        </div>
      </>}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

/** A song. Only the top card reacts, the others are the next one and the one that flies away. */
function Card({ song, playing = false, heard = 0, silent, full, under, leaving, from = 0, onToggle, onSwipe, onLeave, onGone }: {
  song: Song; playing?: boolean; heard?: number; under?: boolean; leaving?: Side; from?: number;
  silent?: string; // why there is no sample
  full?: { link: string; service: Provider }; // the whole song
  onToggle?: () => void; onSwipe?: (side: Side, from: number) => void; onLeave?: () => void; onGone?: () => void;
}) {
  const [moved, setMoved] = useState(0);
  const start = useRef<number>();
  const dragged = useRef(false);
  const [broken, setBroken] = useState(false);
  const cover = safeHttpsUrl(song.cover);
  const label = full && `Open in ${PROVIDER_NAME[full.service]}`;
  const leave = {
    href: full?.link, target: "_blank", rel: "noopener noreferrer", draggable: false,
    onClick: (event: MouseEvent) => {
      if (dragged.current) event.preventDefault();
      else onLeave?.();
      dragged.current = false;
    },
  };

  function down(event: PointerEvent) {
    if (!onSwipe || !event.isPrimary || event.button) return;
    start.current = event.clientX;
    dragged.current = false;
  }
  function move(event: PointerEvent<HTMLElement>) {
    if (start.current === undefined) return;
    const by = event.clientX - start.current;
    if (!dragged.current && Math.abs(by) < 8) return;
    if (!dragged.current) event.currentTarget.setPointerCapture(event.pointerId);
    dragged.current = true;
    setMoved(by);
  }
  function up(event: PointerEvent) {
    if (start.current === undefined) return;
    start.current = undefined;
    setMoved(0);
    if (event.type === "pointerup" && Math.abs(moved) > FAR) onSwipe?.(moved > 0 ? "yes" : "no", moved);
  }

  return (
    <article className="swipe-card" data-under={under} data-leaving={leaving} data-moving={!!moved} aria-hidden={under || !!leaving || undefined}
      aria-label={`${song.title} by ${song.artist}`}
      style={{ "--x": `${moved || from}px`, "--turn": `${(moved || from) / 24}deg` } as CSSProperties}
      onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up} onAnimationEnd={onGone}>
      <div className="swipe-cover">
        {cover && !broken ? <img src={cover} alt="" draggable={false} referrerPolicy="no-referrer" onError={() => setBroken(true)} />
          : <Disc3 size={64} strokeWidth={1.2} aria-hidden="true" />}
        {onToggle && !silent && <button type="button" data-playing={playing} aria-label={playing ? "Pause" : "Play"}
          onClick={() => { if (!dragged.current) onToggle(); dragged.current = false; }}>
          <span>{playing ? <Pause size={28} /> : <Play size={28} />}</span>
        </button>}
        {silent && <p role="status">{silent}{full && <a {...leave}>{label}<ExternalLink size={15} aria-hidden="true" /></a>}</p>}
      </div>
      <div className="swipe-heard"><i style={{ width: `${heard * 100}%` }} /></div>
      <div className="swipe-title">
        <strong>{song.title}</strong>
        {full && !silent && <a {...leave} aria-label={label} title={label}>
          <ProviderIcon provider={full.service} size={19} /><ExternalLink size={14} aria-hidden="true" /></a>}
      </div>
      <span className="muted swipe-by">
        <span>{song.artist}</span>{!!song.tags.length && <span>Already on {song.tags.join(", ")}</span>}
      </span>
      <b className="swipe-stamp" data-side="yes" style={{ opacity: Math.max(0, moved / FAR) }}>Save</b>
      <b className="swipe-stamp" data-side="no" style={{ opacity: Math.max(0, -moved / FAR) }}>None</b>
    </article>
  );
}
