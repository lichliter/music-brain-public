import { Callout, Card, Flex, Heading, Text } from "@radix-ui/themes";
import { ChevronDown, CircleAlert, CircleCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "./api";
import { ProviderIcon } from "./ProviderIcon";
import type { Provider } from "./types";
import { PROVIDER_NAME } from "./ui";
import "./collections.css";

const SERVICES: Provider[] = ["spotify", "apple", "ytm"];
const POLL_MS = 30_000;
const OPEN_UP_TO = 40;

interface Change {
  name: string;
  provider: Provider;
  added: string[];
  removed: string[];
  partly: boolean;
}

interface Run {
  started_at: string | null;
  finished_at: string;
  worked: boolean;
  waiting: boolean;
  services: Record<Provider, { reached: boolean; added: number; removed: number }>;
  changes: Change[];
}

interface Overview {
  running_since: string | null;
  off: boolean;
  next_at: string | null;
  failed_at: string | null;
  runs: Run[];
  problems: { key: string; title: string; text: string; link: string; lists?: string[] }[];
  spotify_requests?: { used: number; limit: number } | null;
}

export function AutomaticSync() {
  const [data, setData] = useState<Overview | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const next = await api<Overview>("/api/sync/automatic", { signal: controller.signal });
        setData(next);
        setFailed(false);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void load();
    const timer = window.setInterval(load, POLL_MS);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, []);

  return <Card className="live-panel"><Flex direction="column" gap="4">
    <Heading as="h2" size="4">Automatic sync</Heading>
    {!data && <Text size="2" color="gray" role="status">
      {failed ? "Could not load the automatic syncs. Trying again…" : "Loading the last sync…"}
    </Text>}
    {data && <>
      <Text size="2" color="gray" role="status">{summary(data)}</Text>
      {data.problems.map(problem => <Callout.Root key={problem.key} color="amber" role="alert">
        <Callout.Icon><CircleAlert size={18} aria-hidden /></Callout.Icon>
        <Callout.Text>
          <strong>{problem.title}.</strong> {problem.text}
          {problem.link !== "#live" && <> <a href={problem.link}>
            {problem.link === "#review" ? "Decide in Review" : "Sign in again"}
          </a></>}
        </Callout.Text>
        {problem.lists?.map(list => <Callout.Text key={list}>{list}</Callout.Text>)}
      </Callout.Root>)}
      {data.failed_at && !(data.runs[0]?.finished_at > data.failed_at) && <Text size="2" color="amber">
        The sync at {clock(data.failed_at)} failed. The next one usually makes up for it.
      </Text>}
      {data.runs.length > 0 && <ol className="mb-activity mb-collection-list" aria-label="Automatic syncs, newest first">
        {data.runs.map((run, index) => <li key={run.finished_at}>
          <RunRow run={run} open={index === 0 && countSongs(run) <= OPEN_UP_TO} />
        </li>)}
      </ol>}
      {data.spotify_requests && <Text size="2" color="gray">
        Spotify requests in the last 24 hours: {data.spotify_requests.used.toLocaleString()} of the{" "}
        {data.spotify_requests.limit.toLocaleString()} that Music Brain allows itself.
      </Text>}
    </>}
  </Flex></Card>;
}

function summary(data: Overview): string {
  if (data.running_since) return "Syncing your likes and playlists now…";
  if (data.off) return "The automatic sync is switched off.";
  if (data.next_at) return `Your likes and playlists sync by themselves. The next sync is at ${clock(data.next_at)}.`;
  return data.runs.length ? "Your likes and playlists sync by themselves." : "No automatic sync has run yet.";
}

function countSongs(run: Run): number {
  return run.changes.reduce((n, change) => n + change.added.length + change.removed.length, 0);
}

function RunRow({ run, open }: { run: Run; open: boolean }) {
  const Icon = run.worked ? CircleCheck : CircleAlert;
  const quiet = run.worked && !run.waiting && SERVICES.every(p =>
    run.services[p].reached && !run.services[p].added && !run.services[p].removed);
  const line = <>
    <Text className="mb-run-icon" color={run.worked ? "green" : "amber"}><Icon size={20} aria-hidden /></Text>
    <span>
      <strong>{clock(run.started_at ?? run.finished_at)}</strong>
      <span className="mb-playlist-services">
        {!run.worked && <span>Did not finish</span>}
        {run.waiting && <span>Some changes are still waiting</span>}
        {quiet ? <span>Everything was already in sync</span> : SERVICES.map(p => {
          const { reached, added, removed } = run.services[p];
          const counts = [added && `${added.toLocaleString()} added`, removed && `${removed.toLocaleString()} removed`]
            .filter(Boolean).join(", ");
          return <span key={p}>
            <ProviderIcon provider={p} size={15} />
            <span className="visually-hidden">{PROVIDER_NAME[p]}: </span>
            {counts || (reached ? "no changes" : "not synced")}
          </span>;
        })}
      </span>
    </span>
  </>;
  if (!run.changes.length) return <div className="mb-run-summary mb-run-plain">{line}</div>;
  return <details open={open}>
    <summary className="mb-run-summary">{line}<ChevronDown className="mb-disclosure-arrow" size={18} aria-hidden /></summary>
    <div className="mb-collection-detail"><dl>
      {run.changes.map(change => <div key={change.name + change.provider}>
        <dt><ProviderIcon provider={change.provider} size={16} />{change.name}</dt>
        <dd>
          {change.added.map((song, i) => <div key={"added" + i}>{song}</div>)}
          {change.removed.map((song, i) => <div key={"removed" + i}>Removed: {song}</div>)}
          {change.partly && <Text size="1" color="amber">Some of these did not go through yet.</Text>}
        </dd>
      </div>)}
    </dl></div>
  </details>;
}

/** "1:38 PM PT", with the day unless it is today. */
function clock(value: string): string {
  const date = new Date(value);
  const zone = { timeZone: "America/Los_Angeles" };
  const day = (d: Date) => d.toLocaleDateString("en-US", zone);
  const time = date.toLocaleTimeString("en-US", { ...zone, hour: "numeric", minute: "2-digit" }) + " PT";
  return day(date) === day(new Date()) ? time
    : date.toLocaleDateString("en-US", { ...zone, weekday: "short", month: "short", day: "numeric" }) + ", " + time;
}
