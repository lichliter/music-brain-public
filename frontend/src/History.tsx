import { Button } from "@radix-ui/themes";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { HistoryEvent, HistoryKind, HistoryPage, HistoryRecording } from "./types";
import { formatTime } from "./ui";
import "./history.css";

const PAGE_SIZE = 25;
type KindFilter = "all" | HistoryKind;
const FILTERS: { kind: KindFilter; label: string; count: keyof HistoryPage["counts"] }[] = [
  { kind: "all", label: "All", count: "recordings" },
  { kind: "observation", label: "Observed", count: "observation" },
  { kind: "preview", label: "Previews", count: "preview" },
  { kind: "plan", label: "Planned", count: "plan" },
  { kind: "attempt", label: "Attempted", count: "attempt" },
  { kind: "confirmed", label: "Confirmed", count: "confirmed" },
  { kind: "uncertain", label: "Uncertain", count: "uncertain" },
  { kind: "blocker", label: "Held", count: "blocker" },
];

export function HistoryPanel({ query, clearSearch }: { query: string; clearSearch: () => void }) {
  const [kind, setKind] = useState<KindFilter>("all");
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [older, setOlder] = useState<Record<string, { events: HistoryEvent[]; more: boolean }>>({});
  const [result, setResult] = useState<{ path: string; page?: HistoryPage; error?: string }>();
  const list = useRef<HTMLElement>(null);
  const filters = `${kind}\n${query}`;
  const [lastFilters, setLastFilters] = useState(filters);
  if (lastFilters !== filters) {
    setLastFilters(filters);
    setOffset(0);
    setOlder({});
  }
  const params = new URLSearchParams({ kind, limit: String(PAGE_SIZE), offset: String(offset) });
  if (query) params.set("q", query);
  const path = "/api/history?" + params.toString();
  const loaded = result?.path === path ? result : undefined;
  const report = loaded?.page;
  const error = loaded?.error;

  useEffect(() => {
    const controller = new AbortController();
    api<HistoryPage>(path, { signal: controller.signal }).then(next => {
      if (controller.signal.aborted) return;
      if (offset && offset >= next.total) {
        setOffset(0);
        return;
      }
      setResult({ path, page: next });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ path, error: "Couldn’t load song history." });
    });
    return () => controller.abort();
  }, [path, offset, attempt]);

  function changePage(next: number) {
    setOlder({});
    setOffset(next);
    list.current?.scrollIntoView({ block: "start" });
    list.current?.focus({ preventScroll: true });
  }

  function recordingKey(recording: HistoryRecording) {
    if (recording.canonical_id) return recording.canonical_id;
    const event = recording.events[0];
    return `${event?.provider ?? ""}:${event?.scope ?? ""}:${recording.title}`;
  }

  async function loadOlder(recording: HistoryRecording) {
    const key = recordingKey(recording);
    const prior = older[key];
    const skip = recording.events.length + (prior?.events.length ?? 0);
    const params = new URLSearchParams({
      kind,
      limit: "1",
      offset: "0",
      event_offset: String(skip),
      event_limit: String(report?.event_limit ?? 50),
    });
    if (query) params.set("q", query);
    if (recording.canonical_id) {
      params.set("canonical_id", recording.canonical_id);
    } else {
      const event = recording.events[0];
      if (!event?.provider || !event.scope) return;
      params.set("provider", event.provider);
      params.set("scope", event.scope);
    }
    const page = await api<HistoryPage>("/api/history?" + params.toString());
    const next = page.recordings[0];
    if (!next) return;
    setOlder(current => ({
      ...current,
      [key]: {
        events: [...(next.events ?? []), ...(current[key]?.events ?? [])],
        more: next.events_truncated,
      },
    }));
  }

  const narrowed = Boolean(query) || kind !== "all";
  const pageCount = report ? Math.ceil(report.total / report.limit) : 0;
  const pageIndex = report ? Math.floor(report.offset / report.limit) + 1 : 1;

  return (
    <section ref={list} className="history-page" tabIndex={-1} aria-busy={!report && !error} aria-label="Song history">
      <p className="history-lead">
        Each line is one recording on one service or playlist. Opening this page only reads the
        local timeline. It does not send changes or release a hold.
      </p>
      {report && (
        <ul className="history-limits">
          {report.limitations.map(item => <li key={item}>{item}</li>)}
        </ul>
      )}
      <fieldset className="history-filters">
        <legend>What happened</legend>
        <div className="history-options">
          {FILTERS.map(filter => (
            <label key={filter.kind}>
              <input
                type="radio"
                name="history-kind"
                value={filter.kind}
                checked={kind === filter.kind}
                onChange={() => setKind(filter.kind)}
              />
              {filter.label}
              {report && <span>{report.counts[filter.count].toLocaleString()}</span>}
            </label>
          ))}
        </div>
      </fieldset>
      {error && (
        <div role="alert" className="list-error">
          {error}
          <Button type="button" variant="soft" onClick={() => { setResult(undefined); setAttempt(value => value + 1); }}>
            Retry
          </Button>
        </div>
      )}
      {!report && !error && <p role="status" className="muted">Loading song history…</p>}
      {report && report.total === 0 && (
        <div className="mb-collection-empty">
          <h2>{narrowed ? "No matching recordings" : "No recording changes are stored yet"}</h2>
          <p>
            {narrowed
              ? "Nothing in the saved history matches this search."
              : "A later sync can record a change, a hold, or a preview here. Songs that stay the same are left out."}
          </p>
          {narrowed && (
            <Button type="button" variant="soft" onClick={() => { setKind("all"); clearSearch(); }}>
              Clear search and filters
            </Button>
          )}
        </div>
      )}
      {report && report.total > 0 && (
        <>
          <p className="history-meta">
            {report.total.toLocaleString()} {report.total === 1 ? "recording" : "recordings"}
          </p>
          <ol className="history-list">
            {report.recordings.map(recording => {
              const key = recordingKey(recording);
              const earlier = older[key];
              const events = [...(earlier?.events ?? []), ...recording.events];
              const more = earlier ? earlier.more : recording.events_truncated;
              const total = recording.events_total ?? recording.events.length;
              return (
              <li key={`${recording.canonical_id ?? "scope"}:${recording.events[0]?.event_id ?? recording.title}`}>
                <article className="history-card" aria-label={recording.title}>
                  <h2>{recording.title}</h2>
                  <p className="history-meta">
                    {[recording.artist, recording.album].filter(Boolean).join(" · ") || "No artist stored"}
                  </p>
                  {!recording.in_library && recording.canonical_id && (
                    <p className="history-note">
                      This recording is no longer in the library. The name is from when the event was saved.
                    </p>
                  )}
                  {recording.current_library_title && (
                    <p className="history-note">
                      The library now lists this recording as {recording.current_library_title}.
                    </p>
                  )}
                  {recording.matched_by === "catalog" && (
                    <p className="history-note">
                      Some lines come from an older match that shares a catalog id with this recording.
                    </p>
                  )}
                  {more && (
                    <p className="history-note">
                      Showing {events.length.toLocaleString()} of {total.toLocaleString()} lines.
                    </p>
                  )}
                  {more && (
                    <Button
                      type="button"
                      variant="soft"
                      onClick={() => {
                        loadOlder(recording).catch(() => undefined);
                      }}
                    >
                      Older lines
                    </Button>
                  )}
                  <ol className="history-events">
                    {events.map(event => (
                      <li key={event.event_id} className="history-event">
                        <h3>{event.kind_label}{event.action_label ? ` · ${event.action_label}` : ""}</h3>
                        <time className="history-when" dateTime={event.recorded_at}>{formatTime(event.recorded_at)}</time>
                        <p>{event.explanation}</p>
                        {event.recorded_title && (
                          <p className="history-note">
                            Saved as {[event.recorded_artist, event.recorded_title].filter(Boolean).join(" — ")}
                          </p>
                        )}
                        <dl className="history-facts">
                          {event.provider_label && <><dt>Service</dt><dd>{event.provider_label}</dd></>}
                          {event.place_label && <><dt>Where</dt><dd>{event.place_label}</dd></>}
                          {event.hold_label && <><dt>Hold</dt><dd>{event.hold_label}</dd></>}
                          {event.caused_by_label && <><dt>Because of</dt><dd>{event.caused_by_label}</dd></>}
                          {event.run_mode_label && <><dt>During</dt><dd>{event.run_mode_label}</dd></>}
                        </dl>
                      </li>
                    ))}
                  </ol>
                </article>
              </li>
              );
            })}
          </ol>
          {pageCount > 1 && (
            <div className="history-pager">
              <Button type="button" variant="soft" disabled={report.offset === 0} onClick={() => changePage(Math.max(0, report.offset - report.limit))}>
                <ChevronLeft size={16} aria-hidden="true" /> Previous
              </Button>
              <span>Page {pageIndex} of {pageCount}</span>
              <Button type="button" variant="soft" disabled={report.offset + report.limit >= report.total} onClick={() => changePage(report.offset + report.limit)}>
                Next <ChevronRight size={16} aria-hidden="true" />
              </Button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
