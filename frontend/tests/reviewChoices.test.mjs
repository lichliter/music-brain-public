import assert from "node:assert/strict";
import test from "node:test";
import { albumDecisions, canSeparate, tracklistCounts, manualReleaseChoice, mergeLabel, bulkLinkTarget, reviewDecisionKind, aliasMergeTarget, bindingChoice, bulkMergeTarget, explicitMergeTarget, groupCandidates, keepSeparate, linkedCandidates, linkTarget } from "../src/reviewChoices.ts";

const original = { provider: "apple", catalog_id: "123", canonical_id: null };
const proposed = { provider: "apple", catalog_id: "987", canonical_id: "owner" };
const resolution = {
  action: "merge", research_catalog_id: "987", target_canonical_id: "owner",
  expected_source_canonical_id: "source",
};
const research = { candidate: proposed, resolution, comparison_reason: null };

test("manual choices pin the displayed ranked or research recording, including its current owner", () => {
  for (const action of ["merge", "link_alias"]) {
    const flag = action === "merge" ? "manual_bind_available" : "manual_link_available";
    for (const canonical_id of [null, "owner"]) {
      const track = { ...proposed, canonical_id, [flag]: true };
      const row = { canonical_id: "source", target_provider: "apple", choice_revision: "shown", candidates: [original, track] };
      const expected = { action, manual_release_choice: true, expected_choice_revision: "shown",
        ...(canonical_id ? { target_canonical_id: canonical_id } : {}) };
      assert.deepEqual(manualReleaseChoice(row, track, action), {
        ...expected, target_provider: "apple", target_catalog_id: "987",
      });
      const annotation = { ...track };
      const researched = { ...row, research: { candidate: annotation, resolution: null } };
      assert.equal(manualReleaseChoice(researched, track, action), null);
      assert.deepEqual(manualReleaseChoice(researched, annotation, action), {
        ...expected, research_catalog_id: "987", expected_source_canonical_id: "source",
      });
      assert.equal(manualReleaseChoice(row, track, action === "merge" ? "link_alias" : "merge"), null);
      for (const patch of [{ choice_revision: "" }, { canonical_id: null }, { target_provider: "ytm" },
        { reason: "binding_conflict" }, { candidates: [] }]) {
        assert.equal(manualReleaseChoice({ ...row, ...patch }, track, action), null);
      }
      for (const patch of [{ [flag]: false }, { [flag]: "true" }, { catalog_id: "" }, { provider: null },
        { canonical_id: "source" }, { source_type: "local" }, { link_exclusion_blocked: true, exclusion_blocked: true }]) {
        const blocked = { ...track, ...patch };
        assert.equal(manualReleaseChoice({ ...row, candidates: [blocked] }, blocked, action), null);
      }
    }
  }
});

test("an extra individual choice leaves the other standard action available to bulk", () => {
  for (const bind of [true, false]) {
    const top = { ...original, distinct_album: bind, manual_bind_available: bind, manual_link_available: !bind };
    const row = { candidates: [top], canonical_id: "source", target_provider: "apple", choice_revision: "shown" };
    for (const item of [row, { ...row, research: { candidate: top, resolution: bind ? null :
      { ...resolution, research_catalog_id: top.catalog_id, target_canonical_id: null } } }]) {
      const standard = bind ? bulkLinkTarget(item) : bulkMergeTarget(item);
      assert.equal(standard.action, bind ? "link_alias" : "merge");
      assert.equal(standard.manual_release_choice, undefined);
      assert.equal(bind ? bulkMergeTarget(item) : bulkLinkTarget(item), null);
    }
  }
  const onlyManual = { ...proposed, manual_bind_available: true, manual_link_available: true };
  for (const distinct_album of [false, true]) {
    const track = { ...onlyManual, distinct_album };
    const row = { candidates: [track], canonical_id: "source", target_provider: "apple", choice_revision: "shown" };
    for (const item of [row, { ...row, research: { candidate: track, resolution } }]) {
      assert.equal(bulkMergeTarget(item), null);
      assert.equal(bulkLinkTarget(item), null);
    }
  }
});

test("outside suggestions and listening notes never become numbered or bulk choices", () => {
  const review = { candidates: [original], research, choice_revision: "displayed-set" };
  assert.deepEqual(groupCandidates(review)[0].tracks, [original]);
  assert.deepEqual(bulkMergeTarget(review), {
    action: "merge", target_provider: "apple", target_catalog_id: "123",
    expected_choice_revision: "displayed-set",
  });
  assert.equal(bulkMergeTarget({ candidates: [], research }), null);
  assert.equal(keepSeparate(review).expected_research_catalog_id, "987");
  assert.equal(keepSeparate(review).expected_choice_revision, "displayed-set");
  assert.equal(keepSeparate({ ...review, research: { candidate: null } }).expected_research_catalog_id, null);
});

test("numbered and bulk choices pin the original catalog recording as well as its owner", () => {
  const track = { ...original, canonical_id: "first-owner" };
  const review = { candidates: [track], research, choice_revision: "displayed-set" };
  const expected = {
    action: "merge", target_provider: "apple", target_catalog_id: "123",
    target_canonical_id: "first-owner", expected_choice_revision: "displayed-set",
  };
  assert.deepEqual(groupCandidates(review)[0].target, expected);
  assert.deepEqual(bulkMergeTarget(review), expected);
});

test("individual album binds require a pinned choice and never enter bulk approval", () => {
  const track = { provider: "ytm", catalog_id: "video", canonical_id: null, album_match: "same",
    individual_bind_only: true, cover_confirmed_release: false, requires_alias_link: false };
  const row = { canonical_id: "source", target_provider: "ytm", choice_revision: "shown",
    candidates: [track] };
  assert.equal(reviewDecisionKind(row), "bind_release");
  assert.equal(bulkMergeTarget(row), null);
  assert.equal(bulkLinkTarget(row), null);
  assert.deepEqual(groupCandidates(row)[0].target, {
    action: "merge", target_provider: "ytm", target_catalog_id: "video", expected_choice_revision: "shown",
  });
  assert.equal(groupCandidates({ ...row, choice_revision: undefined })[0].target, null);
  const choice = { ...resolution, research_catalog_id: "video", target_canonical_id: null };
  const annotated = { ...row, research: { candidate: track, resolution: choice } };
  assert.deepEqual(groupCandidates(annotated)[0].target, { ...choice, expected_choice_revision: "shown" });
  assert.equal(groupCandidates({ ...annotated, choice_revision: undefined })[0].target, null);
  for (const patch of [{ research_catalog_id: "different" }, { target_canonical_id: "owner" },
    { expected_source_canonical_id: "changed" }]) {
    assert.equal(groupCandidates({ ...row, research: { candidate: track, resolution: { ...choice, ...patch } } })[0].target, null);
  }
  const ordinary = { ...track, individual_bind_only: false };
  for (const item of [
    annotated,
    { ...row, candidates: [ordinary, track] },
    { ...annotated, candidates: [ordinary] },
    { ...row, research: { candidate: ordinary, resolution: choice } },
  ]) {
    assert.equal(bulkMergeTarget(item), null);
    assert.equal(bulkLinkTarget(item), null);
  }
  const other = { ...ordinary, catalog_id: "ordinary" };
  assert.equal(bulkMergeTarget({ ...annotated, candidates: [other, track] }).target_catalog_id, "ordinary");
});

test("the same researched recording is displayed once and pinned to its current owner", () => {
  const stale = { ...proposed, canonical_id: "former" };
  const review = { candidates: [stale, stale], research };
  const [group] = groupCandidates(review);
  assert.deepEqual(group.tracks, [proposed]);
  assert.deepEqual(group.target, resolution);
  assert.equal(group.researched, true);
  assert.equal(bulkMergeTarget(review), null);
  assert.deepEqual(bulkMergeTarget({ ...review, candidates: [proposed] }), resolution);
});

test("comparison-only owners offer no individual or bulk merge", () => {
  const sibling = { provider: "ytm", catalog_id: "video", canonical_id: "owner" };
  const blocked = { ...research, resolution: null, comparison_reason: "Spotify slot conflict." };
  for (const candidates of [[proposed], [sibling], [sibling, proposed]]) {
    const review = { candidates, research: blocked };
    assert.equal(groupCandidates(review)[0].target, null);
    assert.equal(bulkMergeTarget(review), null);
  }
});

test("alias merges require the explicit action and pin both the owner and displayed choice", () => {
  const candidate = { ...proposed, merge_aliases: [
    { provider: "ytm", catalog_id: "alias", primary_catalog_id: "primary" },
  ] };
  const review = { canonical_id: "source", candidates: [candidate], choice_revision: "revision" };
  assert.equal(bulkMergeTarget(review), null);
  assert.equal(groupCandidates(review)[0].target, null);
  assert.deepEqual(aliasMergeTarget(review, candidate), {
    action: "merge", allow_aliases: true, target_canonical_id: "owner",
    target_provider: "apple", target_catalog_id: "987", expected_choice_revision: "revision",
  });
  const annotated = { ...review, research: { candidate, resolution: null, comparison_reason: "collision" } };
  assert.equal(bulkMergeTarget(annotated), null);
  assert.equal(groupCandidates(annotated)[0].target, null);
  assert.deepEqual(aliasMergeTarget(annotated, candidate), {
    action: "merge", allow_aliases: true, target_canonical_id: "owner", research_catalog_id: "987",
    expected_choice_revision: "revision", expected_source_canonical_id: "source",
  });
  for (const row of [review, annotated]) {
    assert.deepEqual(linkTarget(row, candidate), {
      action: "link_alias", target_canonical_id: "owner", expected_choice_revision: "revision",
    });
  }
});

test("an inactive Apple source disables owned links for ranked and researched uploads", () => {
  const video = { provider: "ytm", catalog_id: "video", canonical_id: "other",
    source_type: "upload", requires_alias_link: true };
  const reason = "An inactive Apple Music upload cannot be used for this choice.";
  const blocked = { ...video, comparison_reason: reason };
  const item = { canonical_id: "source", source_track: { provider: "apple" },
    candidates: [blocked], choice_revision: "rev" };
  for (const review of [
    item,
    { ...item, research: { candidate: blocked, resolution: null, comparison_reason: reason } },
    { ...item, candidates: [video], research: { candidate: video, resolution: null, comparison_reason: reason } },
  ]) {
    const track = groupCandidates(review)[0].tracks[0];
    assert.equal(linkTarget(review, track), null);
    assert.equal(bulkLinkTarget(review), null);
  }
  const active = { ...item, candidates: [video], research: { candidate: video, resolution: null } };
  assert.equal(linkTarget(active, video).target_canonical_id, "other");
});

test("an owned Link follows its own preview even when Bind alone is blocked", () => {
  for (const reason of ["A protected Apple Music slot.", "Different upload releases must be linked as aliases."]) {
    const track = { ...proposed, owned_link_available: true, comparison_reason: reason };
    const row = { canonical_id: "source", choice_revision: "revision", candidates: [track] };
    const annotation = { ...track, comparison_reason: undefined };
    for (const review of [row, { ...row, research: { candidate: annotation, resolution: null, comparison_reason: reason } }]) {
      const displayed = groupCandidates(review)[0].tracks[0];
      assert.deepEqual(linkTarget(review, displayed), {
        action: "link_alias", target_canonical_id: "owner", expected_choice_revision: "revision",
      });
      assert.equal(bulkMergeTarget(review), null);
      assert.equal(bulkLinkTarget(review), null);
    }
  }
});

test("an unavailable owned Link stays disabled even without a Bind error", () => {
  for (const change of [{}, { requires_alias_link: true }, { merge_aliases: [{}] }, { exclusion_blocked: true }]) {
    const track = { ...proposed, ...change, owned_link_available: false };
    const row = { canonical_id: "source", choice_revision: "revision", candidates: [track] };
    for (const review of [row, { ...row, research: { candidate: track, resolution: null } }]) {
      const displayed = groupCandidates(review)[0].tracks[0];
      assert.equal(linkTarget(review, displayed), null);
      assert.equal(bulkLinkTarget(review), null);
    }
  }
  const ranked = { ...proposed, requires_alias_link: true, owned_link_available: true };
  const row = { canonical_id: "source", choice_revision: "revision", candidates: [ranked],
    research: { candidate: { ...ranked, owned_link_available: false }, resolution: null } };
  assert.equal(bulkLinkTarget(row), null);
});

test("only verified Link-only choices can keep a bulk Link through a Bind error", () => {
  const reason = "A protected Apple Music slot.";
  const track = { ...proposed, requires_alias_link: true, owned_link_available: true, comparison_reason: reason };
  const row = { canonical_id: "source", choice_revision: "revision", candidates: [track] };
  for (const review of [row, { ...row, research: { candidate: track, resolution: null, comparison_reason: reason } }]) {
    assert.deepEqual(bulkLinkTarget(review), {
      action: "link_alias", target_canonical_id: "owner", expected_choice_revision: "revision",
    });
  }
  for (const patch of [{ owned_link_available: undefined }, { link_exclusion_blocked: true },
    { owned_link_available: false, manual_link_available: true }]) {
    const item = { ...row, candidates: [{ ...track, ...patch }] };
    assert.equal(bulkLinkTarget(item), null);
    assert.equal(manualReleaseChoice(item, item.candidates[0], "link_alias"), null);
  }
});

test("excluded recordings require explicit approval even when research matches the original", () => {
  const candidate = { ...proposed, exclusion_blocked: true };
  const review = { canonical_id: "source", candidates: [candidate], choice_revision: "revision" };
  assert.equal(groupCandidates(review)[0].target, null);
  assert.equal(bulkMergeTarget(review), null);
  assert.equal(aliasMergeTarget(review, candidate), null);
  assert.deepEqual(explicitMergeTarget(review, candidate), {
    action: "merge", target_canonical_id: "owner", target_provider: "apple", target_catalog_id: "987",
    override_exclusions: true, expected_choice_revision: "revision",
  });
  const annotated = { ...review, research: { candidate, resolution, comparison_reason: "Keep separate" } };
  assert.equal(bulkMergeTarget(annotated), null);
  assert.equal(groupCandidates(annotated)[0].target, null);
  assert.deepEqual(explicitMergeTarget(annotated, candidate), {
    ...resolution, override_exclusions: true, expected_choice_revision: "revision",
  });
  assert.deepEqual(linkTarget(annotated, { ...candidate, link_exclusion_blocked: true }), {
    action: "link_alias", target_canonical_id: "owner", expected_choice_revision: "revision",
    override_exclusions: true,
  });
  assert.equal(explicitMergeTarget(review, { ...candidate, comparison_reason: "Protected" }), null);
  assert.equal(keepSeparate(review).override_exclusions, undefined);
});

test("primary selection can combine an exclusion override with multiple alias collisions", () => {
  const candidate = { ...proposed, exclusion_blocked: true, merge_aliases: [
    { provider: "apple", catalog_id: "123", primary_catalog_id: "987" },
    { provider: "ytm", catalog_id: "copy", primary_catalog_id: "kept" },
  ] };
  const review = { candidates: [candidate], choice_revision: "revision" };
  assert.equal(groupCandidates(review)[0].target, null);
  assert.equal(bulkMergeTarget(review), null);
  const primary = { apple: "123", ytm: "kept" };
  assert.deepEqual(explicitMergeTarget(review, candidate, primary), {
    action: "merge", allow_aliases: true, override_exclusions: true, primary_overrides: primary,
    target_canonical_id: "owner", target_provider: "apple", target_catalog_id: "987",
    expected_choice_revision: "revision",
  });
});

test("binding conflicts allow splitting only an active primary with another primary remaining", () => {
  const bindings = [{ provider: "apple" }, { provider: "apple", is_alias: true }];
  const review = { reason: "binding_conflict", source_track: { bindings }, choice_revision: "revision",
    candidates: [proposed], research };
  assert.equal(bulkMergeTarget(review), null);
  assert.deepEqual(groupCandidates(review), []);
  assert.equal(bindingChoice(review, "apple"), null);
  bindings.push({ provider: "spotify" });
  assert.equal(bindingChoice(review, "ytm"), null);
  assert.deepEqual(bindingChoice(review), { action: "confirm_bindings", expected_choice_revision: "revision" });
  assert.deepEqual(bindingChoice(review, "apple"), {
    action: "split_provider", split_provider: "apple", expected_choice_revision: "revision",
  });
  assert.equal(bindingChoice({ ...review, reason: "duplicate_recording" }), null);
  const held = { ...review, binding_conflict_reason: "A checked local correction is required." };
  assert.equal(bindingChoice(held), null);
  assert.equal(bindingChoice(held, "apple"), null);
});

test("a suggestion cannot smuggle explicit actions into a bulk merge", () => {
  for (const exception of [{ override_exclusions: true }, { allow_aliases: true }, { action: "split_provider" },
    { manual_release_choice: true }]) {
    const review = { candidates: [proposed], research: { ...research, resolution: { ...resolution, ...exception } } };
    assert.equal(groupCandidates(review)[0].target, null);
    assert.equal(bulkMergeTarget(review), null);
  }
});

for (const flags of [{ distinct_album: true }, { requires_alias_link: true, distinct_album: false }]) {
  test(`alias-only selections suppress ranked and researched merges ${JSON.stringify(flags)}`, () => {
    for (const canonical_id of [null, "owner"]) {
      const candidate = { ...original, canonical_id, ...flags, link_exclusion_blocked: true };
      const item = { canonical_id: "source", choice_revision: "rev", candidates: [candidate] };
      const base = { action: "link_alias", expected_choice_revision: "rev", override_exclusions: true };
      const annotated = { ...item, research: { candidate, resolution: { ...resolution, target_canonical_id: canonical_id } } };
      for (const review of [item, annotated]) {
        assert.equal(groupCandidates(review)[0].target, null);
        assert.equal(bulkMergeTarget(review), null);
        assert.equal(explicitMergeTarget(review, { ...candidate, exclusion_blocked: true }), null);
        assert.equal(explicitMergeTarget(review, { ...candidate, merge_aliases: [{}] }), null);
        if (canonical_id) {
          assert.deepEqual(linkTarget(review, candidate), { ...base, target_canonical_id: canonical_id });
        } else {
          assert.deepEqual(linkTarget(review, candidate), review.research
            ? { ...base, research_catalog_id: "123", expected_source_canonical_id: "source" }
            : { ...base, target_provider: "apple", target_catalog_id: "123" });
          assert.equal(linkTarget(review, { ...candidate, comparison_reason: "Protected slot" }), null);
        }
      }
    }
  });
}

test("remote links respect research conflicts and leave same-album bindings alone", () => {
  const candidate = { ...original, distinct_album: true };
  const review = { canonical_id: "source", research: { candidate, comparison_reason: "Blocked" } };
  assert.equal(linkTarget(review, candidate), null);
  assert.equal(linkTarget({ canonical_id: "source" }, original), null);
});

test("decision fallback checks every choice and respects historical actions", () => {
  const row = { canonical_id: "source", candidates: [{ ...original, distinct_album: true }] };
  assert.equal(reviewDecisionKind(row), "link_group");
  assert.equal(reviewDecisionKind({ ...row, research }), "bind_release");
  assert.equal(reviewDecisionKind({ ...row, candidates: [...row.candidates, proposed] }), "bind_release");
  assert.equal(reviewDecisionKind({ ...row, reason: "binding_conflict" }), "binding_conflict");
  assert.equal(reviewDecisionKind({ ...row, resolution_action: "slot_filled" }), "bind_release");
  assert.equal(reviewDecisionKind({ ...row, decision_kind: "binding_conflict" }), "binding_conflict");
});

test("a bulk link pins the displayed target and rejects unsafe choices", () => {
  const top = { ...proposed, requires_alias_link: true };
  const row = { canonical_id: "source", candidates: [top, original], choice_revision: "rev",
    recording_group: { group_id: "g" } };
  const expected = { action: "link_alias", target_canonical_id: "owner", expected_choice_revision: "rev" };
  assert.deepEqual(bulkLinkTarget(row), expected);
  assert.deepEqual(groupCandidates(row).map(group => group.target?.action), [undefined, "merge"]);
  assert.equal(bulkLinkTarget({ ...row, candidates: [proposed, top] }), null);
  for (const patch of [
    { reason: "binding_conflict" }, { candidates: [] },
    { candidates: [{ ...top, link_exclusion_blocked: true }] },
    { candidates: [{ ...top, recording_group: row.recording_group }] },
    { research: { candidate: top, comparison_reason: "Unavailable" } },
  ]) {
    assert.equal(bulkLinkTarget({ ...row, ...patch }), null);
  }
  assert.equal(bulkLinkTarget({ ...row, research: { candidate: { ...top, canonical_id: "other" } } }), null);
  const remote = { ...original, distinct_album: true };
  assert.deepEqual(bulkLinkTarget({ ...row, candidates: [remote], research: { candidate: remote } }), {
    action: "link_alias", research_catalog_id: "123", expected_source_canonical_id: "source",
    expected_choice_revision: "rev",
  });
  // The original and matching research disagree on release classification.
  const disagree = {
    canonical_id: "source",
    candidates: [original],
    research: { candidate: remote, resolution: null },
    choice_revision: "rev",
  };
  assert.equal(bulkLinkTarget(disagree), null);
  assert.equal(reviewDecisionKind(disagree), "link_group");
  // Same-album overlapping-provider canonicals classify as link_group in fallback too.
  assert.equal(reviewDecisionKind({
    canonical_id: "source",
    source_track: { provider: "spotify", bindings: [{ provider: "spotify", catalog_id: "s1", is_alias: false }] },
    candidates: [{
      ...proposed,
      bindings: [
        { provider: "apple", catalog_id: "a1", is_alias: false },
        { provider: "spotify", catalog_id: "s2", is_alias: false },
      ],
    }],
  }), "link_group");
});

test("matching covers unlock release actions while preserving explicit links", () => {
  for (const canonical_id of [null, "owner"]) {
    const candidate = { ...proposed, canonical_id, album_match: "different", distinct_album: true,
      artwork_match: "same", cover_confirmed_release: true };
    const item = { canonical_id: "source", source_track: { provider: "spotify" },
      candidates: [candidate], choice_revision: "warm" };
    for (const annotated of [false, true]) {
      const row = annotated ? { ...item, research: { candidate,
        resolution: { ...resolution, target_canonical_id: canonical_id } } } : item;
      assert.equal(reviewDecisionKind(row), "bind_release");
      assert.equal(groupCandidates(row)[0].target.action, "merge");
      assert.equal(bulkMergeTarget(row).expected_choice_revision, "warm");
      assert.equal(bulkLinkTarget(row), null);
      assert.equal(linkTarget(row, candidate).action, "link_alias");
      for (const patch of [
        { cover_confirmed_release: false }, { source_type: "upload" }, { source_type: "local" },
        canonical_id ? { bindings: [{ provider: "spotify" }] } : { provider: "spotify" },
      ]) {
        const blocked = { ...candidate, ...patch };
        const review = { ...row, candidates: [blocked],
          research: annotated ? { ...row.research, candidate: blocked } : null };
        assert.equal(reviewDecisionKind(review), "link_group");
        assert.equal(bulkMergeTarget(review), null);
        assert.equal(groupCandidates(review)[0].target, null);
      }
    }
  }
});

for (const reason of ["catalog_relink", "catalog_replacement"]) {
  test(reason + " replaces only unowned eligible IDs and pins research", () => {
    const review = { reason, canonical_id: "source", source_provider: "apple", target_provider: "apple",
      source_track: { provider: "apple" }, candidates: [original], choice_revision: "rev" };
    const target = bulkMergeTarget(review);
    assert.equal(mergeLabel(review), "Replace on release");
    assert.deepEqual(groupCandidates(review)[0].target, target);
    assert.equal(reviewDecisionKind(review), "bind_release");
    const sameCover = { ...original, album_match: "different", cover_confirmed_release: true };
    assert.ok(bulkMergeTarget({ ...review, candidates: [sameCover] }));
    for (const choice of [proposed, { ...original, album_match: "different", requires_alias_link: true }]) {
      const other = { ...review, candidates: [choice] };
      assert.equal(reviewDecisionKind(other), "link_group");
      assert.equal(bulkMergeTarget(other), null);
      assert.equal(bulkLinkTarget(other).action, "link_alias");
    }
    const pinned = { ...review, research: { candidate: original,
      resolution: { ...resolution, research_catalog_id: "123", target_canonical_id: null } } };
    assert.equal(bulkMergeTarget(pinned).research_catalog_id, "123");
    pinned.research.resolution.research_catalog_id = "stale";
    assert.equal(groupCandidates(pinned)[0].target, null);
    assert.equal(bulkMergeTarget(pinned), null);
    for (const change of [{ provider: "ytm" }, { source_type: "upload" }, { comparison_reason: "Blocked" }]) {
      assert.equal(groupCandidates({ ...review, candidates: [{ ...original, ...change }] })[0].target, null);
    }
  });
}

test("a tracklist mismatch vetoes cover-based binding and bulk merges", () => {
  const track = { ...original, artwork_match: "same", cover_confirmed_release: true,
    tracklist_verdict: "different", source_track_count: 6, candidate_track_count: 8 };
  const review = { candidates: [track], canonical_id: "source" };
  assert.equal(tracklistCounts(track), "8 tracks vs 6 on source");
  assert.equal(tracklistCounts({ ...track, candidate_track_count: 6 }), "6 tracks each");
  assert.equal(tracklistCounts({ ...track, tracklist_verdict: "unknown" }), "8 tracks vs 6 on source");
  assert.equal(tracklistCounts({ tracklist_verdict: "same" }), null);
  assert.equal(tracklistCounts({ source_track_count: 1 }), "1 track on source");
  assert.equal(tracklistCounts({ candidate_track_count: 12 }), "12 tracks");
  assert.equal(reviewDecisionKind(review), "link_group");
  assert.equal(groupCandidates(review)[0].target, null);
  assert.equal(bulkMergeTarget(review), null);
  assert.equal(linkTarget(review, track).action, "link_alias");
  const confirmed = { ...track, album_match: "different", tracklist_verdict: "same", candidate_track_count: 6 };
  assert.equal(tracklistCounts(confirmed), "6 tracks each");
  assert.equal(reviewDecisionKind({ ...review, candidates: [confirmed] }), "bind_release");
  assert.equal(bulkMergeTarget({ ...review, candidates: [{ ...confirmed, requires_alias_link: true }] }), null);
});

test("a copy that is already linked leaves the candidate list and its numbers", () => {
  const recording_group = { group_id: "group" };
  const own = { ...proposed, recording_group, source_type: "upload" };
  const review = { status: "pending", canonical_id: "source", target_provider: "apple", recording_group,
    choice_revision: "shown", candidates: [own, original], reason: "multiple_candidates" };
  assert.deepEqual(linkedCandidates(review).map(g => g.tracks), [[own]]);
  assert.deepEqual(groupCandidates(review).map(g => g.tracks), [[original]]);
  assert.equal(groupCandidates(review)[0].target.target_catalog_id, original.catalog_id);
  // Bulk approval still starts from the original first rank, so this review stays out of it.
  assert.equal(bulkMergeTarget(review), null);
  assert.equal(bulkLinkTarget(review), null);
  // A finished review keeps showing the release that was chosen.
  assert.equal(linkedCandidates({ ...review, status: "resolved" }).length, 0);
  assert.equal(groupCandidates({ ...review, status: "resolved" }).length, 2);
});

test("one answer covers every open song matched to the same release", () => {
  const row = (n, change = {}, pick = {}) => ({
    review_id: "r" + n, status: "pending", canonical_id: "s" + n, target_provider: "apple", choice_revision: "v" + n,
    reason: "multiple_candidates", source_track: { provider: "spotify", album: "Seabird  Suite", duration_ms: 60000 * n, isrc: "I" + n },
    candidates: [
      { provider: "apple", catalog_id: "x" + n, album_id: "other", canonical_id: null, duration_ms: 60000 * n, distinct_album: true, requires_alias_link: true },
      { provider: "apple", catalog_id: "c" + n, album_id: "album", canonical_id: null, duration_ms: 60000 * n + 900, isrc: "I" + n, manual_link_available: true, ...pick },
    ], ...change,
  });
  const rows = [row(1), row(2), row(3)];
  const decide = (all, choice = 1) => Object.fromEntries(albumDecisions(all, all[0], all[0].candidates[choice]).map(d => [d.action, d.items]));
  const ids = items => items?.map(i => i.review_id);
  const same = decide(rows);
  assert.deepEqual(same.merge, [1, 2, 3].map(n => ({ action: "merge", target_provider: "apple",
    target_catalog_id: "c" + n, expected_choice_revision: "v" + n, review_id: "r" + n })));
  assert.deepEqual(same.link_alias.map(i => [i.manual_release_choice, i.target_catalog_id]), [[true, "c1"], [true, "c2"], [true, "c3"]]);
  // Another album can only be linked. So can one whose lengths drift, even with the same title.
  assert.deepEqual(Object.keys(decide(rows, 0)), ["link_alias"]);
  const drift = decide([row(1), row(2), row(3, {}, { duration_ms: 181450 })]);
  assert.equal(drift.merge, undefined);
  assert.deepEqual(ids(drift.link_alias), ["r1", "r2", "r3"]);
  // Linking a same-title album is an exception, so it needs the same recording code on both sides.
  assert.deepEqual(ids(decide([row(1), row(2), row(3, {}, { isrc: null })]).link_alias), ["r1", "r2"]);
  // A song that disagrees, was answered, or cannot take this action stays a question of its own.
  for (const odd of [row(3, {}, { duration_ms: 190000 }), row(3, {}, { isrc: "ZZ" }), row(3, {}, { duration_ms: null }), row(3, {}, { album_id: "third" }),
    row(3, { status: "resolved" }), row(3, { target_provider: "ytm" }), row(3, { source_track: { ...row(3).source_track, album: "Bay Lights" } }),
    row(3, {}, { comparison_reason: "Slot in use", manual_link_available: false })]) {
    const mixed = decide([row(1), row(2), odd]);
    assert.deepEqual(ids(mixed.merge), ["r1", "r2"]);
    assert.deepEqual(ids(mixed.link_alias), ["r1", "r2"]);
  }
  // Two takes on the same release, or two songs for one target, are never decided together.
  const takes = row(3); takes.candidates.push({ ...takes.candidates[1], catalog_id: "c4" });
  assert.deepEqual(ids(decide([row(1), row(2), takes]).merge), ["r1", "r2"]);
  for (const all of [[row(1), row(1, { review_id: "again" })], [row(1)], [row(1, {}, { album_id: null }), row(2, {}, { album_id: null })], [takes, row(1), row(2)]]) {
    assert.deepEqual(decide(all), {});
  }
});

test("linked lookup confirmations are explicit and pin the displayed fill-in", () => {
  const recording_group = { group_id: "group" };
  const track = { ...proposed, recording_group, requires_alias_link: true, link_fallback: "confirm" };
  const review = { canonical_id: "source", target_provider: "apple", recording_group, choice_revision: "shown",
    candidates: [track, original], reason: "multiple_candidates" };
  for (const link_fallback of ["confirm", "set"]) {
    assert.deepEqual(linkTarget(review, { ...track, link_fallback }), {
      action: "link_alias", target_canonical_id: "owner", target_provider: "apple",
      target_catalog_id: "987", expected_choice_revision: "shown",
    });
  }
  for (const changes of [{ link_fallback: undefined }, { link_exclusion_blocked: true },
    { comparison_reason: "Protected" }, { provider: "spotify" }, { catalog_id: null }]) {
    assert.equal(linkTarget(review, { ...track, ...changes }), null);
  }
  assert.equal(bulkLinkTarget(review), null);
  assert.equal(bulkMergeTarget(review), null);
  assert.equal(canSeparate(review), false);
  assert.equal(canSeparate({ ...review, candidates: [original] }), true);
  const annotated = { ...review, candidates: [original], research: { ...research, candidate: track } };
  assert.equal(canSeparate(annotated), false);
  assert.equal(linkTarget({ ...annotated, research: { candidate: track, comparison_reason: "Blocked" } }, track), null);
});
