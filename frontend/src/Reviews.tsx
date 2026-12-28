import { AudioLines, CheckCheck, ChevronLeft, CirclePause, SlidersHorizontal } from "lucide-react";
import { HeartFilledIcon } from "@radix-ui/react-icons";
import {
  Badge, Box, Button, Card, Checkbox, Flex, Popover, Select, Text,
} from "@radix-ui/themes";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { CleanUps } from "./CleanUps";
import { Doubles } from "./Doubles";
import { loadSnapshot, pendingView, removeRelatedReviews, withoutDecisions } from "./reviewSnapshot";
import { HoldsPanel, holdWarning, type HoldSummary } from "./Holds";
import { ListeningComparison } from "./ListeningComparison";
import { ReleaseSplit, splitChoices } from "./ReleaseSplit";
import { MoreCards, QuestionSummary, ReviewQuestions, type QuestionInbox } from "./ReviewQuestions";
import {
  albumDecisions, alreadyLinked, bindingChoice, bulkLinkTarget, bulkMergeTarget, canSeparate, explicitMergeTarget, groupCandidates, isResearched, keepSeparate, linkedCandidates, linkTarget,
  tracklistCounts, isCatalogHealing, manualReleaseChoice, mergeLabel, reviewDecisionKind, standardSuggestion,
} from "./reviewChoices";
import type { Action, AlbumDecision, Resolution } from "./reviewChoices";
import { PreviewScope, useTrackPreview } from "./TrackPreview";
import type { AuditTrack, ConfidenceTier, PrimaryOverrides, ReviewBinding, ReviewDecision, ReviewItem, ReviewList, ReviewResearch, ReviewTrack, TrackPage } from "./types";
import {
  Artwork, OpenLink, ProviderBadge, PROVIDER_NAME, TrackSourceBadge, durationDelta, formatDuration,
} from "./ui";

const REASON_LABEL: Record<string, string> = {
  catalog_relink: "Catalog relink",
  catalog_replacement: "Catalog replacement",
  duplicate_recording: "Duplicate recording",
  exclusion_recheck: "Excluded pair re-check",
  binding_conflict: "Binding conflict",
  artist_mismatch: "Artist credit mismatch",
  recording_mismatch: "Conflicting recording evidence",
  version_mismatch: "Version mismatch",
  duration_mismatch: "Duration mismatch",
  album_mismatch: "Album mismatch",
  album: "Album names differ",
  missing_metadata: "Missing metadata",
  multiple_candidates: "Multiple candidates",
};
const DECISIONS: Record<ReviewDecision, string> = {
  all: "All types", bind_release: "Bind", link_group: "Link", binding_conflict: "Bound Conflicts",
};
const TIER_LABEL = { high: "High", medium: "Medium", low: "Low" };
const PAGE_SIZE = 50;
const SCOPE_OPTIONS = { all: "All", likes_and_paired: "Likes & Paired", likes_only: "Likes Only" };
const SORT_OPTIONS = { confidence_desc: "Highest Confidence", created_asc: "Oldest", reason: "Reason" };
type BatchItem = Resolution & { review_id: string };
type DecisionReceipt = { review_id: string; changed_review_ids?: string[] };
type BatchResult = {
  succeeded: DecisionReceipt[];
  failed: { review_id: string; status_code: number; detail: string }[];
};

const SPLIT_PATH = "/api/audit/tracks?release_state=split_candidates&limit=";
const SPLIT_SIZE = 25;

export function ReviewsPanel({
  reviewId, onPendingChange, withResearch, onResearchChange, reload, query, clearSearch, workflow, holdSummary, onHoldsCount, inbox,
  others, doubles, onDoublesWaiting, onCleanUpsWaiting,
}: {
  reviewId?: string; onPendingChange: (delta: number) => void;
  workflow?: "splits" | "holds" | "questions" | "doubles";
  /** How many cards of other kinds wait: clean-ups, duplicates, holds and questions. */
  others: number;
  doubles?: number | null; onDoublesWaiting: (cards: number) => void;
  onCleanUpsWaiting: (cards: number) => void;
  inbox: QuestionInbox;
  holdSummary: HoldSummary | null;
  onHoldsCount: (summary: HoldSummary) => void;
  query: string; clearSearch: () => void;
  reload: () => Promise<void>;
  withResearch: boolean; onResearchChange: (enabled: boolean) => void;
}) {
  const [status, setStatus] = useState("pending");
  const [decision, setDecision] = useState<ReviewDecision>("all");
  const [scope, setScope] = useState("all");
  const [confidence, setConfidence] = useState("all");
  const [reason, setReason] = useState("all");
  const [sort, setSort] = useState("confidence_desc");
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);
  const [splitCount, setSplitCount] = useState<number | "unavailable">();
  const [reports, setReports] = useState(new Map<string, ReviewList>());
  const [failure, setFailure] = useState<{ path: string; message: string }>();
  const [stale, setStale] = useState("");
  const splitPages = useRef(new Map<string, TrackPage>());
  const activeCache = splitPages.current;
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [activePreview, setActivePreview] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState<BatchResult | null>(null);
  const writing = useRef(false);
  const resumeAt = useRef<number | null>(null);
  const cards = useRef(new Map<string, HTMLElement>());

  const pending = !reviewId && status === "pending";
  const params = new URLSearchParams(reviewId ? { review_id: reviewId, status: "all", decision: "all" } : {
    status, decision: pending ? "all" : decision, scope, confidence, sort,
    limit: pending ? "200" : String(PAGE_SIZE), offset: pending ? "0" : String(offset),
  });
  if (!reviewId && reason !== "all") params.set("reason", reason);
  if (!reviewId && query && workflow !== "questions") params.set("q", query);
  if (withResearch) params.set("with_research", "true");
  const path = "/api/reviews?" + params.toString();
  const snapshot = reports.get(path);
  const report = snapshot && pending ? pendingView(snapshot, decision, offset, PAGE_SIZE) : snapshot;
  const disabled = busy || !report || !!stale;
  const loadError = failure?.path === path && failure.message;

  useEffect(() => {
    if (snapshot || busy) return;
    const controller = new AbortController();
    const load = pending ? loadSnapshot<ReviewList>(path, controller.signal) : api<ReviewList>(path, { signal: controller.signal });
    load.then(result => {
      if (controller.signal.aborted) return;
      setFailure(undefined);
      setReports(prev => {
        const next = new Map(prev);
        if (next.size >= 12) next.delete(next.keys().next().value!);
        return next.set(path, result);
      });
    }).catch(err => {
      if (!controller.signal.aborted) setFailure({ path, message: err instanceof Error ? err.message : "Could not load reviews." });
    });
    return () => controller.abort();
  }, [path, pending, snapshot, revision, busy]);

  useEffect(() => {
    if (!reviewId && report && offset && offset >= report.total) {
      setOffset(Math.max(0, Math.floor((report.total - 1) / PAGE_SIZE) * PAGE_SIZE));
    }
  }, [reviewId, report, offset]);

  useEffect(() => {
    const controller = new AbortController();
    api<TrackPage>(SPLIT_PATH + "1", { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setSplitCount(result.total);
    }).catch(() => {
      if (!controller.signal.aborted) setSplitCount("unavailable");
    });
    return () => controller.abort();
  }, [revision]);

  function focusCard(id: string) {
    const card = cards.current.get(id);
    card?.focus({ preventScroll: true });
    card?.scrollIntoView({ block: "nearest" });
  }

  useEffect(() => {
    if (!report || resumeAt.current === null) return;
    const review = report.reviews[Math.min(resumeAt.current, report.reviews.length - 1)];
    resumeAt.current = null;
    if (review && document.activeElement === document.body) focusCard(review.review_id);
  }, [report]);

  const resetView = useCallback(() => {
    setSelected(new Set());
    setActivePreview(null);
    resumeAt.current = null;
    setFeedback(null);
    setError("");
    setOffset(0);
  }, []);

  useEffect(resetView, [workflow, withResearch, query, reviewId, resetView]);

  function refresh() {
    resetView();
    setReports(new Map());
    splitPages.current = new Map();
    setFailure(undefined);
    setStale("");
    setRevision(n => n + 1);
    void reload();
  }

  function finish(ids: Set<string>, destination: string) {
    if (!ids.size) return;
    onPendingChange(destination === "pending" ? ids.size : -ids.size);
    setSelected(old => new Set([...old].filter(id => !ids.has(id))));
    setReports(prev => {
      const next = new Map<string, ReviewList>();
      for (const [key, data] of prev) {
        const filter = new URL(key, location.origin).searchParams;
        if (filter.get("status") === destination || filter.has("review_id")) continue;
        next.set(key, withoutDecisions(data, ids, destination));
      }
      return next;
    });
    for (const [key, page] of splitPages.current) {
      splitPages.current.set(key, removeRelatedReviews(page, ids));
    }
    if (reviewId) window.location.hash = "review/splits";
  }

  async function update(run: () => Promise<void>) {
    if (disabled || writing.current) return;
    writing.current = true;
    setBusy(true);
    setFeedback(null);
    setError("");
    const active = document.activeElement?.closest("[data-review-id]");
    const index = report.reviews.findIndex((r) => r.review_id === active?.getAttribute("data-review-id"));
    try {
      await run();
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not update the review.";
      if (!(err instanceof ApiError) || [404, 409].includes(err.status) || err.status >= 500) setStale(message);
      else setError(message);
    } finally {
      resumeAt.current = index >= 0 ? index : null;
      setActivePreview(null);
      writing.current = false;
      setBusy(false);
    }
  }

  function act(id: string, resolution?: Resolution) {
    void update(async () => {
      if (resolution?.action === "skip") {
        resolution = { ...resolution, expected_choice_revision: report?.reviews.find(r => r.review_id === id)?.choice_revision };
      }
      const revision = report?.reviews.find(r => r.review_id === id)?.choice_revision;
      if (!resolution && !revision) {
        setStale("This decision needs a fresh copy.");
        return;
      }
      const receipt = await api<DecisionReceipt>("/api/reviews/" + encodeURIComponent(id) + (resolution ? "/resolve" : "/undo"), {
        method: "POST", body: JSON.stringify(resolution ?? { expected_choice_revision: revision }),
      });
      finish(new Set([id, ...(receipt.changed_review_ids ?? [])]), !resolution ? "pending" : resolution.action === "skip" ? "skipped" : "resolved");
    });
  }

  const rows = report?.reviews ?? [];
  const chosen = rows.filter((r) => selected.has(r.review_id) && reviewDecisionKind(r) !== "binding_conflict");
  const separable = chosen.filter(canSeparate);
  const merges: BatchItem[] = chosen.flatMap((r) => {
    const target = bulkMergeTarget(r);
    return target ? [{ ...target, review_id: r.review_id }] : [];
  });

  const links: BatchItem[] = chosen.flatMap((r) => {
    const target = bulkLinkTarget(r);
    return target ? [{ ...target, review_id: r.review_id }] : [];
  });

  function batch(action: Action) {
    const rows = action === "keep_separate" ? separable : chosen;
    submit(action, action === "merge" ? merges : action === "link_alias" ? links : rows.map((r) => ({
      review_id: r.review_id, ...(action === "keep_separate" ? keepSeparate(r) : { action, expected_choice_revision: r.choice_revision }),
    })));
  }

  function submit(action: Action, items: BatchItem[]) {
    void update(async () => {
      // The server takes a manual release choice only as a decision of its own.
      const result = items.some(item => item.manual_release_choice) ? await resolveEach(items)
        : await api<BatchResult>("/api/reviews/batch-resolve", {
          method: "POST", body: JSON.stringify({ items }),
        });
      const changed = new Set(result.succeeded.flatMap(item => [item.review_id, ...(item.changed_review_ids ?? [])]));
      // Linking a reciprocal pair may close the later item before its turn in the batch.
      const failed = result.failed.filter(f => !changed.has(f.review_id));
      setFeedback({ succeeded: [...changed].map(review_id => ({ review_id })), failed });
      finish(changed, action === "skip" ? "skipped" : "resolved");
      if (failed.some(f => [404, 409].includes(f.status_code) || f.status_code >= 500)) {
        setStale("Some reviews changed. The other decisions were saved.");
      }
    });
  }

  function change(set: (value: string) => void, value: string) {
    resetView();
    set(value);
  }

  const counts = report?.counts_by_status ?? {};
  const decisions = report?.counts_by_decision;
  const held = holdSummary && holdSummary !== "unavailable" ? holdSummary.count : 0;
  const heldWarning = holdWarning(holdSummary);
  const amount = (n: unknown) => typeof n === "number" ? ` (${n.toLocaleString()})` : "";
  const types: Record<string, string> = {};
  for (const value of Object.keys(DECISIONS) as ReviewDecision[]) {
    types[value] = DECISIONS[value] + (value === "all" ? "" : amount(decisions?.[value]));
  }
  // These have a page of their own.
  types.splits = "Split Releases" + amount(splitCount);
  if (held || heldWarning) types.holds = "Likes Holds" + amount(held);
  if (doubles != null) types.doubles = "Duplicates" + amount(doubles);
  if (inbox.enabled) types.questions = "Questions" + amount(inbox.data?.pending);
  const back = <a className="review-back" href="#review"><ChevronLeft size={16} aria-hidden="true" /> All reviews</a>;
  if (workflow === "questions") return (
    <Flex direction="column" gap="4">
      {back}
      <ReviewQuestions inbox={inbox} query={query} clearSearch={clearSearch} />
    </Flex>
  );
  if (workflow === "doubles") return (
    <Flex direction="column" gap="4">
      {back}
      <Doubles query={query} onWaiting={onDoublesWaiting} />
    </Flex>
  );
  const reasonOptions = { ...REASON_LABEL };
  for (const item of [...Object.keys(report?.counts_by_reason ?? {}), reason]) {
    if (item !== "all" && !reasonOptions[item]) reasonOptions[item] = item;
  }
  const confidenceOptions: Record<string, string> = { all: "All confidence" };
  for (const tier of Object.keys(TIER_LABEL) as ConfidenceTier[]) {
    confidenceOptions[tier] = TIER_LABEL[tier] + " (" + (report?.counts_by_confidence[tier] ?? 0) + ")";
  }
  const filters = [decision, scope, confidence, reason].filter(value => value !== "all").length + Number(withResearch);
  const filtered = !!(filters || query);
  const everything = pending && !filtered;
  return (
    <Flex direction="column" gap="4">
      {reviewId ? <Flex gap="3"><a href="#review/splits">Split Releases</a><a href="#review">All reviews</a></Flex>
        : workflow && back}
      <Flex align="center" gap="2" wrap="wrap" justify="between">
        {stale ? <Text size="2" role="alert" color="amber">{stale} Refresh before making another decision.</Text>
          : <Text size="1" color="gray">Refresh to see changes from other sessions.</Text>}
        <Button size="1" variant="soft" disabled={busy} onClick={refresh}>Refresh</Button>
      </Flex>
      {workflow ? (
        workflow === "holds"
          ? <HoldsPanel key={revision} query={query} clearSearch={clearSearch} onCount={onHoldsCount} />
          : <SplitReleasesPanel key={query + revision} query={query} clearSearch={clearSearch} cache={activeCache}
              stale={!!stale} onConflict={msg => { if (activeCache === splitPages.current) setStale(msg); }}
              onSaved={resolved => {
                if (activeCache !== splitPages.current) return;
                finish(new Set(resolved), "resolved");
                setSplitCount(n => typeof n === "number" ? Math.max(0, n - 1) : n);
              }} />
      ) : (
        <>
          {!reviewId && <>
          <div className="review-tools">
            <div className="review-states" role="group" aria-label="Review status">
              {["pending", "resolved", "skipped"].map(value =>
                <button key={value} disabled={busy} aria-pressed={value === status} onClick={() => change(setStatus, value)}>
                  {value[0].toUpperCase() + value.slice(1)} <span>{report
                    ? ((counts[value] ?? 0) + (value === "pending" && !filtered ? others : 0)).toLocaleString() : "–"}</span>
                </button>
              )}
            </div>
            <Popover.Root>
              <Popover.Trigger>
                <button className="filter-trigger" data-active={filters > 0} disabled={busy}>
                  <SlidersHorizontal size={16} /> Filters {filters > 0 && <b>{filters}</b>}
                </button>
              </Popover.Trigger>
              <Popover.Content width="290px" aria-label="Review filters">
                <Flex direction="column" gap="3">
                  <Filter label="Type" value={decision} options={types} disabled={busy}
                    onChange={value => {
                      if (value in DECISIONS) change(next => setDecision(next as ReviewDecision), value);
                      else window.location.hash = "review/" + value;
                    }} />
                  {[
                    { label: "Scope", value: scope, options: SCOPE_OPTIONS, set: setScope },
                    { label: "Confidence", value: confidence, options: confidenceOptions, set: setConfidence },
                    { label: "Reason", value: reason, options: { all: "All reasons", ...reasonOptions }, set: setReason },
                    { label: "Sort", value: sort, options: SORT_OPTIONS, set: setSort },
                  ].map((filter) => (
                    <Filter
                      key={filter.label} label={filter.label} value={filter.value} options={filter.options}
                      disabled={busy} onChange={(value) => change(filter.set, value)}
                    />
                  ))}
                  <Filter label="Research" value={withResearch ? "with" : "all"}
                    options={{ all: "All reviews", with: "With research" }} disabled={busy}
                    onChange={(value) => onResearchChange(value === "with")} />
                  <Popover.Close><Button>Done</Button></Popover.Close>
                </Flex>
              </Popover.Content>
            </Popover.Root>
          </div>
          <PreviewScope.Provider value={[activePreview, setActivePreview]}>
            <CleanUps key={revision} hidden={!everything} onWaiting={onCleanUpsWaiting} />
          </PreviewScope.Provider>
          {everything && <>
            <QuestionSummary inbox={inbox} />
            {(held > 0 || heldWarning) && <MoreCards href="#review/holds" icon={<CirclePause size={23} aria-hidden="true" />}
              title="Likes on hold" count={held || undefined} action="Open holds">
              {heldWarning ? heldWarning + "." : "The sync leaves these Likes alone for now."}
            </MoreCards>}
            {!!doubles && <MoreCards href="#review/doubles" icon={<AudioLines size={23} aria-hidden="true" />}
              title="Duplicates" count={doubles} action="Listen">
              Uploads that are on YouTube Music twice.
            </MoreCards>}
          </>}
          {filtered && <div>
            <Button variant="soft" color="gray" disabled={busy} onClick={() => {
              resetView();
              clearSearch(); setDecision("all"); setScope("all"); setConfidence("all"); setReason("all");
              if (withResearch) onResearchChange(false);
            }}>Clear filters</Button>
          </div>}
          {status === "pending" && chosen.length > 0 && (
            <Flex gap="2" wrap="wrap" align="center" aria-label="Bulk actions">
              {merges.length > 0 && <Button disabled={disabled} onClick={() => batch("merge")}>
                Bind candidate 1 ({merges.length})
              </Button>}
              {links.length > 0 && <Button disabled={disabled} onClick={() => batch("link_alias")}>
                Link candidate 1 ({links.length})
              </Button>}
              {separable.length > 0 && <Button disabled={disabled} variant="soft" onClick={() => batch("keep_separate")}>
                Separate ({separable.length})
              </Button>}
              <Button disabled={disabled} variant="soft" onClick={() => batch("skip")}>
                Skip ({chosen.length})
              </Button>
              <Button variant="ghost" disabled={disabled} onClick={() => setSelected(new Set())}>Clear selection</Button>
            </Flex>
          )}
      </>}
      {feedback && (
        <Box role="status">
          <Text as="p">Resolved {feedback.succeeded.length} {feedback.succeeded.length === 1 ? "item" : "items"}.</Text>
          {feedback.failed.map((failure) => (
            <Text as="p" size="2" color="amber" key={failure.review_id}>
              {failure.review_id} ({failure.status_code}) · {failure.detail}
            </Text>
          ))}
        </Box>
      )}
      {error && <Text role="alert" color="red">{error}</Text>}
      {loadError && (
        <Flex gap="3" align="center">
          <Text role="alert" color="red">{loadError}</Text>
          <Button variant="soft" onClick={refresh}>Retry</Button>
        </Flex>
      )}
      {!report && !loadError && <Text color="gray" role="status">Loading reviews…</Text>}
      {report && !rows.length && !(everything && others) && <div className="empty-panel">
        <h2>{everything ? "Nothing to review" : "No matches in this view"}</h2>
        <p>{filtered ? "Try a different search or filter." : "You can find other decisions under Resolved or Skipped."}</p>
      </div>}
      <PreviewScope.Provider value={[activePreview, setActivePreview]}>
        {rows.map((review) => {
          const id = review.review_id;
          return (
            <Card key={id} data-review-id={id} tabIndex={0} aria-label={"Review " + review.source_track.title}
              ref={(node) => {
                if (node) cards.current.set(id, node);
                else cards.current.delete(id);
              }} className="review-card">
              <ReviewCard review={review} rows={rows} standalone={!!reviewId} disabled={disabled} onAct={act}
                onAlbum={({ action, items }) => submit(action, items)} checked={selected.has(id)}
                onCheck={(checked) => setSelected((old) => {
                  const next = new Set(old);
                  if (checked) next.add(id);
                  else next.delete(id);
                  return next;
                })} />
            </Card>
          );
        })}
      </PreviewScope.Provider>
      {report && report.total > PAGE_SIZE && (
        <Flex gap="3" align="center" wrap="wrap">
          <Button disabled={busy || !offset} onClick={() => { resetView(); setOffset(offset - PAGE_SIZE); }}>Previous</Button>
          <Text size="2">{offset + 1}–{offset + rows.length} of {report.total}</Text>
          <Button disabled={busy || offset + rows.length >= report.total} onClick={() => { resetView(); setOffset(offset + PAGE_SIZE); }}>Next</Button>
        </Flex>
      )}
        </>
      )}
    </Flex>
  );
}

async function resolveEach(items: BatchItem[]) {
  const result: BatchResult = { succeeded: [], failed: [] };
  for (const { review_id, ...resolution } of items) {
    try {
      result.succeeded.push(await api<DecisionReceipt>("/api/reviews/" + encodeURIComponent(review_id) + "/resolve", {
        method: "POST", body: JSON.stringify(resolution),
      }));
    } catch (err) {
      if (!(err instanceof ApiError)) throw err;
      result.failed.push({ review_id, status_code: err.status, detail: err.message });
    }
  }
  return result;
}

function Filter({ label, value, options, disabled, onChange }: {
  label: string; value: string; options: Record<string, string>; disabled: boolean; onChange: (v: string) => void;
}) {
  return (
    <Flex direction="column" gap="1">
      <Text size="1" color="gray">{label}</Text>
      <Select.Root value={value} disabled={disabled} onValueChange={onChange}>
        <Select.Trigger aria-label={label} />
        <Select.Content>
          {Object.entries(options).map(([v, text]) => (
            <Select.Item key={v} value={v}>{text}</Select.Item>
          ))}
        </Select.Content>
      </Select.Root>
    </Flex>
  );
}

function MergeOptions({ review, track, disabled, primary, setPrimary }: {
  review: ReviewItem; track: ReviewTrack; disabled: boolean;
  primary: PrimaryOverrides; setPrimary: (primary: PrimaryOverrides) => void;
}) {
  const group = useId();
  return (
    <Flex direction="column" align="start" gap="2">
      {track.exclusion_blocked && (
        <div className="review-exclusion">
          <Text as="p" size="2" weight="bold">Previously kept separate</Text>
          <Text as="p" size="2">Merging removes the following exclusions and cannot be undone.</Text>
          {track.blocking_exclusions?.map(pair => (
            <Text as="p" size="1" key={pair.exclusion_id}>
              {PROVIDER_NAME[pair.provider_a]} {pair.catalog_id_a} ↔ {PROVIDER_NAME[pair.provider_b]} {pair.catalog_id_b}
            </Text>
          ))}
        </div>
      )}
      {!!track.merge_aliases?.length && (
        <Text as="p" size="1" color="gray">
          The primary ID identifies the saved track. For new Likes and playlist entries,
          sync can choose another verified audio copy.
        </Text>
      )}
      {track.merge_aliases?.map(({ provider, primary_catalog_id: kept, catalog_id: moved }) => {
        const selected = primary[provider] ?? kept;
        return (
          <fieldset key={provider} disabled={disabled} className="review-primary">
            <legend>{PROVIDER_NAME[provider]} primary</legend>
            {[kept, moved].map(id => {
              const recording = (id === kept ? track : review.source_track).bindings?.find(
                b => b.provider === provider && b.catalog_id === id,
              );
              const details = recording && [
                recording.album, formatDuration(recording.duration_ms), recording.content_rating,
                ...audioBadges(recording.audio_traits),
              ].filter(Boolean).join(" · ");
              return (
                <label key={id}>
                  <input type="radio" name={group + provider} value={id} checked={id === selected}
                    onChange={() => setPrimary({ ...primary, [provider]: id })} />
                  <span>{details && details + " · "}{id}</span>
                </label>
              );
            })}
            <Text size="1" color="gray">Keep {selected} as primary. Save {selected === kept ? moved : kept} as an alias.</Text>
          </fieldset>
        );
      })}
    </Flex>
  );
}

function RecordingSet({ track, review, sourceDuration, onSplit, disabled }: {
  track: ReviewTrack; review: ReviewItem; sourceDuration?: number | null;
  onSplit?: (choice: Resolution) => void; disabled?: boolean;
}) {
  const bindings = track.bindings ?? [];
  const audit = ["duplicate_recording", "exclusion_recheck", "binding_conflict"].includes(review.reason);
  const representative = bindings.find(b => b.provider === track.provider && b.catalog_id === track.catalog_id);
  if (!bindings.length || (!audit && bindings.length === 1)) {
    return <TrackCard track={track} binding={representative} sourceDuration={sourceDuration} />;
  }
  return (
    <div className="review-bindings">
      {bindings.map(binding => {
        const choice = onSplit && !binding.is_alias && bindingChoice(review, binding.provider);
        const shown = binding === representative
          ? { ...track, ...binding, title: binding.title || track.title, artist: binding.artist || track.artist,
            album: binding.album || track.album, duration_ms: binding.duration_ms ?? track.duration_ms,
            artwork_url: binding.artwork_url || track.artwork_url, isrc: binding.isrc || track.isrc }
          : binding;
        return (
          <div className="review-binding" key={binding.provider + binding.catalog_id}>
            <Text size="1" color="gray">{binding.is_alias ? "Alias" : "Primary"} · {binding.catalog_id}</Text>
            <TrackCard track={shown} binding={binding} compact sourceDuration={sourceDuration} />
            {choice && <Button variant="soft" color="amber" mt="2" size="1" disabled={disabled}
              onClick={() => onSplit(choice)}>Separate {PROVIDER_NAME[binding.provider]}</Button>}
          </div>
        );
      })}
    </div>
  );
}

function unavailableReason(review: ReviewItem, track: ReviewTrack, bind: Resolution | null, link: Resolution | null) {
  if (bind && link) return null;
  const reason = track.comparison_reason || (isResearched(track, review.research) && review.research?.comparison_reason);
  if (reason) return reason;
  if (alreadyLinked(review, track)) return "Already linked.";
  if ((!bind && track.manual_bind_available) || (!link && track.manual_link_available)) return "Refresh to verify this choice.";
  const source = review.source_track.source_type ?? "catalog";
  const target = track.source_type ?? "catalog";
  if (source === "local" || target === "local") return "Local files can’t be bound or linked.";
  if (!bind && source !== target) return "Uploads and catalog tracks need separate releases.";
  if (!bind && track.mixed_release) return "Resolve the conflicting binding before combining releases.";
  if (!bind && track.tracklist_verdict === "different") return "Bind requires matching tracklists.";
  if (!bind && !link) return "No verified target is available.";
  if (isCatalogHealing(review) && !bind) return "Only an unclaimed catalog ID can replace this one.";
  return bind ? "Link requires a separate release." : "Bind requires a compatible release.";
}

function CandidateActions({ review, track, target, disabled, onAct }: {
  review: ReviewItem; track: ReviewTrack; target: Resolution | null; disabled: boolean;
  onAct: (choice: Resolution) => void;
}) {
  const [primary, setPrimary] = useState<PrimaryOverrides>({});
  const [confirmed, setConfirmed] = useState(false);
  const reasonId = useId();
  const explicit = explicitMergeTarget(review, track, primary);
  const bind = explicit ?? target ?? manualReleaseChoice(review, track, "merge");
  const link = linkTarget(review, track) ?? manualReleaseChoice(review, track, "link_alias");
  const blocked = link?.override_exclusions;
  const reason = unavailableReason(review, track, bind, link);
  return <Flex direction="column" gap="2" mt="2">
    {explicit && <MergeOptions review={review} track={track} disabled={disabled} primary={primary} setPrimary={setPrimary} />}
    {blocked && <div className="review-exclusion">
      <Text as="p" size="2" weight="bold">Linking removes these exclusions across both groups</Text>
      {track.link_blocking_exclusions?.map(pair => (
        <Text as="p" size="1" key={pair.exclusion_id}>
          {PROVIDER_NAME[pair.provider_a]} {pair.catalog_id_a} ↔ {PROVIDER_NAME[pair.provider_b]} {pair.catalog_id_b}
        </Text>
      ))}
      <label>
        <input type="checkbox" checked={confirmed} disabled={disabled}
          onChange={event => setConfirmed(event.target.checked)} /> Remove all listed exclusions
      </label>
    </div>}
    <Flex gap="2" wrap="wrap" align="center">
      <Button variant="soft" disabled={disabled || !bind}
        aria-describedby={!bind ? reasonId : undefined}
        color={bind?.override_exclusions ? "amber" : undefined} onClick={() => bind && onAct(bind)}>
        {bind?.override_exclusions ? "Bind and override exclusion" : mergeLabel(review)}
      </Button>
      <Button variant="soft" disabled={disabled || !link || !!blocked && !confirmed}
        aria-describedby={!link ? reasonId : undefined} onClick={() => link && onAct(link)}>
        {blocked ? "Link and override exclusion" : "Link"}
      </Button>
      {reason && <Text size="1" color="gray" id={reasonId}>{reason}</Text>}
    </Flex>
  </Flex>;
}

function LinkedUploadBadge({ groups }: { groups: ReviewTrack["recording_group"][] }) {
  if (!groups.some(group => group?.siblings?.some(sibling =>
    sibling.has_ytm_upload === true ||
      (sibling.source_type === "upload" && sibling.exact_providers?.includes("ytm"))
  ))) return null;
  return <Badge color="violet" variant="outline">Linked YouTube Music upload</Badge>;
}

// Linked releases sit under the source. The only thing left to decide is whether
// the server can use one of them on the service this question is about.
function LinkedCopy({ review, tracks, disabled, onAct }: {
  review: ReviewItem; tracks: ReviewTrack[]; disabled: boolean; onAct: (choice: Resolution) => void;
}) {
  const track = tracks.find(t => t.link_fallback) ?? tracks[0];
  const choice = linkTarget(review, track);
  const research = tracks.some(t => isResearched(t, review.research)) ? review.research : null;
  return <Box role="group" aria-label="Already linked" className="review-linked">
    <Text as="p" size="2" weight="medium" mb="2">Already linked</Text>
    <Flex direction="column" gap="2">
      {tracks.map((recording, i) => <RecordingSet key={i} review={review} track={recording}
        sourceDuration={review.source_track.duration_ms} />)}
      {research && <ResearchEvidence research={research} />}
    </Flex>
    {choice && <Button variant="soft" mt="2" disabled={disabled} onClick={() => onAct(choice)}>
      Use this on {PROVIDER_NAME[track.provider ?? ""] ?? "this service"}
    </Button>}
  </Box>;
}

function ReviewCandidate({ label, review, rows, tracks, target, disabled, onAct, onAlbum }: {
  label: string; review: ReviewItem; rows: ReviewItem[]; tracks: ReviewTrack[]; target: Resolution | null;
  disabled: boolean; onAct: (choice: Resolution) => void; onAlbum: (choice: AlbumDecision) => void;
}) {
  // A matching annotation replaces its ranked row, even when it is a later
  // member of a group. Use that same recording for both display and actions.
  const research = tracks.some(t => isResearched(t, review.research)) ? review.research : null;
  const track = research?.candidate ?? tracks.find(t => explicitMergeTarget(review, t) || t.link_fallback)
    ?? (target ? tracks[0] : tracks.find(t => manualReleaseChoice(review, t, "merge") || manualReleaseChoice(review, t, "link_alias")))
    ?? tracks[0];
  // A research row may omit the owner's bindings. Show the full set once
  // and retain any ranked or researched recording missing from that set.
  const bindings = tracks.find(t => (t.bindings?.length ?? 0) > 1)?.bindings;
  const recordings = bindings ? [
    { ...track, bindings },
    ...tracks.filter(t => !bindings.some(b => b.provider === t.provider && b.catalog_id === t.catalog_id))
      .map(t => ({ ...t, bindings: [] })),
  ] : tracks;
  const mixed = tracks.find(t => t.mixed_release)?.mixed_release;
  const counts = !mixed && (tracklistCounts(track) ?? tracks.map(tracklistCounts).find(Boolean));
  const albums = review.status === "pending" && tracks.length === 1 ? albumDecisions(rows, review, track) : [];
  return <Box role="group" aria-label={label} className="review-candidate">
    <Flex wrap="wrap" align="center" gap="2" mb="2">
      <Text size="2" weight="medium">{label}</Text>
      {counts && <Text size="1" color="gray">{counts}</Text>}
      {tracks.some(t => t.in_likes) && <Badge color="pink"><HeartFilledIcon /> Liked</Badge>}
      <LinkedUploadBadge groups={tracks.map(t => t.recording_group)} />
    </Flex>
    <Flex direction="column" gap="2">
      {recordings.map((recording, i) => <RecordingSet key={i} review={review} track={recording}
        sourceDuration={review.source_track.duration_ms} />)}
      {mixed && <Text as="p" size="2" color="amber">
        Both copies are track {mixed.position} of {mixed.track_count} with matching durations in order.
        Another {PROVIDER_NAME[mixed.other_provider]} binding has {mixed.other_count} tracks.
      </Text>}
      {research && <ResearchEvidence research={research} />}
    </Flex>
    {review.status === "pending" && <CandidateActions key={review.choice_revision + ":" + track.provider + ":" + track.catalog_id}
      review={review} track={track} target={target} disabled={disabled} onAct={onAct} />}
    {albums.length > 0 && <Flex gap="2" mt="2" wrap="wrap">
      {albums.map(album => <Button key={album.action} variant="soft" disabled={disabled} onClick={() => onAlbum(album)}>
        {album.action === "merge" ? "Bind" : "Link"} all {album.items.length} on this album
      </Button>)}
    </Flex>}
  </Box>;
}

function ReviewCard({ review, rows, checked, disabled, onCheck, onAct, onAlbum, standalone }: {
  standalone: boolean; review: ReviewItem; rows: ReviewItem[]; checked: boolean; disabled: boolean;
  onCheck: (v: boolean) => void; onAct: (id: string, resolution?: Resolution) => void;
  onAlbum: (choice: AlbumDecision) => void;
}) {
  const pending = review.status === "pending";
  const groups = groupCandidates(review);
  const linked = linkedCandidates(review);
  const research = review.research;
  const separateResearch = research && ![...groups, ...linked].some((group) => group.researched);
  const decision = reviewDecisionKind(review);
  const conflict = review.reason === "binding_conflict";
  const canSplit = conflict && pending && !review.binding_conflict_reason &&
    (review.source_track.bindings?.filter(b => !b.is_alias).length ?? 0) > 1;
  const heading = pending && review.binding_conflict_reason ? "Review how this track was saved"
    : decision === "binding_conflict"
    ? (conflict ? "Are these bound services the same recording?" : "Which edition owns this copy?")
    : isCatalogHealing(review) ? (review.replaced_catalog_id
      ? (review.resolution_action === "auto_heal" ? "Catalog ID replaced automatically" : "Catalog ID replaced")
      : "Replace the dead catalog ID on this release?") : null;
  const sourceHeader = <Flex wrap="wrap" align="center" gap="2" mb="2">
    {pending && decision !== "binding_conflict" && !standalone && (
      <Checkbox aria-label={"Select " + review.source_track.title}
        checked={checked} disabled={disabled} onCheckedChange={(v) => onCheck(v === true)} />
    )}
    <Text size="2" weight="medium">Source</Text>
    {(review.source_in_likes ?? review.source_track.in_likes) && <Badge color="pink"><HeartFilledIcon /> Liked</Badge>}
    <LinkedUploadBadge groups={[review.source_track.recording_group ?? review.recording_group]} />
  </Flex>;
  const comparison = decision === "link_group" && (review.source_track.source_type ?? "catalog") === "catalog" && (
    <ListeningComparison note={research?.note} recordings={[
      review.source_track, ...review.candidates, ...(research?.candidate ? [research.candidate] : []),
    ].flatMap(track => (track.source_type ?? "catalog") === "catalog" ? [...(track.bindings ?? []), track] : [])} />
  );
  const confirm = bindingChoice(review);
  const separable = (groups.length > 0 || !!research?.candidate) && canSeparate(review);
  function resolve(choice: Resolution) { onAct(review.review_id, choice); }
  return (
    <>
      {heading && <h3 className="review-question">{heading}</h3>}
      {conflict ? (
        <Box mt="3">
          {sourceHeader}
          <RecordingSet review={review} track={review.source_track} onSplit={canSplit ? resolve : undefined} disabled={disabled} />
          {canSplit &&
          <Text as="p" size="1" color="gray" mt="2">
            Splitting moves the provider and its aliases to a new track. This cannot be undone.
          </Text>}
        </Box>
      ) : <Flex gap="4" mt={heading ? "3" : undefined} wrap="wrap" align="start">
        <Box style={{ flex: "1 1 260px", minWidth: 0 }}>
          {sourceHeader}
          <RecordingSet review={review} track={review.source_track} />
          {linked.map(({ tracks }, i) => (
            <LinkedCopy key={i} review={review} tracks={tracks} disabled={disabled} onAct={resolve} />
          ))}
        </Box>
        <Flex direction="column" gap="3" style={{ flex: "1 1 260px", minWidth: 0 }}>
          {separateResearch && research.candidate && <ReviewCandidate label="Research" review={review} rows={[]}
            tracks={[research.candidate]} target={standardSuggestion(research, review)} disabled={disabled}
            onAct={resolve} onAlbum={onAlbum} />}
          {groups.map(({ tracks, target }, i) => (
            <ReviewCandidate key={i} label={"Candidate " + (i + 1)} review={review} rows={rows}
              tracks={tracks} target={target} disabled={disabled} onAct={resolve} onAlbum={onAlbum} />
          ))}
          {linked.length > 0 && !groups.length && !research?.candidate &&
            <Text size="2" color="gray">No other matches. You can skip this one.</Text>}
        </Flex>
      </Flex>}
      {research && !research.candidate && <Box mt="3"><ResearchEvidence research={research} /></Box>}
      {comparison}
      <Flex gap="2" mt="3" align="center" wrap="wrap" role="group" aria-label="Recording decision">
        {review.affected_playlists.map((name) => <Badge key={name} variant="outline">{name}</Badge>)}
        {pending && review.binding_conflict_reason ? (
          <Text size="2" color="amber">{review.binding_conflict_reason}</Text>
        ) : pending ? <>
          {confirm && <Button disabled={disabled} onClick={() => resolve(confirm)}>Bind</Button>}
          <Flex gap="2" ml="auto" align="center" justify="end" wrap="wrap">
            {separable && <Button variant="soft" disabled={disabled}
              onClick={() => resolve(keepSeparate(review))}>Separate</Button>}
            <Button variant="soft" color="gray" disabled={disabled} onClick={() => resolve({ action: "skip" })}>
              Skip
            </Button>
          </Flex>
        </> : review.resolution_action === "slot_filled" ? (
          <Text size="1" color="gray">Auto-resolved: provider slot filled</Text>
        ) : review.resolution_action === "split_provider" ? (
          <Text size="1" color="gray">Split into separate tracks</Text>
        ) : conflict && review.status === "resolved" && review.resolution_action === "apple_origin_correction" ? (
          <Text size="1" color="gray">Upload verified</Text>
        ) : review.resolution_action === "merge" && !review.replaced_catalog_id ? (
          <Text size="1" color="gray">Merged</Text>
        ) : <>
          <Text size="2">{review.resolution_action === "link_alias" ? "Linked" :
            review.resolution_action === "keep_separate" ? "Separated" :
            review.resolution_action === "confirm_bindings" ? "Bound" : review.status}</Text>
          <Button variant="soft" disabled={disabled} onClick={() => onAct(review.review_id)}>Undo</Button>
        </>}
      </Flex>
    </>
  );
}

function ResearchEvidence({ research }: { research: ReviewResearch }) {
  return (
    <Flex direction="column" gap="1">
      {!research.candidate && <Text size="2" weight="medium">Listening note</Text>}
      <Text size="2" style={{ whiteSpace: "pre-line", overflowWrap: "anywhere" }}>{research.note}</Text>
      {research.sources.length > 0 && (
        <Flex gap="2" wrap="wrap" align="baseline">
          <Text size="1" color="gray">Sources</Text>
          {research.sources.map((url, i) => (
            <Text size="1" key={i} style={{ overflowWrap: "anywhere" }}>
              <a href={url} target="_blank" rel="noopener noreferrer">{url.replace(/^https:\/\//, "")}</a>
            </Text>
          ))}
        </Flex>
      )}
    </Flex>
  );
}

function audioBadges(traits?: string[]): string[] {
  if (!traits?.length) return [];
  const set = new Set(traits);
  const labels: string[] = [];
  if (set.has("hi-res-lossless")) labels.push("Hi-Res Lossless");
  else if (set.has("lossless")) labels.push("Lossless");
  if (set.has("atmos")) labels.push("Dolby Atmos");
  else if (set.has("spatial")) labels.push("Spatial Audio");
  if (set.has("apple-digital-master")) labels.push("Digital Master");
  return labels;
}

function canPlayPublicly(track: ReviewTrack, binding?: ReviewBinding) {
  const copy = binding ?? track.bindings?.find(b =>
    b.provider === track.provider && b.catalog_id === track.catalog_id);
  if (track.source_type === "local" || copy?.source_type === "local") return false;
  return track.provider !== "ytm" || (copy?.source_type ?? track.source_type) !== "upload";
}

function TrackCard({ track, binding, sourceDuration, compact }: {
  track: ReviewTrack; binding?: ReviewBinding; sourceDuration?: number | null; compact?: boolean;
}) {
  // Display metadata may come from the owner, but a binding needs its own origin.
  // Spotify has no upload service. Apple Cloud Status identifies the exact Apple copy.
  const origin = (binding ?? track).source_type;
  const source = track.provider === "spotify" && origin !== "local" ? "catalog" : origin;
  const local = source === "local" || track.source_type === "local";
  const publicPlayback = canPlayPublicly(track, binding);
  const { toggle, player } = useTrackPreview(publicPlayback ? track : {}, track.title);
  const runtime = formatDuration(track.duration_ms);
  const delta = durationDelta(sourceDuration, track.duration_ms);
  const rating = track.content_rating ?? (track.explicit ? "explicit" : null);
  const traits = audioBadges(track.audio_traits);
  const cloud = track.provider === "apple" && !local ? binding?.apple_cloud_status ?? track.apple_cloud_status : undefined;
  return (
    <>
      <Flex gap="3" align="start" mt={compact ? "1" : undefined}>
        <Artwork url={track.artwork_url} size={compact ? 48 : 64} />
        <Box style={{ minWidth: 0, flex: 1 }}>
          <Text as="p" weight="medium">{track.title || "Untitled"}</Text>
          <Text as="p" size="2" color="gray">{track.artist || "Unknown artist"}{track.album ? " · " + track.album : ""}</Text>
          <Flex gap="2" mt="2" wrap="wrap" align="center">
            <ProviderBadge provider={track.provider} />
            {cloud === "Matched" || cloud === "Purchased" || cloud === "Uploaded"
              ? <Badge color="violet">{cloud === "Uploaded" ? "Uploaded" : `Uploaded · ${cloud}`}</Badge>
              : (source || !binding) && <TrackSourceBadge source={source} />}
            {rating === "explicit" && <Badge color="red" variant="soft">Explicit</Badge>}
            {!rating && track.explicit === false && <Badge color="gray">Not explicit</Badge>}
            {rating === "clean" && <Badge color="gray" variant="outline">Clean</Badge>}
            {traits.map((label) => <Badge key={label} color="indigo" variant="soft">{label}</Badge>)}
            {runtime && <Badge color="gray" variant="soft">{runtime}</Badge>}
            {track.isrc && <Badge variant="outline">{track.isrc}</Badge>}
            {delta && <Badge color={delta.color}>{delta.label}</Badge>}
            {toggle}
            {!local && <OpenLink href={track.provider_url} provider={track.provider} />}
          </Flex>
        </Box>
      </Flex>
      {player}
    </>
  );
}

function RelatedComparisons({ track }: { track: AuditTrack }) {
  if ((track.source_type ?? "catalog") !== "catalog" || !track.listening_comparisons?.length) return null;
  // A pending review can pair the source with several different candidate releases.
  const reviews = new Map<string, typeof track.listening_comparisons[number]>();
  for (const pair of track.listening_comparisons) {
    const prior = reviews.get(pair.review_id);
    if (prior) prior.recordings.push(...pair.recordings);
    else reviews.set(pair.review_id, { ...pair, recordings: [...pair.recordings] });
  }
  return [...reviews.values()].map(({ review_id, note, recordings }) => (
    <Box key={review_id} mt="3">
      <Text as="p" size="2" weight="bold">{note ? "Listening note from a related review" : "Related review"}</Text>
      {note && <Text as="p" size="2" style={{ whiteSpace: "pre-line" }}>{note}</Text>}
      <ListeningComparison recordings={recordings} note={note} />
      <Text size="2"><a href={`#review/item/${encodeURIComponent(review_id)}`}>Open related review</a></Text>
    </Box>
  ));
}

function SplitReleasesPanel({ query, clearSearch, cache, onSaved, stale, onConflict }: {
  query: string; clearSearch: () => void; cache: Map<string, TrackPage>; onSaved: (resolved: string[]) => void;
  stale: boolean; onConflict: (message: string) => void;
}) {
  const [offset, setOffset] = useState(0);
  const prompt = useRef<HTMLParagraphElement>(null);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<{ key: string; page?: TrackPage }>();
  const path = SPLIT_PATH + SPLIT_SIZE + "&offset=0" + (query ? "&q=" + encodeURIComponent(query) : "");
  const key = path + "#" + retry;
  const page = cache.get(path) ?? (result?.key === key ? result.page : undefined);

  function changePage(next: number) {
    setOffset(next);
    prompt.current?.scrollIntoView({ block: "start" });
  }

  useEffect(() => {
    if (page) return;
    const controller = new AbortController();
    loadSnapshot<TrackPage>(path, controller.signal).then(next => {
      if (controller.signal.aborted) return;
      cache.set(path, next);
      setResult({ key, page: next });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key });
    });
    return () => controller.abort();
  }, [key, path, cache, page]);

  // An earlier page can finish saving after the user has navigated to the last page.
  useEffect(() => {
    if (page && offset && offset >= page.total) {
      setOffset(Math.floor(Math.max(0, page.total - 1) / SPLIT_SIZE) * SPLIT_SIZE);
    }
  }, [page, offset]);

  function saved(id: string, resolved: string[]) {
    // Concurrent saves may finish in either order. Always edit the latest pages.
    for (const [key, current] of cache) {
      const tracks = current.tracks.filter(t => t.canonical_id !== id);
      if (tracks.length !== current.tracks.length) cache.set(key, { ...current, tracks, total: tracks.length });
    }
    const next = cache.get(path);
    setResult({ key, page: next });
    onSaved(resolved);
  }

  return <>
    <Text as="p" ref={prompt} size="2" className="review-prompt">
      Choose how the selected release relates to the original. Check any related review first.
    </Text>
    {!page && result?.key !== key ? <Text role="status" color="gray">Loading split candidates…</Text> :
      !page ? <Flex align="center" gap="3">
        <Text role="alert" color="red">Could not load split candidates.</Text>
        <Button variant="soft" onClick={() => setRetry(n => n + 1)}>Retry</Button>
      </Flex> : !page.tracks.length ? <div className="empty-panel" role="status">
        <CheckCheck size={32} />
        <h2>{query ? "No matching split candidates" : "No releases to split"}</h2>
        {query && <Button variant="soft" onClick={clearSearch}>Clear search</Button>}
      </div> : page.tracks.slice(offset, offset + SPLIT_SIZE).map(track => (
        <Card key={track.canonical_id} className="review-card split-card">
          <Flex align="center" gap="3">
            <Artwork url={track.artwork_url} size={56} />
            <Box>
              <Flex gap="2" align="center" wrap="wrap">
                <h3 className="review-question">{track.title || "Untitled"}</h3>
                <TrackSourceBadge source={track.source_type} />
                {track.liked && <Badge color="pink"><HeartFilledIcon /> Liked</Badge>}
              </Flex>
              <Text size="2" color="gray">{track.artist || "Unknown artist"} · {track.album || "Unknown album"}</Text>
            </Box>
          </Flex>
          <RelatedComparisons track={track} />
          <Flex direction="column" gap="2" mt="3">
            {splitChoices(track).map(binding => (
              <Flex key={binding.provider + binding.id} gap="2" align="center" wrap="wrap">
                <Artwork url={binding.artwork_url} size={32} />
                <ProviderBadge provider={binding.provider} />
                <Badge color="gray" variant="outline">{binding.alias ? "Alias" : "Primary"}</Badge>
                <Text size="2">{binding.album || "Unknown album"}</Text>
                {binding.distinct && <Badge color="amber">Different album</Badge>}
                {(track.source_type ?? "catalog") === "catalog" && <OpenLink href={binding.provider_url} provider={binding.provider} />}
              </Flex>
            ))}
          </Flex>
          {!stale && <ReleaseSplit decisionButtons track={track} onStart={() => {}} onConflict={onConflict} onChanged={ids => saved(track.canonical_id, ids)} />}
        </Card>
      ))}
    {page && page.total > SPLIT_SIZE && <Flex gap="3" align="center" wrap="wrap">
      <Button disabled={!offset} onClick={() => changePage(offset - SPLIT_SIZE)}>Previous</Button>
      <Text size="2">{offset + 1}–{Math.min(offset + SPLIT_SIZE, page.total)} of {page.total}</Text>
      <Button disabled={offset + SPLIT_SIZE >= page.total}
        onClick={() => changePage(offset + SPLIT_SIZE)}>Next</Button>
    </Flex>}
  </>;
}
