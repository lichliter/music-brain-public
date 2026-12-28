import { sample } from "./demo/audio";
import { Play, Square } from "lucide-react";
import { createContext, useContext, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { api } from "./api";
import { useColorScheme } from "./theme";
import { PROVIDER_NAME } from "./ui";

const SPOTIFY_ID = /^[A-Za-z0-9]{1,64}$/;
const APPLE_ID = /^[0-9]{1,32}$/;
const YTM_ID = /^[A-Za-z0-9_-]{1,64}$/;
const AUDIO_URL = /^https:\/\/(?:(?:audio[0-9]*-ssl|aod-ssl|mvod)\.itunes\.apple\.com|is[1-5]-ssl\.mzstatic\.com)(?::443)?\//i;
const MAX_AUDIO_URL_LENGTH = 2048;

type TrackRef = { provider?: string | null; catalog_id?: string | null };
type PreviewSelection = [string | null, (key: string | null) => void];
export const PreviewScope = createContext<PreviewSelection | null>(null);
export const AppleStorefront = createContext<string>("us");

// Each rendered slot has its own key, even when the same track occurs in multiple reviews.
export function useTrackPreview({ provider, catalog_id: id }: TrackRef, title: string) {
  const scope = useContext(PreviewScope);
  const slot = useId();
  if (!scope || typeof id !== "string" || !provider) return {};
  const valid = (provider === "spotify" && SPOTIFY_ID.test(id)) ||
    (provider === "apple" && APPLE_ID.test(id)) || (provider === "ytm" && YTM_ID.test(id));
  if (!valid) return {};

  const [active, select] = scope;
  const key = `${slot}-${provider}-${id}`;
  const expanded = key === active;
  const label = `${title || "Untitled"} on ${PROVIDER_NAME[provider]}`;
  return {
    toggle: (
      <button type="button" className="preview-toggle" aria-expanded={expanded}
        aria-label={`${expanded ? "Hide preview of" : "Preview"} ${label}`}
        onClick={() => select(expanded ? null : key)}>
        {expanded ? <Square size={13} aria-hidden /> : <Play size={13} aria-hidden />}
        <span>{expanded ? "Hide preview" : "Preview"}</span>
      </button>
    ),
    player: expanded && (
      <div key={key} className="track-preview">
        {import.meta.env.MODE === "demo" || provider === "apple" ? <AppleAudio id={id} label={label} /> :
          <Embed provider={provider} id={id} label={label} />}
      </div>
    ),
  };
}

function Embed({ provider, id, label }: { provider: string; id: string; label: string }) {
  const { theme } = useColorScheme();
  const spotify = provider === "spotify";
  const src = spotify
    ? `https://open.spotify.com/embed/track/${id}?utm_source=generator${theme === "dark" ? "&theme=0" : ""}`
    : `https://www.youtube.com/embed/${id}?playsinline=1&rel=0`;
  return <iframe title={`Preview of ${label}`} width="100%" height={spotify ? 80 : 200}
    referrerPolicy="strict-origin-when-cross-origin" allowFullScreen={!spotify}
    allow={spotify ? "autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture" :
      "accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"}
    src={src} />;
}

type AppleResult = {
  provider: "apple"; catalog_id: string; available: boolean; preview_url: string | null; reason: string | null;
};
export type Clip = { url: string } | { message: string };
const clips = new Map<string, { expires: number; request: Promise<Clip> }>();
const unavailable = "Apple preview is temporarily unavailable.";

function safeAudio(url: unknown): url is string {
  if (typeof url !== "string" || url.length > MAX_AUDIO_URL_LENGTH ||
    !AUDIO_URL.test(url) || /[\s\x00-\x1f\x7f\\]/.test(url)) return false;
  try {
    return /[^/]/.test(new URL(url).pathname);
  } catch {
    return false;
  }
}

export function loadClip(storefront: string, id: string): Promise<Clip> {
  return load(`${storefront}:${id}`, `/api/preview/apple/${id}`, id);
}

/** The sample of a song on the Swipe page that has no number in Apple's store. It is found by name. */
export function findClip(song: string): Promise<Clip> {
  return load(`by name:${song}`, `/api/swipe/${encodeURIComponent(song)}/sample`);
}

// Share pending lookups and keep only playable clips per storefront. Reopening retries errors.
function load(cacheKey: string, path: string, id?: string): Promise<Clip> {
  if (import.meta.env.MODE === "demo") return Promise.resolve({ url: sample(id ?? cacheKey) });
  const cached = clips.get(cacheKey);
  if (cached && cached.expires > Date.now()) return cached.request;
  const request = api<AppleResult>(path).then((result): Clip => {
    if (result.provider === "apple" && (!id || result.catalog_id === id)) {
      if (result.available && safeAudio(result.preview_url)) return { url: result.preview_url };
      if (!result.available && result.reason) return { message: result.reason };
    }
    return { message: unavailable };
  }).catch(() => ({ message: unavailable }));
  if (clips.size >= 128) clips.delete(clips.keys().next().value!);
  clips.set(cacheKey, { expires: Date.now() + 10 * 60_000, request });
  void request.then(clip => {
    if ("message" in clip && clips.get(cacheKey)?.request === request) clips.delete(cacheKey);
  });
  return request;
}

function AppleAudio({ id, label }: { id: string; label: string }) {
  const storefront = useContext(AppleStorefront);
  const cacheKey = `${storefront}:${id}`;
  const [clip, setClip] = useState<Clip>();
  const audio = useRef<HTMLAudioElement>(null);
  useEffect(() => {
    let current = true;
    setClip(undefined);
    void loadClip(storefront, id).then(result => { if (current) setClip(result); });
    return () => { current = false; };
  }, [storefront, id]);

  useLayoutEffect(() => {
    const element = audio.current;
    if (!element) return;
    void element.play().catch(() => {}); // Native controls remain available if autoplay is blocked.
    return () => element.pause();
  }, [clip]);

  if (!clip) return <p role="status">Loading Apple Music preview…</p>;
  if ("message" in clip) return <p role="status">{clip.message} Use the “Open in Apple Music” link.</p>;
  return <audio ref={audio} aria-label={`Preview of ${label}`} controls playsInline loop={import.meta.env.MODE === "demo"} preload="auto"
    src={clip.url} onError={() => {
      clips.delete(cacheKey);
      setClip({ message: "This preview couldn’t play." });
    }} />;
}
