import { sample } from "./demo/audio";
import { Button } from "@radix-ui/themes";
import { Check, ExternalLink, Pause, Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { formatDuration } from "./ui";
import "./doubles.css";

type Side = "stays" | "goes";
type Answer = "same" | "keep";
type Copy = {
  video: string; title: string; artist: string; seconds: number;
  apple: boolean; playlists: Record<string, number>; audio: boolean;
};
type Card = Record<Side, Copy> & {
  title: string; album: string; answer: Answer | null; sound: "identical" | "same" | "different" | null;
  note: string | null;
};

const SIDES: Record<Side, string> = { stays: "Stays", goes: "Can go" };
const ANSWERS: Record<Answer, string> = { same: "Same song. The spare copy can go.", keep: "Both copies stay." };
const SOUND = {
  identical: "Computer check: the sound of both files is identical.",
  same: "Computer check: the same recording in both files.",
  different: "Computer check: these two sound different.",
};

/** Both copies of each upload that is on YouTube Music twice, to listen to and decide. */
export function Doubles({ query, onWaiting }: { query: string; onWaiting: (cards: number) => void }) {
  const [cards, setCards] = useState<Card[]>();
  const [error, setError] = useState("");
  const [saving, setSaving] = useState("");
  const [open, setOpen] = useState("");
  const list = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    api<{ cards: Card[] }>("/api/doubles", { signal: controller.signal })
      .then(result => setCards(result.cards))
      .catch(() => { if (!controller.signal.aborted) setError("Couldn’t load the duplicates. Reload the page."); });
    return () => controller.abort();
  }, []);

  async function answer(card: Card, value: Answer | null) {
    setSaving(card.goes.video);
    setError("");
    try {
      await api(`/api/doubles/${card.goes.video}`, {
        method: "POST", body: JSON.stringify({ stays: card.stays.video, answer: value }),
      });
      const next = cards!.map(old => old === card ? { ...card, answer: value } : old);
      setCards(next);
      onWaiting(next.filter(other => !other.answer).length);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t save your answer.");
    } finally {
      // The next card moves up under the finger. A second tap must not answer that one too.
      window.setTimeout(() => setSaving(""), 700);
    }
  }

  // Only one copy plays at a time.
  function pauseOthers(playing: EventTarget) {
    list.current?.querySelectorAll("audio").forEach(audio => { if (audio !== playing) audio.pause(); });
  }

  if (!cards) return error ? <p role="alert">{error}</p> : <p className="muted" role="status">Loading duplicates…</p>;
  const words = query.toLowerCase();
  const found = cards.filter(card =>
    [card.title, card.album, card.stays.artist, card.goes.artist].some(text => text.toLowerCase().includes(words)));
  const waiting = found.filter(card => !card.answer);
  const answered = found.filter(card => card.answer);
  return (
    <div className="doubles" ref={list}>
      <p className="muted">
        These uploads are on YouTube Music twice. Play one copy, then the other: it goes on from the same spot.
        Your answers delete nothing yet.
      </p>
      {error && <p role="alert">{error}</p>}
      {!cards.length && <p role="status">No duplicates to check.</p>}
      {!!cards.length && !waiting.length && !query && <p role="status" className="doubles-done">
        <Check size={18} /> All checked. Nothing goes before you give the go-ahead in the chat.
      </p>}
      {waiting.map((card, i) => <article className="double-card" key={card.goes.video} aria-label={card.title}>
        <header>
          <div><h3>{card.title}</h3><span className="muted">{card.album || "No album"}</span></div>
          <span className="muted">{i + 1} of {waiting.length}</span>
        </header>
        <Copies card={card} onPlay={pauseOthers} />
        <footer>
          <Button disabled={!!saving} onClick={() => answer(card, "same")}>Same song</Button>
          <Button variant="soft" color="gray" disabled={!!saving} onClick={() => answer(card, "keep")}>Keep both</Button>
        </footer>
      </article>)}
      {!!answered.length && <h2>Checked <span className="muted">{answered.length}</span></h2>}
      {answered.map(card => {
        const shown = open === card.goes.video;
        return <article className="double-answered" key={card.goes.video} aria-label={card.title}>
          <header>
            <span><strong>{card.title}</strong> {ANSWERS[card.answer!]}</span>
            <Button size="1" variant="soft" aria-expanded={shown} onClick={() => setOpen(shown ? "" : card.goes.video)}>
              {shown ? "Close" : "Listen"}
            </Button>
            <Button size="1" variant="soft" color="gray" disabled={!!saving} onClick={() => answer(card, null)}>Undo</Button>
          </header>
          {shown && <Copies card={card} onPlay={pauseOthers} />}
        </article>;
      })}
    </div>
  );
}

/** Safari forgets a spot that is set before it knows the file. */
function jump(player: HTMLAudioElement, seconds: number) {
  if (player.readyState) player.currentTime = seconds;
  else player.addEventListener("loadedmetadata", () => { player.currentTime = seconds; }, { once: true });
}

/** The two copies with one shared spot in the song, and what a comparison of the files found. */
function Copies({ card, onPlay }: { card: Card; onPlay: (playing: EventTarget) => void }) {
  const players = useRef<Partial<Record<Side, HTMLAudioElement | null>>>({});
  const [heard, setHeard] = useState<Side>("stays");
  const [playing, setPlaying] = useState(false);
  const [at, setAt] = useState(0);
  const [broken, setBroken] = useState<Side>();

  function toggle(side: Side) {
    const player = players.current[side];
    if (!player) return;
    if (side === heard && playing) return player.pause();
    if (side !== heard) jump(player, at);
    setHeard(side);
    setBroken(undefined);
    player.play().catch(err => { if (err?.name !== "AbortError") setBroken(side); });
  }

  function seek(seconds: number) {
    const player = players.current[heard];
    if (player) jump(player, seconds);
    setAt(seconds);
  }

  return (
    <>
      {(Object.keys(SIDES) as Side[]).map(side => {
        const copy = card[side];
        const on = playing && heard === side;
        const uses = Object.entries(copy.playlists).map(([name, times]) => times > 1 ? `${name} (${times} times)` : name);
        return (
          <div className="double-copy" key={side} data-on={on}>
            {copy.audio && <>
              <button className="round-control" aria-label={`${on ? "Pause" : "Play"} the copy that ${side === "stays" ? "stays" : "can go"}`}
                onClick={() => toggle(side)}>{on ? <Pause size={18} /> : <Play size={18} />}</button>
              <audio ref={player => { players.current[side] = player; }} preload="none" src={import.meta.env.MODE === "demo" ? sample(copy.video) : `/api/doubles/${copy.video}/audio`}
                onPlay={event => { onPlay(event.currentTarget); setPlaying(true); }}
                onPause={() => { if (heard === side) setPlaying(false); }}
                onTimeUpdate={event => { if (heard === side) setAt(event.currentTarget.currentTime); }} />
            </>}
            <div>
              <strong>{SIDES[side]}</strong> · {copy.artist || "Unknown artist"}
              <span className="muted">
                {copy.apple ? "Has an Apple Music twin" : "No Apple Music twin"} · {uses.length ? `in ${uses.join(", ")}` : "in no playlist"}
              </span>
              {!copy.audio && <span className="muted">No sound here. Listen in YouTube Music.</span>}
              {broken === side && <span role="alert">This copy didn’t play. Open it in YouTube Music instead.</span>}
            </div>
            <a href={`https://music.youtube.com/watch?v=${copy.video}`} target="_blank" rel="noopener noreferrer"
              aria-label={`Open the copy that ${side === "stays" ? "stays" : "can go"} in YouTube Music`}><ExternalLink size={17} /></a>
          </div>
        );
      })}
      {card.stays.audio && card.goes.audio && <div className="double-spot">
        <input type="range" aria-label="Spot in the song" min={0} max={card.stays.seconds} step={0.5} value={Math.min(at, card.stays.seconds)}
          onChange={event => seek(Number(event.target.value))} />
        <span className="muted">{formatDuration(at * 1000) ?? "0:00"} / {formatDuration(card.stays.seconds * 1000)}</span>
      </div>}
      <p className="double-sound" data-sound={card.sound}>{card.sound ? SOUND[card.sound] : "The sound of these two files is not compared yet."} {card.note}</p>
    </>
  );
}
