import { Flex, Text } from "@radix-ui/themes";
import type { ListeningRecording, ReviewTrack } from "./types";
import { formatDuration, PROVIDER_NAME, safeHttpsUrl } from "./ui";

type Recording = Pick<ReviewTrack, keyof ListeningRecording | "source_type">;

function listeningCue(note: string) {
  const matches = [...note.matchAll(/\bfrom\s+(\d{1,3}):([0-5]\d)\b(?![.:]\d)/gi)];
  if (matches.length !== 1 || /\bor\s+\d+:\d\d\b/i.test(note)) return null;
  const [, minutes, seconds] = matches[0];
  return { label: `${minutes}:${seconds}`, seconds: Number(minutes) * 60 + Number(seconds) };
}

function youtubeCue(recording: ListeningRecording, seconds: number) {
  if (recording.provider !== "ytm" || !/^[\w-]{11}$/.test(recording.catalog_id)) return null;
  const url = new URL(recording.provider_url);
  const ids = url.searchParams.getAll("v");
  if (url.hostname !== "music.youtube.com" || url.pathname !== "/watch" ||
      ids.length !== 1 || ids[0] !== recording.catalog_id) return null;
  return `https://www.youtube.com/watch?v=${recording.catalog_id}&t=${seconds}s`;
}

export function ListeningComparison({ recordings, note = "" }: { recordings: Recording[]; note?: string }) {
  const services = new Map<string, Map<string, ListeningRecording>>();
  for (const recording of recordings) {
    const { provider, catalog_id, source_type, duration_ms, title, album } = recording;
    const provider_url = safeHttpsUrl(recording.provider_url);
    if ((source_type ?? "catalog") !== "catalog" || !catalog_id || !provider_url ||
        (provider !== "apple" && provider !== "spotify" && provider !== "ytm")) continue;
    const versions = services.get(provider) ?? new Map<string, ListeningRecording>();
    // A review's representative track can fill gaps in its matching binding.
    const existing = versions.get(catalog_id);
    versions.set(catalog_id, {
      provider, catalog_id, provider_url: existing?.provider_url ?? provider_url,
      album: existing?.album || album, title: existing?.title || title,
      duration_ms: existing?.duration_ms ?? duration_ms ?? null,
    });
    services.set(provider, versions);
  }

  const cue = listeningCue(note);
  return [...services].map(([provider, versions]) => {
    if (versions.size < 2) return null;
    const heading = "Compare on " + PROVIDER_NAME[provider];
    return (
      <Flex role="group" aria-label={heading} key={provider} className="review-binding" direction="column" gap="1" mt="2">
        <Text size="2" weight="bold">{heading}</Text>
        {[...versions.values()].map(recording => {
          const { album, title, catalog_id, duration_ms, provider_url } = recording;
          const label = [album || title || catalog_id, formatDuration(duration_ms)].filter(Boolean).join(" · ");
          const jump = cue && youtubeCue(recording, cue.seconds);
          return (
            <Flex key={catalog_id} gap="2" align="baseline" wrap="wrap">
              <Text size="2"><a href={provider_url} target="_blank" rel="noopener noreferrer">{label}</a></Text>
              {cue && jump && <Text size="1">
                <a href={jump} target="_blank" rel="noopener noreferrer" aria-label={`${label} on YouTube from ${cue.label}`}>
                  YouTube from {cue.label}
                </a>
              </Text>}
            </Flex>
          );
        })}
      </Flex>
    );
  });
}
