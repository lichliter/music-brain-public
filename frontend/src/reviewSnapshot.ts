import { api } from "./api";
import { reviewDecisionKind } from "./reviewChoices";
import type { ReviewDecision, ReviewList, TrackPage } from "./types";

// Pending decisions are one ordered snapshot. A tab is a view of those cards,
// so changing a tab or finishing a card never needs another round of previews.
export async function loadSnapshot<T extends ReviewList | TrackPage>(path: string, signal: AbortSignal): Promise<T> {
  const result = await api<T>(path, { signal });
  const keys = (page: ReviewList | TrackPage) => "tracks" in page
    ? page.tracks.map(t => t.canonical_id) : page.reviews.map(r => r.review_id);
  const ids = new Set(keys(result));
  while (ids.size < result.total) {
    const url = new URL(path, location.origin);
    url.searchParams.set("offset", String(ids.size));
    const next = await api<T>(url.pathname + url.search, { signal });
    const incoming = keys(next);
    if (next.total !== result.total || !incoming.length || incoming.some(id => ids.has(id))) {
      throw new Error("The queue changed while loading. Refresh to get the latest reviews.");
    }
    for (const id of incoming) ids.add(id);
    if ("reviews" in result && "reviews" in next) result.reviews.push(...next.reviews);
    else if ("tracks" in result && "tracks" in next) result.tracks.push(...next.tracks);
  }
  return result;
}

export function pendingView(snapshot: ReviewList, decision: ReviewDecision, offset: number, size: number): ReviewList {
  const rows = decision === "all" ? snapshot.reviews
    : snapshot.reviews.filter(row => reviewDecisionKind(row) === decision);
  return { ...snapshot, total: rows.length, reviews: rows.slice(offset, offset + size) };
}

export function withoutDecisions(snapshot: ReviewList, ids: Set<string>, destination: string): ReviewList {
  const counts = { ...snapshot.counts_by_status };
  const decisions = snapshot.counts_by_decision && { ...snapshot.counts_by_decision };
  const confidence = { ...snapshot.counts_by_confidence };
  const reasons = { ...snapshot.counts_by_reason };
  function decrement(counter: Record<string, number>, key: string) {
    if (counter[key]) counter[key]--;
  }
  const reviews = snapshot.reviews.filter(row => {
    if (!ids.has(row.review_id)) return true;
    if (decisions) decrement(decisions, reviewDecisionKind(row));
    decrement(counts, row.status);
    counts[destination] = (counts[destination] ?? 0) + 1;
    decrement(confidence, row.confidence_tier);
    decrement(reasons, row.reason);
    return false;
  });
  return { ...snapshot, reviews, total: snapshot.total - snapshot.reviews.length + reviews.length,
    counts_by_status: counts, counts_by_decision: decisions,
    counts_by_confidence: confidence, counts_by_reason: reasons };
}

export function removeRelatedReviews(page: TrackPage, ids: Set<string>): TrackPage {
  return { ...page, tracks: page.tracks.map(t => ({
    ...t, listening_comparisons: t.listening_comparisons?.filter(pair => !ids.has(pair.review_id)),
  })) };
}
