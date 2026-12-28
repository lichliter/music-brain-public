import { Box, Button, Card, Flex, Grid, Heading, Progress, Text } from "@radix-ui/themes";
import { ArrowRight, ScanLine } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, api } from "./api";
import type { AuditStatus, LibraryReport as Report, Provider, StatusResponse } from "./types";
import { formatTime, PROVIDER_NAME } from "./ui";

const SERVICES: Provider[] = ["spotify", "apple", "ytm"];

// The app owns the running scan so changing pages never loses its completion.
export function useLibraryScan(reload: () => Promise<void>, reportOpen: boolean, activeRun?: string) {
  const [progress, setProgress] = useState<AuditStatus | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    if (activeRun) setRunId(activeRun);
  }, [activeRun]);

  useEffect(() => {
    if (!reportOpen || runId || starting) return;
    const controller = new AbortController();
    void api<AuditStatus>("/api/audit/status", { signal: controller.signal }).then(latest => {
      if (controller.signal.aborted) return;
      setProgress(latest);
      if (latest.running) setRunId(latest.run_id);
    }).catch(() => {
      if (!controller.signal.aborted) setError("Could not read the latest scan status.");
    });
    return () => controller.abort();
  }, [reportOpen, runId, starting]);

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    let timer = 0;
    const tick = async () => {
      try {
        const next = await api<AuditStatus>(`/api/audit/status?run_id=${encodeURIComponent(runId)}`, {
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setProgress(next);
        setError(null);
        if (!next.running && next.status && next.status !== "running") {
          setRunId(null);
          setRevision(current => current + 1);
          void reload();
          return;
        }
      } catch (err: unknown) {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "Could not read scan progress.");
      }
      timer = window.setTimeout(tick, 1000);
    };
    timer = window.setTimeout(tick, 400);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runId, reload]);

  async function runAudit() {
    setError(null);
    setStarting(true);
    try {
      const started = await api<{ run_id: string }>("/api/audit/run", { method: "POST" });
      setProgress(null);
      setRunId(started.run_id);
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 409) {
        try {
          const active = await api<AuditStatus>("/api/audit/status");
          setProgress(active);
          if (active.running && active.run_id) {
            setRunId(active.run_id);
            return;
          }
        } catch {
          // Surface the conflict below.
        }
      }
      setError(err instanceof Error ? err.message : "Could not start the scan.");
    } finally {
      setStarting(false);
    }
  }

  return { progress, running: Boolean(runId), error, starting, runAudit, revision };
}

export function LibraryReport({ status, scan }: {
  status: StatusResponse; scan: ReturnType<typeof useLibraryScan>;
}) {
  const { progress, running, starting, runAudit, revision } = scan;
  const connected = status.provider_accounts.some(account => account.auth_status === "connected");
  const [report, setReport] = useState<Report | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    api<Report>("/api/report", { signal: controller.signal }).then(latest => {
      if (controller.signal.aborted) return;
      setReport(latest);
      setFailed(false);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [revision]);

  const busy = running || starting;
  // Only an empty library needs a scan. After that, every sync keeps it up to date.
  const empty = report?.songs === 0;
  const error = scan.error || (failed ? "Couldn’t load your analytics." : null);
  return (
    <Flex direction="column" gap="4">
      {(empty || busy) && <Card>
        <Flex justify="between" align="center" gap="4" wrap="wrap">
          <Box style={{ flex: "1 1 300px" }}>
            <Heading as="h2" size="4" mb="1">Library scan</Heading>
            <Text as="p" size="2" color="gray" role="status">
              {running
                ? progress?.detail || progress?.stage || "Scanning your music…"
                : "Compare your connected libraries and save a local backup. A scan never changes your music on any service."}
            </Text>
          </Box>
          {connected || running ? (
            <Button disabled={busy} onClick={() => void runAudit()}>
              <ScanLine size={17} />
              {starting ? "Starting…" : running ? "Scanning…" : "Run read-only audit"}
            </Button>
          ) : (
            <Button asChild><a href="#setup">Connect a service <ArrowRight size={16} /></a></Button>
          )}
        </Flex>
        {running && <Progress aria-label="Library scan" mt="3" />}
      </Card>}
      {error && <Text color="red" size="2" role="alert">{error}</Text>}
      {empty && !busy && progress?.status === "paused_auth" && <Text color="amber" size="2" role="alert">
        The latest scan paused because a sign-in expired. <a href="#setup">Reconnect in Settings</a> and run the scan again.
      </Text>}
      {empty && !busy && progress?.status === "failed" && <Text color="red" size="2" role="alert">
        The latest scan failed. Try it again.
      </Text>}
      {!report && !error && <Text color="gray" size="2">Loading report…</Text>}
      {empty && !busy && !progress?.status && !error && <div className="empty-panel">
        <ScanLine size={30} />
        <h2>No scans yet</h2>
        <p>Run your first scan to compare tracks, likes and playlists across services.</p>
      </div>}
      {report && !empty && <Numbers report={report} />}
    </Flex>
  );
}

function Numbers({ report }: { report: Report }) {
  const { services, likes, waiting } = report;
  const single = services.spotify_only + services.apple_only + services.ytm_only;
  const max = Math.max(services.all_three, services.spotify_apple, services.spotify_ytm, services.apple_ytm, single, 1);
  return <>
    {report.synced_at && <Text as="p" size="2" color="gray">
      Every sync updates these numbers. The last one finished {formatTime(report.synced_at)}.
    </Text>}
    <div className="report-stats">
      <Count label="Songs" value={report.songs} />
      <Count label="On all three services" value={services.all_three} />
      <Count label="Liked songs" value={report.liked} />
      <Count label="Playlists" value={report.playlists} />
    </div>
    <Card>
      <Heading as="h2" size="4" mb="3">Where your songs are</Heading>
      <Flex direction="column" gap="3">
        <Bar label="All three" value={services.all_three} max={max} />
        <Bar label="Spotify + Apple Music" value={services.spotify_apple} max={max} />
        <Bar label="Spotify + YouTube Music" value={services.spotify_ytm} max={max} />
        <Bar label="Apple Music + YouTube Music" value={services.apple_ytm} max={max} />
        <Bar
          label="Only one service"
          value={single}
          max={max}
          detail={`${services.spotify_only} Spotify · ${services.apple_only} Apple Music · ${services.ytm_only} YouTube Music`}
        />
      </Flex>
    </Card>
    {likes && <Card>
      <Heading as="h2" size="4" mb="3">Liked songs</Heading>
      <Grid columns={{ initial: "2", md: "4" }} gap="3">
        {SERVICES.map(p => <Count key={p} label={PROVIDER_NAME[p]} value={likes[p]} />)}
        <Count label="On all three" value={likes.all_three} />
      </Grid>
    </Card>}
    {SERVICES.some(p => waiting[p]) && <Card>
      <Heading as="h2" size="4" mb="1">Still looking for</Heading>
      <Text as="p" size="2" color="gray" mb="3">
        Songs from your likes and playlists without a match on that service yet. Music Brain searches for more of them after every sync.
      </Text>
      <Grid columns={{ initial: "2", md: "4" }} gap="3">
        {SERVICES.map(p => waiting[p] != null && <Count key={p} label={PROVIDER_NAME[p]} value={waiting[p]} />)}
      </Grid>
    </Card>}
  </>;
}

function Count({ label, value }: { label: string; value: number }) {
  return (
    <Box>
      <Text size="1" color="gray">
        {label}
      </Text>
      <Heading as="h3" size="5">{value.toLocaleString()}</Heading>
    </Box>
  );
}

function Bar({ label, value, max, detail }: { label: string; value: number; max: number; detail?: string }) {
  const width = Math.max(0, Math.min(100, Math.round((value / max) * 100)));
  return (
    <Box>
      <Flex justify="between">
        <Text size="2" weight="medium">
          {label}
        </Text>
        <Text size="2" color="gray">
          {value.toLocaleString()}
        </Text>
      </Flex>
      <Box mt="1" style={{ height: 8, borderRadius: 99, background: "var(--gray-a4)" }}>
        <Box style={{ width: `${width}%`, height: 8, borderRadius: 99, background: "var(--accent-9)" }} />
      </Box>
      {detail ? (
        <Text size="1" color="gray">
          {detail}
        </Text>
      ) : null}
    </Box>
  );
}
