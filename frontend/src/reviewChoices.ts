import type { PrimaryOverrides, Provider, ReviewDecision, ReviewItem, ReviewResearch, ReviewTrack } from "./types";

export type Action = "merge" | "link_alias" | "keep_separate" | "skip" | "confirm_bindings" | "split_provider";
export type Resolution = {
  action: Action;
  manual_release_choice?: true;
  allow_aliases?: boolean;
  primary_overrides?: PrimaryOverrides;
  override_exclusions?: boolean;
  split_provider?: Provider;
  target_canonical_id?: string | null;
  target_provider?: string;
  target_catalog_id?: string;
  research_catalog_id?: string;
  expected_source_canonical_id?: string;
  expected_research_catalog_id?: string | null;
  expected_choice_revision?: string;
};

export function keepSeparate(review: ReviewItem): Resolution {
  return {
    action: "keep_separate",
    expected_choice_revision: review.choice_revision,
    expected_research_catalog_id: review.research?.candidate?.catalog_id ?? null,
  };
}

export function isCatalogHealing(review: ReviewItem) {
  return review.source_provider === review.target_provider &&
    ["catalog_relink", "catalog_replacement"].includes(review.reason);
}

export function mergeLabel(review: ReviewItem) {
  if (isCatalogHealing(review)) return "Replace on release";
  return "Bind";
}

function invalidHealingChoice(review: ReviewItem, track: ReviewTrack) {
  return isCatalogHealing(review) && (track.provider !== review.source_provider ||
    (track.source_type ?? "catalog") !== "catalog" ||
    (review.source_track?.source_type ?? "catalog") !== "catalog" || !!track.comparison_reason);
}

export function tracklistCounts(track: ReviewTrack) {
  const { source_track_count: source, candidate_track_count: candidate } = track;
  const count = (n: number) => n === 1 ? "1 track" : `${n} tracks`;
  if (!candidate) return source ? `${count(source)} on source` : null;
  if (!source) return count(candidate);
  return candidate === source ? `${count(candidate)} each` : `${count(candidate)} vs ${source} on source`;
}

function differentAlbum(track: ReviewTrack) {
  return track.album_match === "different" || !!track.distinct_album;
}

function requiresAlias(track: ReviewTrack, review: ReviewItem) {
  if (alreadyLinked(review, track)) return true;
  const source = review.source_track?.source_type ?? "catalog";
  const target = track.source_type ?? "catalog";
  if (track.tracklist_verdict === "different" || source !== target || source === "local") return true;
  if (isCatalogHealing(review)) {
    return !!track.canonical_id || !!track.requires_alias_link ||
      (differentAlbum(track) && !track.cover_confirmed_release);
  }
  if (differentAlbum(track)) {
    return source !== "catalog" || track.cover_confirmed_release !== true ||
      !!track.requires_alias_link || providersOverlap(review, track);
  }
  return !!track.requires_alias_link;
}

function mergeTarget(candidate?: ReviewTrack): Resolution | null {
  if (candidate?.provider && candidate.catalog_id) {
    return {
      action: "merge", target_provider: candidate.provider, target_catalog_id: candidate.catalog_id,
      ...(candidate.canonical_id ? { target_canonical_id: candidate.canonical_id } : {}),
    };
  }
  return candidate?.canonical_id ? { action: "merge", target_canonical_id: candidate.canonical_id } : null;
}

export function isResearched(track: ReviewTrack, research?: ReviewResearch | null) {
  const candidate = research?.candidate;
  return !!candidate && track.provider === candidate.provider && track.catalog_id === candidate.catalog_id;
}

type CandidateGroup = {
  tracks: ReviewTrack[];
  target: Resolution | null;
  researched: boolean;
  releaseDisagreement?: boolean;
};

// Only the dedicated controls can submit a destructive exception. Apply the
// same check to any server-provided suggestion as to the ranked candidates.
export function standardSuggestion(research: ReviewResearch, review: ReviewItem): Resolution | null {
  const choice: Resolution | null = research.resolution;
  if (!research.candidate || research.candidate.manual_bind_available ||
      requiresAlias(research.candidate, review) || !choice || choice.action !== "merge" ||
      choice.manual_release_choice || choice.override_exclusions || choice.allow_aliases ||
      choice.primary_overrides || research.candidate?.exclusion_blocked || research.candidate?.merge_aliases?.length) {
    return null;
  }
  if (isCatalogHealing(review) && (invalidHealingChoice(review, research.candidate) ||
      research.comparison_reason || choice.target_canonical_id ||
      choice.research_catalog_id !== research.candidate.catalog_id ||
      choice.expected_source_canonical_id !== review.canonical_id)) return null;
  if (research.candidate.individual_bind_only && (!review.choice_revision ||
      research.candidate.canonical_id || !research.candidate.catalog_id ||
      research.candidate.provider !== review.target_provider || choice.target_canonical_id ||
      choice.research_catalog_id !== research.candidate.catalog_id ||
      choice.expected_source_canonical_id !== review.canonical_id)) return null;
  return review.choice_revision ? { ...choice, expected_choice_revision: review.choice_revision } : choice;
}

// The extra permissions apply only to a click on this exact, visible recording.
// Never add these targets to the groups used for batch approval.
export function manualReleaseChoice(
  review: ReviewItem, track: ReviewTrack, action: "merge" | "link_alias",
): Resolution | null {
  const bind = action === "merge";
  if ((bind ? track.manual_bind_available : track.manual_link_available) !== true) return null;
  if (!bind && track.owned_link_available === false) return null;
  const research = isResearched(track, review.research);
  if (research ? track !== review.research?.candidate : !review.candidates.includes(track)) return null;
  if (!review.choice_revision || !review.canonical_id || !track.catalog_id || !track.provider ||
      track.provider !== review.target_provider || track.canonical_id === review.canonical_id ||
      review.reason === "binding_conflict" || isCatalogHealing(review) || alreadyLinked(review, track)) return null;
  const source = review.source_track?.source_type ?? "catalog";
  const target = track.source_type ?? "catalog";
  if (source === "local" || target === "local" || (bind && source !== target)) return null;
  if (bind ? track.exclusion_blocked || track.merge_aliases?.length : track.link_exclusion_blocked) return null;
  return {
    action, manual_release_choice: true, expected_choice_revision: review.choice_revision,
    ...(track.canonical_id ? { target_canonical_id: track.canonical_id } : {}),
    ...(research ? { research_catalog_id: track.catalog_id, expected_source_canonical_id: review.canonical_id }
      : { target_provider: track.provider, target_catalog_id: track.catalog_id }),
  };
}

// A release already linked to the source is not a choice. The page shows it with the
// source, so the candidate numbers only count real choices.
function linkedToSource(review: ReviewItem, group: CandidateGroup) {
  return review.status === "pending" && group.tracks.some(track => alreadyLinked(review, track));
}

export function linkedCandidates(review: ReviewItem): CandidateGroup[] {
  return allCandidates(review).filter(group => linkedToSource(review, group));
}

export function groupCandidates(review: ReviewItem): CandidateGroup[] {
  return allCandidates(review).filter(group => !linkedToSource(review, group));
}

function allCandidates(review: ReviewItem): CandidateGroup[] {
  if (review.reason === "binding_conflict") return [];
  const groups: CandidateGroup[] = [];
  const linked = new Map<string, CandidateGroup>();
  let includedResearch = false;
  for (const original of review.candidates) {
    const research = isResearched(original, review.research) ? review.research : null;
    if (research && includedResearch) continue;
    if (research) includedResearch = true;
    const track = research?.candidate ?? original;
    const target = research ? standardSuggestion(research, review) : originalTarget(track, review);
    const releaseDisagreement = !!(research?.candidate && requiresAlias(original, review) !== requiresAlias(research.candidate, review));
    const id = track.canonical_id;
    const group = id == null ? undefined : linked.get(id);
    if (group) {
      group.tracks.push(track);
      if (releaseDisagreement) group.releaseDisagreement = true;
      if (research) {
        group.target = target;
        group.researched = true;
      }
      continue;
    }
    const next = { tracks: [track], target, researched: !!research, releaseDisagreement };
    groups.push(next);
    if (id != null) linked.set(id, next);
  }
  return groups;
}

function originalTarget(track: ReviewTrack, review: ReviewItem): Resolution | null {
  const research = review.research;
  if (track.manual_bind_available || invalidHealingChoice(review, track) || requiresAlias(track, review) ||
      track.comparison_reason || track.exclusion_blocked || track.merge_aliases?.length) return null;
  if (track.canonical_id && track.canonical_id === research?.candidate?.canonical_id &&
      research.comparison_reason) return null;
  if (track.individual_bind_only && (!review.choice_revision || track.canonical_id ||
      !track.catalog_id || !track.provider || track.provider !== review.target_provider)) return null;
  const target = mergeTarget(track);
  return target ? { ...target, expected_choice_revision: review.choice_revision } : null;
}

// Bulk approval always starts from the original rank. A matching annotation can
// pin that same choice to its owner, or suppress it if it is no longer available.
export function bulkMergeTarget(review: ReviewItem): Resolution | null {
  const top = review.candidates[0];
  if (review.reason === "binding_conflict" || !top ||
      requiresAlias(top, review) || top.exclusion_blocked || top.merge_aliases?.length) return null;
  if (review.candidates.some(track => (track.individual_bind_only || track.manual_bind_available) &&
      track.provider === top.provider && track.catalog_id === top.catalog_id)) return null;
  if (top.provider && top.catalog_id && isResearched(top, review.research)) {
    if (review.research?.candidate?.individual_bind_only) return null;
    const current = review.research && standardSuggestion(review.research, review);
    if (!current || current.target_canonical_id !== (top.canonical_id ?? null)) return null;
    return current;
  }
  return originalTarget(top, review);
}


export function linkTarget(review: ReviewItem, track: ReviewTrack): Resolution | null {
  const research = isResearched(track, review.research) ? review.research : null;
  const reason = track.comparison_reason || research?.candidate?.comparison_reason || research?.comparison_reason;
  if (track.owned_link_available === false || research?.candidate?.owned_link_available === false) return null;
  if (invalidHealingChoice(review, track) || (isCatalogHealing(review) && reason)) return null;
  if (review.source_track?.source_type === "local" || track.source_type === "local") return null;
  if (!review.canonical_id || review.reason === "binding_conflict" || track.canonical_id === review.canonical_id) return null;
  if (alreadyLinked(review, track)) {
    // Confirm only the exact primary and fill-in the server checked. No exclusion overrides.
    if (!track.link_fallback || !track.canonical_id || !track.catalog_id || !track.provider ||
        track.provider !== review.target_provider || !review.choice_revision ||
        track.link_exclusion_blocked || reason || isCatalogHealing(review)) return null;
    return {
      action: "link_alias", expected_choice_revision: review.choice_revision,
      target_canonical_id: track.canonical_id, target_provider: track.provider, target_catalog_id: track.catalog_id,
    };
  }
  if (track.manual_link_available && !track.link_exclusion_blocked) return null;
  const link: Resolution = {
    action: "link_alias", expected_choice_revision: review.choice_revision,
    ...(track.link_exclusion_blocked ? { override_exclusions: true } : {}),
  };
  if (track.canonical_id) {
    // Older responses only distinguished collisions from other comparison failures.
    const checked = track.owned_link_available ?? research?.candidate?.owned_link_available;
    if (checked !== true && reason && !track.merge_aliases?.length && !track.exclusion_blocked) return null;
    return { ...link, target_canonical_id: track.canonical_id };
  }
  if ((!requiresAlias(track, review) && !differentAlbum(track)) || !track.provider || !track.catalog_id || reason) return null;
  if (research) {
    return { ...link, research_catalog_id: track.catalog_id, expected_source_canonical_id: review.canonical_id };
  }
  return { ...link, target_provider: track.provider, target_catalog_id: track.catalog_id };
}

// Alias merges are deliberately outside the batch flow.
export function aliasMergeTarget(review: ReviewItem, track: ReviewTrack): Resolution | null {
  if (track.exclusion_blocked || !track.merge_aliases?.length) return null;
  return explicitMergeTarget(review, track);
}

export function explicitMergeTarget(
  review: ReviewItem, track: ReviewTrack, primary: PrimaryOverrides = {},
): Resolution | null {
  if (review.reason === "binding_conflict" || !track.canonical_id || !track.catalog_id || track.comparison_reason) return null;
  if (requiresAlias(track, review) || (!track.exclusion_blocked && !track.merge_aliases?.length)) return null;
  const researched = isResearched(track, review.research);
  if (!researched && review.research?.candidate?.canonical_id === track.canonical_id &&
      review.research.comparison_reason && !review.research.candidate.merge_aliases?.length &&
      !review.research.candidate.exclusion_blocked) return null;
  return {
    action: "merge", target_canonical_id: track.canonical_id,
    ...(track.exclusion_blocked ? { override_exclusions: true } : {}),
    ...(track.merge_aliases?.length ? { allow_aliases: true } : {}),
    ...(Object.keys(primary).length ? { primary_overrides: primary } : {}),
    expected_choice_revision: review.choice_revision,
    ...(researched ? { research_catalog_id: track.catalog_id, expected_source_canonical_id: review.canonical_id ?? undefined }
      : { target_provider: track.provider ?? undefined, target_catalog_id: track.catalog_id }),
  };
}

export function bindingChoice(review: ReviewItem, provider?: Provider): Resolution | null {
  if (review.reason !== "binding_conflict" || review.binding_conflict_reason) return null;
  const primaries = review.source_track.bindings?.filter(b => !b.is_alias) ?? [];
  if (provider && (primaries.length < 2 || !primaries.some(b => b.provider === provider))) return null;
  return {
    action: provider ? "split_provider" : "confirm_bindings",
    ...(provider ? { split_provider: provider } : {}),
    expected_choice_revision: review.choice_revision,
  };
}

function providersOverlap(review: ReviewItem, track: ReviewTrack): boolean {
  if (track.merge_aliases?.length) return true;
  const srcBindings = review.source_track?.bindings ?? [];
  const srcProviders = new Set<string>(
    srcBindings.length ? srcBindings.map(b => b.provider)
      : review.source_track?.provider ? [review.source_track.provider] : [],
  );
  if (!srcProviders.size) return false;
  if (track.canonical_id && track.bindings?.length) {
    return track.bindings.some(b => srcProviders.has(b.provider));
  }
  return !!track.provider && srcProviders.has(track.provider);
}

export function releaseCandidates(review: ReviewItem): ReviewTrack[] {
  const suggestion = review.research?.candidate;
  const tracks = suggestion
    ? [...review.candidates.filter(track => !isResearched(track, review.research)), suggestion]
    : review.candidates;
  const source = review.source_track?.source_type ?? "catalog";
  return tracks.filter(track => !requiresAlias(track, review) && source !== "local" &&
    (track.source_type ?? "catalog") === source && (!track.canonical_id || track.canonical_id !== review.canonical_id) &&
    (isCatalogHealing(review) ? !invalidHealingChoice(review, track) : !providersOverlap(review, track)));
}

export function reviewDecisionKind(review: ReviewItem): Exclude<ReviewDecision, "all"> {
  if (review.decision_kind) return review.decision_kind;
  if (review.reason === "binding_conflict" || ["confirm_bindings", "split_provider"].includes(review.resolution_action ?? "")) {
    return "binding_conflict";
  }
  if (review.resolution_action === "link_alias") return "link_group";
  if (["merge", "auto_heal", "slot_filled"].includes(review.resolution_action ?? "")) return "bind_release";
  return releaseCandidates(review).length ? "bind_release" : "link_group";
}

export function alreadyLinked(review: ReviewItem, track: ReviewTrack) {
  const group = review.recording_group ?? review.source_track?.recording_group;
  return !!group && group.group_id === track.recording_group?.group_id;
}

export function canSeparate(review: ReviewItem) {
  // Separate excludes every displayed choice in a single decision.
  return review.reason !== "binding_conflict" && !review.candidates.some(t => alreadyLinked(review, t)) &&
    !(review.research?.candidate && alreadyLinked(review, review.research.candidate));
}

function safeLink(review: ReviewItem, track: ReviewTrack): Resolution | null {
  if (track.link_exclusion_blocked || alreadyLinked(review, track) ||
      (track.comparison_reason && track.owned_link_available !== true)) return null;
  const research = review.research;
  if (research?.candidate && isResearched(track, research)) {
    const suggestion = research.candidate;
    if (((research.comparison_reason || suggestion.comparison_reason) && suggestion.owned_link_available !== true) ||
        suggestion.link_exclusion_blocked || suggestion.manual_link_available ||
        (requiresAlias(track, review) && !requiresAlias(suggestion, review)) ||
        alreadyLinked(review, suggestion) || (suggestion.canonical_id ?? null) !== (track.canonical_id ?? null)) return null;
  }
  return linkTarget(review, track);
}

export function bulkLinkTarget(review: ReviewItem): Resolution | null {
  const top = review.candidates[0];
  return top && requiresAlias(top, review) ? safeLink(review, top) : null;
}

const releaseId = (track: ReviewTrack) => (track as ReviewTrack & { album_id?: string | null }).album_id;
const literal = (value?: string | null) => (value ?? "").trim().toLowerCase().replace(/\s+/g, " ");

type AlbumMatch = { review: ReviewItem; track: ReviewTrack; target: Resolution | null; gap: number };

/** The one recording this review offers from a release, when its length and code agree with the source. */
function albumMatch(review: ReviewItem, provider: string, release: string): AlbumMatch | null {
  const groups = groupCandidates(review).filter(({ tracks }) =>
    tracks.some(track => track.provider === provider && releaseId(track) === release));
  if (groups.length !== 1 || groups[0].releaseDisagreement || groups[0].tracks.length !== 1) return null;
  const { target, tracks: [track] } = groups[0];
  const source = review.source_track;
  if (!source.duration_ms || !track.duration_ms || (source.isrc && track.isrc && source.isrc !== track.isrc)) return null;
  const gap = Math.abs(source.duration_ms - track.duration_ms);
  return gap <= 3000 ? { review, track, target, gap } : null;
}

export type AlbumDecision = { action: "merge" | "link_alias"; items: (Resolution & { review_id: string })[] };

/**
 * One answer for every open song of this source album that has a match on the same release.
 * Lengths that drift by more than a second mean another edition, so that album can only be linked.
 */
export function albumDecisions(rows: ReviewItem[], review: ReviewItem, track: ReviewTrack): AlbumDecision[] {
  const { provider } = track;
  const release = releaseId(track);
  const album = literal(review.source_track.album);
  if (!provider || !release || !album || !albumMatch(review, provider, release)) return [];
  const matches = rows.flatMap(row => {
    if (row.status !== "pending" || row.reason === "binding_conflict" || isCatalogHealing(row) ||
        row.target_provider !== review.target_provider || row.source_track.provider !== review.source_track.provider ||
        literal(row.source_track.album) !== album) return [];
    return albumMatch(row, provider, release) ?? [];
  });
  if (new Set(matches.map(m => m.track.catalog_id)).size !== matches.length) return [];
  const sameEdition = matches.every(m => m.gap <= 1000);
  const choices = {
    merge: (m: AlbumMatch) => sameEdition ? m.target : null,
    // The server treats an equal title as the same release. Linking it anyway needs the same recording code.
    link_alias: (m: AlbumMatch) => requiresAlias(m.track, m.review) ? safeLink(m.review, m.track)
      : m.track.isrc && m.track.isrc === m.review.source_track.isrc
        ? manualReleaseChoice(m.review, m.track, "link_alias") : null,
  };
  return (["merge", "link_alias"] as const).flatMap(action => {
    const items = matches.flatMap(m => {
      const choice = choices[action](m);
      return choice ? [{ ...choice, review_id: m.review.review_id }] : [];
    });
    return items.length > 1 && items.some(item => item.review_id === review.review_id) ? [{ action, items }] : [];
  });
}
