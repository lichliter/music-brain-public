import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

// browser.newPage creates a fresh context for every test.
let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
});
after(() => browser?.close());

const origin = "http://music.test";
const audioURL = "https://audio-ssl.itunes.apple.com/sample.m4a";
const apple = {
  title: "North", artist: "Artist", provider: "apple", catalog_id: "123",
  provider_url: "https://music.apple.com/us/song/123",
};
const spotify = {
  ...apple, title: "North (Live)", provider: "spotify", catalog_id: "abc123",
  provider_url: "https://open.spotify.com/track/abc123",
};
const youtube = {
  ...apple, title: "North (Mix)", provider: "ytm", catalog_id: "vid_1-A",
  provider_url: "https://music.youtube.com/watch?v=vid_1-A",
};
const review = {
  review_id: "r1", status: "pending", affected_playlists: [], confidence_tier: "medium",
  reason: "multiple_candidates", source_track: apple, candidates: [spotify, youtube],
  research: { note: "Compare", sources: [], candidate: { ...apple, title: "South", catalog_id: "789" } },
};
const clip = { provider: "apple", catalog_id: "123", available: true, preview_url: audioURL, reason: null };
const noClip = {
  provider: "apple", catalog_id: "789", available: false, preview_url: null,
  reason: "No 30s preview available for this track.",
};
const spotifySrc = "https://open.spotify.com/embed/track/abc123?utm_source=generator";
const youtubeSrc = "https://www.youtube.com/embed/vid_1-A?playsinline=1&rel=0";

// One second of silent mono PCM, so Chromium exercises its real media controls offline.
const silence = Buffer.alloc(44 + 8000);
silence.write("RIFF");
silence.writeUInt32LE(silence.length - 8, 4);
silence.write("WAVEfmt ", 8);
silence.writeUInt32LE(16, 16);
silence.writeUInt16LE(1, 20);
silence.writeUInt16LE(1, 22);
silence.writeUInt32LE(8000, 24);
silence.writeUInt32LE(8000, 28);
silence.writeUInt16LE(1, 32);
silence.writeUInt16LE(8, 34);
silence.write("data", 36);
silence.writeUInt32LE(8000, 40);
silence.fill(128, 44);

async function openApp(t, { width = 1280, routeName = "review", rows = [review] } = {}) {
  const page = await browser.newPage({ viewport: { width, height: 800 }, reducedMotion: "reduce" });
  const errors = [];
  const requests = [];
  const actions = [];
  page.setDefaultTimeout(6000);
  t.after(async () => {
    await page.context().close();
    assert.deepEqual(errors, []);
  });
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (url.origin === origin && request.method() === "GET") {
      if (path === "/" || path.startsWith("/assets/") || path === "/mark.svg") {
        const name = path === "/" ? "index.html" : path.slice(1);
        return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
      }
      if (path === "/api/status") return route.fulfill({ json: {
        read_only_mode: true, recent_sync_runs: [], provider_accounts: [],
        counts: { tracks: 1, likes: 1, playlists: 0, pending_reviews: rows.length },
      } });
      if (path === "/api/likes/holds") return route.fulfill({ json: {
        total: 0, warnings: [], songs: [], counts: { songs: 0 },
      } });
      if (path === "/api/clean-ups") return route.fulfill({ json: { cards: [] } });
      if (path === "/api/reviews") {
        const decision = url.searchParams.get("decision");
        const visible = rows.filter(row => decision === "all" || row.decision_kind === decision);
        const counts = { bind_release: 0, link_group: 0, binding_conflict: 0 };
        for (const row of rows) counts[row.decision_kind ?? "bind_release"]++;
        return route.fulfill({ json: {
          reviews: visible.map(row => ({ ...row, status: url.searchParams.get("status") })),
          total: visible.length, counts_by_decision: counts, counts_by_confidence: { medium: visible.length },
        } });
      }
      if (path === "/api/audit/tracks") return route.fulfill({ json: {
        total: 1, limit: 50, offset: 0, tracks: [{ ...apple, canonical_id: "1",
          providers: [apple, spotify, youtube].map(item => ({ ...item, match_tier: "isrc" })) }],
      } });
      if (path === "/api/preview/apple/123" || path === "/api/preview/apple/789") {
        requests.push(path);
        return route.fulfill({ json: path.endsWith("/123") ? clip : noClip });
      }
    }
    if (url.origin === origin && path === "/api/reviews/batch-resolve") {
      return route.fulfill({ json: { succeeded: request.postDataJSON().items, failed: [] } });
    }
    if (url.origin === origin && request.method() === "POST" && path === "/api/reviews/r1/resolve") {
      actions.push(request.postDataJSON().action);
      return route.fulfill({ json: {} });
    }
    if ([spotifySrc, spotifySrc + "&theme=0", youtubeSrc].includes(url.href)) {
      return route.fulfill({ contentType: "text/html", body: "<title>Mock embed</title>" });
    }
    if (url.href === audioURL) return route.fulfill({ contentType: "audio/wav", body: silence });
    errors.push(request.method() + " " + url.href);
    return route.abort();
  });
  await page.goto(origin + "/#" + routeName);
  return { page, requests, actions };
}

const button = (scope, name) => scope.getByRole("button", { name, exact: true });
// The types of cards are a dropdown in the filters. The last ones lead to a page of their own.
async function chooseType(page, name) {
  await page.getByRole("button", { name: /^Filters/ }).click();
  await page.getByRole("combobox", { name: "Type" }).click();
  await page.getByRole("option", { name, exact: true }).click();
  if (/^(All|Bind|Link|Bound)/.test(name)) await button(page, "Done").click();
}
const allReviews = page => page.getByRole("link", { name: "All reviews", exact: true }).click();
const candidateGroup = (scope, label = "Candidate 1") => scope.getByRole("group", { name: label, exact: true });
const origins = scope => scope.locator(".rt-Badge").filter({ hasText: /^(Upload|Catalog|Local)/ }).allTextContents();
const preview = (scope, name) => button(scope, "Preview " + name).click();
const hide = (scope, name) => button(scope, "Hide preview of " + name).click();
const appleName = "North on Apple Music";
const spotifyName = "North (Live) on Spotify";
const youtubeName = "North (Mix) on YouTube Music";

test("Review previews load on demand, reuse Apple clips and switch between themed embeds", async t => {
  const { page, requests } = await openApp(t);
  const frame = page.locator("iframe");
  const audio = page.locator("audio");
  await button(page, "Preview " + appleName).waitFor();
  assert.equal(await page.locator("iframe, audio").count(), 0);
  assert.deepEqual(requests, []);
  await preview(page, appleName);
  await audio.waitFor();
  assert.deepEqual(requests, ["/api/preview/apple/123"]);
  assert.equal(await audio.getAttribute("src"), audioURL);
  assert.equal(await audio.getAttribute("preload"), "auto");
  assert.equal(await audio.evaluate(node => node.controls), true);
  assert.equal(await button(page, "Hide preview of " + appleName).getAttribute("aria-expanded"), "true");

  await preview(page, spotifyName);
  assert.equal(await audio.count(), 0);
  assert.equal(await frame.getAttribute("src"), spotifySrc + "&theme=0");
  assert.equal(await frame.getAttribute("height"), "80");
  assert.equal(await frame.getAttribute("referrerpolicy"), "strict-origin-when-cross-origin");
  await button(page, "Switch to light mode").click();
  assert.equal(await frame.getAttribute("src"), spotifySrc);

  await preview(page, youtubeName);
  assert.equal(await frame.count(), 1);
  assert.equal(await frame.getAttribute("src"), youtubeSrc);
  assert.equal(await frame.getAttribute("height"), "200");
  assert.equal(await frame.getAttribute("referrerpolicy"), "strict-origin-when-cross-origin");
  assert.equal(await frame.evaluate(element => element.allowFullscreen), true);

  await preview(page, appleName);
  await audio.waitFor();
  assert.equal(await frame.count(), 0);
  assert.equal(requests.length, 1);
  await preview(page, "South on Apple Music");
  await page.getByText(/No 30s preview available/).waitFor();
  assert.equal(await audio.count(), 0);
  await hide(page, "South on Apple Music");
  assert.equal(await page.locator(".track-preview").count(), 0);
});

test("unsafe IDs and URLs cannot load media, and a failed preview can be retried", async t => {
  const candidates = [
    { ...apple, catalog_id: "i.123" }, { ...spotify, catalog_id: "x/y" },
    { ...youtube, catalog_id: "?v=12" }, { ...apple, provider: "other" },
  ];
  const { page } = await openApp(t, { rows: [{ ...review, research: null, candidates }] });
  await button(page, "Preview " + appleName).waitFor();
  assert.equal(await page.locator(".preview-toggle").count(), 1);
  await page.route("**/api/preview/apple/123", route => route.fulfill({
    json: { ...clip, preview_url: "https://audio-ssl.itunes.apple.com.evil.test/file" },
  }), { times: 1 });
  await preview(page, appleName);
  await page.getByText(/temporarily unavailable/).waitFor();
  assert.equal(await page.locator("audio").count(), 0);
  await hide(page, appleName);
  await preview(page, appleName);
  await page.locator("audio").dispatchEvent("error");
  await page.getByText(/couldn’t play.*Open in Apple Music/).waitFor();
  assert.equal(await page.locator("audio").count(), 0);
});

test("one preview across reviews, reset on status, search and resolution", async t => {
  const { page, actions } = await openApp(t, { rows: [review, { ...review, review_id: "r2" }] });
  const first = page.locator('[data-review-id="r1"]');
  const second = page.locator('[data-review-id="r2"]');
  await preview(first, appleName);
  await preview(second, appleName);
  await second.locator("audio").waitFor();
  assert.equal(await page.locator("audio").count(), 1);
  await page.getByRole("button", { name: /^Resolved/ }).click();
  await first.getByText("Undo").waitFor();
  assert.equal(await page.locator("audio").count(), 0);
  await page.getByRole("button", { name: /^Pending/ }).click();
  await preview(first, spotifyName);
  await page.getByLabel("Search reviews").fill("North");
  await page.locator("iframe").waitFor({ state: "detached" });
  await preview(first, spotifyName);
  // Keys decide nothing. The next card takes over once one is answered.
  await first.focus();
  for (const key of ["1", "s", "j", "o"]) await page.keyboard.press(key);
  await button(first, "Skip").click();
  await page.locator("iframe").waitFor({ state: "detached" });
  await second.evaluate(el => new Promise(done => {
    const check = () => el === document.activeElement ? done() : requestAnimationFrame(check);
    check();
  }));
  assert.deepEqual(actions, ["skip"]);
});

test("all three review players fit at 320px", async t => {
  const { page } = await openApp(t, { width: 320 });
  for (const name of [appleName, spotifyName, youtubeName]) {
    await preview(page, name);
    const player = page.locator("audio, iframe");
    await player.waitFor();
    assert.equal(await page.evaluate(() => document.body.scrollWidth), 320);
    const box = await player.boundingBox();
    assert.ok(box.x >= 0 && box.x + box.width <= 320 && box.width >= 200);
    if (name === youtubeName) assert.ok(box.height >= 200);
  }
});

test("mobile Library details retain external links and close the active preview with the dialog", async t => {
  const { page, requests } = await openApp(t, { width: 320, routeName: "overview" });
  const details = button(page, "Details for North by Artist");
  await details.click();
  const dialog = page.getByRole("dialog");
  const spotify = "North on Spotify";
  await button(dialog, "Preview " + spotify).waitFor();
  assert.deepEqual(requests, []);
  assert.equal(await dialog.getByRole("link", { name: "Open in Apple Music" }).getAttribute("href"),
    apple.provider_url);
  await preview(dialog, spotify);
  assert.equal(await dialog.locator("iframe").getAttribute("src"), spotifySrc + "&theme=0");
  await hide(dialog, spotify);
  assert.equal(await page.locator("iframe").count(), 0);
  await preview(dialog, appleName);
  await dialog.locator("audio").waitFor();
  await preview(dialog, "North on YouTube Music");
  assert.equal(await page.locator("audio").count(), 0);
  assert.equal(await dialog.locator("iframe").getAttribute("src"), youtubeSrc);
  const ytBox = await dialog.locator("iframe").boundingBox();
  assert.ok(ytBox.width >= 200 && ytBox.height >= 200);
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 320);
  assert.ok(await dialog.evaluate(el => el.scrollWidth === el.clientWidth));
  const toggle = await button(dialog, "Hide preview of North on YouTube Music").boundingBox();
  const link = await dialog.getByRole("link", { name: "Open in YouTube Music" }).boundingBox();
  assert.ok(Math.abs(toggle.y - link.y) < 5, "preview and external link share a row");
  await button(dialog, "Close details").click();
  await dialog.waitFor({ state: "detached" });
  await details.click();
  await button(dialog, "Preview North on YouTube Music").waitFor();
  assert.equal(await page.locator("audio, iframe").count(), 0);
});

test("a late Apple response cannot displace another player, even with autoplay disabled", async t => {
  const { page } = await openApp(t);
  const started = page.waitForRequest("**/api/preview/apple/123");
  const release = Promise.withResolvers();
  await page.route("**/api/preview/apple/123", async route => {
    await release.promise;
    return route.fulfill({ json: clip });
  });
  await page.evaluate(() => {
    HTMLMediaElement.prototype.play = function () {
      this.dataset.attempted = "true";
      return Promise.reject(new DOMException("Autoplay blocked", "NotAllowedError"));
    };
  });
  await preview(page, appleName);
  await started;
  await preview(page, spotifyName);
  const completed = page.waitForResponse("**/api/preview/apple/123");
  release.resolve();
  await completed;
  assert.equal(await page.locator("iframe").count(), 1);
  assert.equal(await page.locator("audio").count(), 0);
  await preview(page, appleName);
  await page.locator('audio[controls][data-attempted="true"]').waitFor();
  assert.equal(await page.locator("iframe").count(), 0);
});

test("changing Apple storefront invalidates the browser clip cache", async t => {
  let storefront = "us";
  const { page, requests } = await openApp(t);
  await page.route("**/api/status", route => route.fulfill({ json: {
    read_only_mode: true, recent_sync_runs: [],
    provider_accounts: [{ provider: "apple", storefront, auth_status: "connected", secrets: { configured: true } }],
    counts: { tracks: 1, likes: 1, playlists: 0, pending_reviews: 1 },
  } }));
  await page.reload();
  await preview(page, appleName);
  await page.locator("audio").waitFor();
  assert.equal(requests.length, 1);
  storefront = "gb";
  const status = page.waitForResponse("**/api/status");
  await button(page, "Refresh").click();
  await status;
  await preview(page, appleName);
  await page.locator("audio").waitFor();
  assert.equal(requests.length, 2);
});

test("Review alias approval shows the two ids and sends explicit consent", async t => {
  const duplicate = {
    ...spotify, canonical_id: "keep", merge_aliases: [
      { provider: "ytm", catalog_id: "alternate", primary_catalog_id: "kept-video" },
    ],
  };
  const rows = [{ ...review, canonical_id: "source", candidates: [duplicate], research: null,
    choice_revision: "displayed" }];
  const { page } = await openApp(t, { rows });
  await page.getByText(/Keep kept-video as primary. Save alternate as an alias/).waitFor();
  await page.getByText(/The primary ID identifies the saved track/).waitFor();
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(page, "Bind").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "merge", allow_aliases: true, target_canonical_id: "keep",
    target_provider: "spotify", target_catalog_id: "abc123", expected_choice_revision: "displayed",
  });
});

test("an exclusion re-check compares bindings and only the explicit button submits the chosen primary", async t => {
  const second = { ...apple, catalog_id: "789", album: "Deluxe", audio_traits: ["atmos", "apple-digital-master"] };
  const candidate = {
    ...second, canonical_id: "keep", exclusion_blocked: true, bindings: [second, spotify],
    blocking_exclusions: [{ exclusion_id: 3, provider_a: "apple", catalog_id_a: "123",
      provider_b: "apple", catalog_id_b: "789" }],
    merge_aliases: [{ provider: "apple", catalog_id: "123", primary_catalog_id: "789" }],
  };
  const rows = [{ ...review, canonical_id: "source", reason: "exclusion_recheck", choice_revision: "rev",
    source_track: { ...apple, bindings: [{ ...apple, album: "Original", content_rating: "clean" }] },
    candidates: [candidate], research: { note: "Check the ending", sources: [], candidate: null } }];
  const { page, actions } = await openApp(t, { rows });
  await page.getByText("Previously kept separate", { exact: true }).waitFor();
  assert.equal(await page.getByText("Check the ending").count(), 1);
  assert.equal(await page.getByText("Candidate 1").count(), 1);
  assert.equal(await page.getByText("Digital Master", { exact: true }).count(), 1);
  assert.equal(await page.getByRole("radio", { name: /Deluxe/ }).isChecked(), true);
  await page.getByRole("radio", { name: /Original/ }).check();
  await page.getByRole("checkbox", { name: "Select North" }).click();
  assert.equal(await page.getByRole("button", { name: /Bind candidate/ }).count(), 0);
  assert.deepEqual(actions, []);
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(page, "Bind and override exclusion").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "merge", override_exclusions: true, allow_aliases: true, primary_overrides: { apple: "123" },
    target_provider: "apple", target_catalog_id: "789", target_canonical_id: "keep", expected_choice_revision: "rev",
  });
});

test("binding conflicts expose previews and per-provider actions without bulk merges", async t => {
  const bindings = [
    { ...apple, content_rating: "clean", isrc: "USABC1234567", audio_traits: ["lossless"] },
    { ...spotify, explicit: true }, { ...spotify, catalog_id: "alternate", is_alias: true },
  ];
  const rows = [{ ...review, reason: "binding_conflict", confidence_tier: "high", candidates: [],
    canonical_id: "canonical", source_track: { ...apple, bindings }, choice_revision: "rev",
    research: { note: "Check the lyrics", sources: [], candidate: null } }];
  const { page, actions } = await openApp(t, { width: 360, rows });
  await page.getByText("Are these bound services the same recording?").waitFor();
  await page.getByText("Check the lyrics").waitFor();
  await page.getByText("Clean", { exact: true }).waitFor();
  await page.getByText("USABC1234567").waitFor();
  await preview(page, appleName);
  await page.locator("audio").waitFor();
  await hide(page, appleName);
  assert.equal(await page.getByRole("checkbox").count(), 0);
  assert.equal(await page.getByRole("button", { name: /Separate (Spotify|Apple Music)/ }).count(), 2);
  await page.getByText(/Splitting moves the provider and its aliases/).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  assert.deepEqual(actions, []);
  const split = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(page, "Separate Spotify").click();
  assert.deepEqual((await split).postDataJSON(), {
    action: "split_provider", split_provider: "spotify", expected_choice_revision: "rev",
  });
  await page.locator("[data-review-id]").waitFor({ state: "detached" });
  await button(page, "Refresh").click();
  const keep = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(page, "Bind").click();
  assert.deepEqual((await keep).postDataJSON(), { action: "confirm_bindings", expected_choice_revision: "rev" });
});

test("a mixed conflict stays reviewable without Bind, Skip or one-provider splits", async t => {
  const matched = { ...apple, source_type: "upload", apple_cloud_status: "Matched" };
  const reason = "This track mixes uploads and catalog recordings. Separating one service could " +
    "mislabel a copy. A checked local correction is required.";
  const rows = [{ ...review, reason: "binding_conflict", decision_kind: "binding_conflict",
    canonical_id: "canonical", choice_revision: "current", candidates: [],
    research: { note: "Check the saved copies.", sources: [], candidate: null },
    binding_conflict_reason: reason, source_track: { ...matched, bindings: [matched, spotify, { ...youtube, source_type: "catalog" }] } }];
  const { page, actions } = await openApp(t, { rows, width: 360 });
  const card = page.locator("[data-review-id]");
  await card.getByText(reason, { exact: true }).waitFor();
  await card.getByText("Check the saved copies.", { exact: true }).waitFor();
  assert.equal(await button(card, "Bind").count(), 0);
  assert.equal(await button(card, "Skip").count(), 0);
  assert.equal(await card.getByRole("button", { name: /^Separate / }).count(), 0);
  assert.equal(await card.getByText(/Splitting moves the provider and its aliases/).count(), 0);
  assert.equal(await card.getByRole("checkbox").count(), 0);
  assert.deepEqual(await card.locator(".review-binding .rt-Badge").filter({ hasText: /^(Uploaded|Catalog)/ }).allTextContents(),
    ["Uploaded · Matched", "Catalog", "Catalog"]);
  await preview(card, appleName);
  await card.locator("audio").waitFor();
  assert.deepEqual(actions, []);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});

test("Apple origin holds explain the correction even with only private copies", async t => {
  const matched = { ...apple, source_type: "upload", apple_cloud_status: "Matched" };
  const reason = "Music Brain still treats this Apple upload as a catalog track. A checked local " +
    "correction is needed to preserve the saved copies and playlist history.";
  const rows = [[matched], [matched, { ...youtube, source_type: "upload" }]].map((bindings, i) => ({
    ...review, review_id: "r" + (i + 1), reason: "binding_conflict", decision_kind: "binding_conflict",
    choice_revision: "current", binding_conflict_reason: reason, candidates: [], research: null,
    source_track: { ...matched, bindings },
  }));
  const { page } = await openApp(t, { rows });
  for (const row of rows) {
    const card = page.locator(`[data-review-id="${row.review_id}"]`);
    await card.getByText("Review how this track was saved", { exact: true }).waitFor();
    await card.getByText(reason, { exact: true }).waitFor();
    assert.equal(await card.getByRole("button", { name: /^(Bind$|Skip$|Separate )/ }).count(), 0);
    await button(card, "Preview " + appleName).waitFor();
  }
});

test("resolved Apple origin corrections have no Undo while ordinary confirmations keep it", async t => {
  const rows = ["apple_origin_correction", "confirm_bindings"].map((action, i) => ({
    ...review, review_id: "r" + (i + 1), reason: "binding_conflict", decision_kind: "binding_conflict",
    candidates: [], research: null, resolution_action: action, choice_revision: "saved",
    source_track: { ...apple, bindings: [apple] },
  }));
  const { page } = await openApp(t, { rows });
  await page.getByRole("button", { name: /^Resolved/ }).click();
  const corrected = page.locator('[data-review-id="r1"]');
  await corrected.getByText("Upload verified", { exact: true }).waitFor();
  assert.equal(await button(corrected, "Undo").count(), 0);
  await button(page.locator('[data-review-id="r2"]'), "Undo").waitFor();
});

test("Separate on the card and in bulk pins the displayed binding revision", async t => {
  const rows = [{ ...review, reason: "duplicate_recording", choice_revision: "shown",
    canonical_id: "source", source_track: { ...apple, bindings: [apple, youtube] },
    candidates: [{ ...spotify, canonical_id: "target", bindings: [spotify] }], research: null }];
  const { page, actions } = await openApp(t, { rows });
  const card = page.locator("[data-review-id]");
  await card.getByRole("checkbox").check();
  assert.deepEqual(actions, []);
  const answer = { action: "keep_separate", expected_choice_revision: "shown", expected_research_catalog_id: null };
  let request = page.waitForRequest("**/api/reviews/batch-resolve");
  await button(page, "Separate (1)").click();
  assert.deepEqual((await request).postDataJSON(), { items: [{ review_id: "r1", ...answer }] });
  await card.waitFor({ state: "detached" });
  await button(page, "Refresh").click();
  request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(card, "Separate").click();
  assert.deepEqual((await request).postDataJSON(), answer);
});

test("Link pins the selected release without requesting a merge", async t => {
  const rows = [{ ...review, canonical_id: "source", reason: "duplicate_recording",
    choice_revision: "shown", candidates: [{ ...spotify, canonical_id: "sibling" }], research: null }];
  const { page } = await openApp(t, { rows });
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(candidateGroup(page), "Bind").waitFor();
  await button(candidateGroup(page), "Link").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "link_alias", target_canonical_id: "sibling", expected_choice_revision: "shown",
  });
});

test("each ranked candidate has its own Bind and Link, with one Separate and Skip for the card", async t => {
  const rows = [{ ...review, canonical_id: "src", target_provider: "spotify", choice_revision: "shown",
    source_in_likes: true, research: null, candidates: [
      { ...spotify, canonical_id: "owner", requires_alias_link: true, manual_bind_available: true },
      { ...spotify, title: "North (Alternate)", catalog_id: "alternate", manual_link_available: true },
    ] }];
  const { page } = await openApp(t, { rows, width: 320 });
  const card = page.locator("[data-review-id]");
  const first = candidateGroup(card), second = candidateGroup(card, "Candidate 2");
  const footer = card.getByRole("group", { name: "Recording decision" });
  await first.getByText(spotify.title, { exact: true }).waitFor();
  await second.getByText("North (Alternate)", { exact: true }).waitFor();
  assert.equal(await card.getByText("Liked", { exact: true }).count(), 1);
  assert.equal(await card.getByText("Source", { exact: true }).locator("..").getByText("Liked").count(), 1);
  assert.deepEqual(await footer.getByRole("button").allTextContents(), ["Separate", "Skip"]);
  assert.equal(await button(card, "Skip").count(), 1);
  assert.equal(await button(card, "Separate").count(), 1);
  for (const group of [first, second]) {
    assert.equal(await button(group, "Bind").isEnabled(), true);
    assert.equal(await button(group, "Link").isEnabled(), true);
    const bind = await button(group, "Bind").boundingBox(), link = await button(group, "Link").boundingBox();
    assert.equal(bind.y, link.y);
  }
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  for (const [scope, label, expected] of [
    [first, "Bind", { action: "merge", manual_release_choice: true, target_provider: "spotify",
      target_catalog_id: "abc123", target_canonical_id: "owner" }],
    [second, "Link", { action: "link_alias", manual_release_choice: true, target_provider: "spotify",
      target_catalog_id: "alternate" }],
    [second, "Bind", { action: "merge", target_provider: "spotify", target_catalog_id: "alternate" }],
    [footer, "Skip", { action: "skip" }],
  ]) {
    const request = page.waitForRequest("**/api/reviews/r1/resolve");
    await button(scope, label).click();
    assert.deepEqual((await request).postDataJSON(), { ...expected, expected_choice_revision: "shown" });
    await card.waitFor({ state: "detached" });
    await button(page, "Refresh").click();
  }
});

test("a grouped research annotation uses its displayed recording for the only pair of actions", async t => {
  const track = { ...spotify, canonical_id: "owner", requires_alias_link: true, manual_bind_available: true, isrc: "USABC1234567" };
  const rows = [{ ...review, canonical_id: "src", target_provider: "spotify", choice_revision: "shown",
    candidates: [{ ...youtube, canonical_id: "owner", requires_alias_link: true, bindings: [spotify, youtube, apple],
      recording_group: { group_id: "owner-group", siblings: [uploadSibling] } }, { ...spotify, canonical_id: "old" }],
    research: { candidate: track, note: "Listen to the intro.", sources: [], resolution: null } }];
  const { page } = await openApp(t, { rows });
  const group = candidateGroup(page);
  for (const text of [spotify.title, youtube.title, apple.title, track.isrc, linkedUploadLabel]) {
    await group.getByText(text, { exact: true }).waitFor();
  }
  assert.equal(await group.locator(".review-binding").count(), 3);
  assert.equal(await page.getByText("Listen to the intro.").count(), 1);
  assert.equal(await button(page, "Bind").count(), 1);
  assert.equal(await button(page, "Link").count(), 1);
  assert.equal(await button(page, "Skip").count(), 1);
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(group, "Bind").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "merge", manual_release_choice: true, research_catalog_id: "abc123", target_canonical_id: "owner",
    expected_source_canonical_id: "src", expected_choice_revision: "shown",
  });
});

test("a research-only Link requires an exact source and revision and stays out of batches", async t => {
  const row = { ...review, canonical_id: "src", target_provider: "spotify", candidates: [], choice_revision: "shown",
    research: { ...review.research, candidate: { ...spotify, manual_link_available: true }, resolution: null } };
  const { page, actions } = await openApp(t, { rows: [row, { ...row, review_id: "unpinned", choice_revision: "" }] });
  const card = page.locator('[data-review-id="r1"]');
  const unpinned = page.locator('[data-review-id="unpinned"]');
  await unpinned.getByText("Refresh to verify this choice.").waitFor();
  assert.equal(await button(unpinned, "Link").isDisabled(), true);
  await card.getByRole("checkbox").check();
  assert.equal(await page.getByRole("button", { name: /Link candidate/ }).count(), 0);
  assert.deepEqual(actions, []);
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(candidateGroup(card, "Research"), "Link").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "link_alias", manual_release_choice: true, research_catalog_id: "abc123",
    expected_source_canonical_id: "src", expected_choice_revision: "shown",
  });
});

test("linking requires confirmation of indirect exclusions independently of merge", async t => {
  const candidate = { ...spotify, canonical_id: "sibling", link_exclusion_blocked: true,
    link_blocking_exclusions: [
      { exclusion_id: 1, provider_a: "apple", catalog_id_a: "111", provider_b: "ytm", catalog_id_b: "indirect" },
      { exclusion_id: 2, provider_a: "apple", catalog_id_a: "222", provider_b: "spotify", catalog_id_b: "other" },
    ] };
  const rows = [{ ...review, canonical_id: "source", reason: "exclusion_recheck",
    choice_revision: "shown", candidates: [candidate], research: null }];
  const { page } = await openApp(t, { rows });
  await page.getByText("Apple Music 111 ↔ YouTube Music indirect").waitFor();
  await page.getByText("Apple Music 222 ↔ Spotify other").waitFor();
  const link = button(page, "Link and override exclusion");
  assert.equal(await link.isDisabled(), true);
  await page.getByLabel("Remove all listed exclusions").check();
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await link.click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "link_alias", target_canonical_id: "sibling", expected_choice_revision: "shown",
    override_exclusions: true,
  });
});

test("different releases offer alias links and require confirmation before removing exclusions", async t => {
  const rows = [{ ...review, research: null, canonical_id: "source", choice_revision: "rev", candidates: [
    { ...spotify, distinct_album: true, link_exclusion_blocked: true, link_blocking_exclusions: [
      { exclusion_id: 1, provider_a: "apple", catalog_id_a: "123", provider_b: "spotify", catalog_id_b: "abc123" },
    ] },
    { ...youtube, canonical_id: "other", distinct_album: true },
  ] }];
  const { page } = await openApp(t, { rows });
  const create = button(page, "Link and override exclusion");
  await create.waitFor();
  assert.equal(await create.isDisabled(), true);
  assert.equal(await page.getByRole("button", { name: "Bind", exact: true, disabled: true }).count(), 2);
  assert.equal(await button(page, "Link").count(), 1);
  await page.getByLabel("Remove all listed exclusions").check();
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await create.click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "link_alias", target_provider: "spotify", target_catalog_id: "abc123",
    expected_choice_revision: "rev", override_exclusions: true,
  });
});

test("review badges distinguish the source, research suggestion and each candidate", async t => {
  const rows = [{
    ...review, source_track: { ...apple, source_type: "catalog" },
    research: { ...review.research, candidate: { ...review.research.candidate, source_type: "upload" } },
    candidates: [spotify, { ...youtube, source_type: "local" }],
  }];
  const { page } = await openApp(t, { rows, width: 320 });
  const card = page.locator('[data-review-id="r1"]');
  await card.getByText(youtube.title, { exact: true }).waitFor();
  assert.deepEqual(await origins(card), ["Catalog", "Uploaded", "Catalog", "Local"]);
  assert.equal(await button(card, "Preview " + youtubeName).count(), 0);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});

test("a private YouTube recording keeps its upload badge under a catalog owner", async t => {
  const upload = { ...youtube, source_type: "upload" };
  const source = { ...youtube, source_type: "catalog", bindings: [upload, spotify] };
  const rows = [
    { ...review, source_track: source, candidates: [apple], research: null },
    { ...review, review_id: "single", source_track: { ...source, bindings: [upload] }, candidates: [apple], research: null },
    { ...review, review_id: "public", source_track: { ...youtube, source_type: "catalog" }, candidates: [apple], research: null },
  ];
  const { page } = await openApp(t, { rows });
  const bindings = page.locator('[data-review-id="r1"] .review-binding');
  await bindings.filter({ hasText: youtube.title }).getByText("Uploaded", { exact: true }).waitFor();
  await bindings.filter({ hasText: spotify.title }).getByText("Catalog", { exact: true }).waitFor();
  await page.locator('[data-review-id="single"]').getByText("Uploaded", { exact: true }).waitFor();
  for (const id of ["r1", "single"]) {
    const card = page.locator(`[data-review-id="${id}"]`);
    // YouTube Music plays it for its owner, but nobody can embed it.
    assert.equal(await button(card, "Preview " + youtubeName).count(), 0);
    assert.equal(await card.locator("iframe").count(), 0);
    assert.equal(await card.locator(`a[href="${youtube.provider_url}"]`).count(), 1);
  }
  assert.ok((await linkUrls(page.locator('[data-review-id="public"]'))).includes(youtube.provider_url));
});

const uploadSibling = {
  canonical_id: "private-id", source_type: "upload", exact_providers: ["ytm"],
  title: "Private title", artist: "Private artist", album: "Private album",
};
const linkedUploadLabel = "Linked YouTube Music upload";

test("Apple cloud badges preserve the representative's public link, preview and linked upload", async t => {
  const rows = [{
    ...review, recording_group: { siblings: [uploadSibling] },
    source_track: { ...apple, source_type: "catalog", bindings: [{ ...apple, apple_cloud_status: "Matched" }] },
    research: { ...review.research, candidate: { ...review.research.candidate, provider_url: null, apple_cloud_status: "Uploaded" } },
  }];
  const { page, requests } = await openApp(t, { rows });
  const card = page.locator('[data-review-id="r1"]');
  const matched = card.getByText("Uploaded · Matched", { exact: true });
  assert.equal(await matched.getAttribute("data-accent-color"), "violet");
  await candidateGroup(card, "Research").getByText("Uploaded", { exact: true }).waitFor();
  await card.getByText(linkedUploadLabel).waitFor();
  assert.equal(await card.getByText("Catalog", { exact: true }).count(), 2);
  await card.locator(`a[href="${apple.provider_url}"]`).waitFor();
  await preview(card, appleName);
  await card.locator("audio").waitFor();
  assert.deepEqual(requests, ["/api/preview/apple/123"]);
});

test("an upload owner shows only the exact matched Apple copy as uploaded with either representative", async t => {
  const matched = { ...apple, apple_cloud_status: "Matched" };
  const source_track = { ...matched, source_type: "upload", bindings: [matched, spotify] };
  const reversed = { ...spotify, source_type: "upload", bindings: [spotify, matched] };
  const { page } = await openApp(t, { rows: [{ ...review, source_track, candidates: [reversed], research: null }] });
  const bindings = page.locator(".review-binding");
  await bindings.nth(3).waitFor();
  assert.deepEqual(await origins(bindings.filter({ hasText: spotify.title })), ["Catalog", "Catalog"]);
  assert.deepEqual(await origins(bindings.filter({ hasText: "Primary · 123" })), ["Uploaded · Matched", "Uploaded · Matched"]);
  await preview(candidateGroup(page), spotifyName);
  await candidateGroup(page).locator("iframe").waitFor();
});

test("untyped Apple and YouTube bindings never borrow an upload owner's badge", async t => {
  const source_track = { ...apple, source_type: "upload", bindings: [apple] };
  const candidate = { ...youtube, source_type: "upload", bindings: [youtube, { ...apple, source_type: "catalog" }] };
  const { page } = await openApp(t, { rows: [{ ...review, source_track, candidates: [],
    research: { ...review.research, candidate } }] });
  const research = candidateGroup(page, "Research");
  await research.waitFor();
  assert.deepEqual(await origins(page), ["Catalog"]);
  assert.deepEqual(await origins(research.locator(".review-binding").filter({ hasText: "Primary · 123" })), ["Catalog"]);
});

test("Spotify service songs stay catalog on legacy rows while a local file has no preview", async t => {
  const legacy = { ...spotify, source_type: "upload" };
  const local = { ...spotify, source_type: "local" };
  const { page } = await openApp(t, { rows: [
    { ...review, source_track: legacy, candidates: [{ ...legacy, bindings: [legacy] }], research: null },
    { ...review, review_id: "local", source_track: { ...spotify, bindings: [local] }, candidates: [],
      research: { ...review.research, candidate: legacy } },
  ] });
  const card = page.locator('[data-review-id="local"]');
  await card.waitFor();
  assert.deepEqual(await origins(page.locator('[data-review-id="r1"]')), ["Catalog", "Catalog"]);
  assert.deepEqual(await origins(card), ["Local", "Catalog"]);
  assert.equal(await card.locator(".preview-toggle").count(), 1);
  await button(candidateGroup(card, "Research"), "Preview " + spotifyName).waitFor();
});

test("expanded bindings keep Apple's matched label on the exact copy only", async t => {
  const other = { ...apple, catalog_id: "456", is_alias: true, provider_url: "https://music.apple.com/us/song/456" };
  const source_track = { ...apple, apple_cloud_status: "Matched", source_type: "upload",
    bindings: [apple, other, spotify, youtube] };
  const { page } = await openApp(t, { rows: [{ ...review, source_track, candidates: [], research: null }] });
  const bindings = page.locator(".review-binding");
  await bindings.filter({ hasText: "Primary · 123" }).getByText("Uploaded · Matched").waitFor();
  assert.deepEqual(await origins(bindings), ["Uploaded · Matched", "Catalog"]);
  for (const id of [other.catalog_id, youtube.catalog_id]) {
    assert.deepEqual(await origins(bindings.filter({ hasText: id })), []);
  }
  for (const track of [other, spotify, youtube]) {
    await bindings.locator(`a[href="${track.provider_url}"]`).filter({ hasText: /^Open in / }).waitFor();
  }
});

test("an inactive linked YouTube Music upload stays with the catalog source", async t => {
  const provider_fallbacks = { ytm: { via_canonical_id: uploadSibling.canonical_id, album: uploadSibling.album, active: false } };
  const recording_group = { group_id: "source-group", fallbacks: provider_fallbacks, siblings: [
    { ...spotify, canonical_id: "owner", source_type: "catalog", exact_providers: ["spotify"] }, uploadSibling,
  ] };
  const source = { canonical_id: "source", source_type: "catalog", recording_group, provider_fallbacks };
  const rows = [{ ...review, ...source, source_track: { ...apple, ...source, bindings: [{ ...apple, source_type: "catalog" }] },
    candidates: [{ ...youtube, canonical_id: null, source_type: "catalog" }], research: null }];
  const { page } = await openApp(t, { rows, width: 320 });
  const card = page.locator('[data-review-id="r1"]');
  await card.getByText("Source", { exact: true }).locator("..").getByText(linkedUploadLabel, { exact: true }).waitFor();
  assert.equal(await card.getByText(linkedUploadLabel, { exact: true }).count(), 1);
  assert.equal(await card.getByText("Catalog", { exact: true }).count(), 2);
  assert.doesNotMatch(await card.innerText(), /Uploaded|Upload ↔ Catalog|private/i);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});

test("a catalog sibling can own a private YouTube copy without supplying a public target", async t => {
  const sibling = { ...uploadSibling, source_type: "catalog", exact_providers: ["apple"], has_ytm_upload: true };
  const rows = [{ ...review, research: null, recording_group: { group_id: "mixed", siblings: [sibling] },
    candidates: [{ ...youtube, source_type: "catalog" }] }];
  const { page } = await openApp(t, { rows });
  const card = page.locator('[data-review-id="r1"]');
  await card.getByText("Source", { exact: true }).locator("..").getByText(linkedUploadLabel, { exact: true }).waitFor();
  assert.equal(await card.getByText(linkedUploadLabel, { exact: true }).count(), 1);
  assert.equal(await candidateGroup(card).getByText("Catalog", { exact: true }).count(), 1);
  assert.doesNotMatch(await card.innerText(), /Uploaded|private/i);
});

test("a linked YouTube Music upload requires both facts on one sibling of that side", async t => {
  const recording_group = { group_id: "other", siblings: [
    { ...uploadSibling, exact_providers: ["apple"] }, { canonical_id: "unknown", exact_providers: ["ytm"] },
    { canonical_id: "missing", source_type: "upload" },
  ] };
  const rows = [
    { ...review, recording_group, provider_fallbacks: { ytm: { via_canonical_id: uploadSibling.canonical_id, active: true } } },
    { ...review, review_id: "owned", research: null, candidates: [{ ...spotify, canonical_id: "candidate",
      bindings: [spotify, youtube], recording_group: { group_id: "target", siblings: [uploadSibling] } }] },
  ];
  const { page } = await openApp(t, { rows });
  await candidateGroup(page.locator('[data-review-id="owned"]')).getByText(linkedUploadLabel, { exact: true }).waitFor();
  assert.equal(await page.getByText(linkedUploadLabel, { exact: true }).count(), 1);
});

test("Apple cloud statuses use the upload rule even with a catalog ID", async t => {
  const statuses = ["Matched", "Purchased", "Uploaded"];
  const rows = statuses.map(status => {
    const source = { ...apple, source_type: "upload", apple_cloud_status: status };
    const candidate = { ...spotify, source_type: "catalog", requires_alias_link: true };
    return { ...review, review_id: status, source_track: { ...source, bindings: [source] },
      canonical_id: status, choice_revision: "shown", candidates: [candidate], research: null };
  });
  const { page } = await openApp(t, { rows });
  for (const status of statuses) {
    const card = page.locator(`[data-review-id="${status}"]`);
    await card.getByText(status === "Uploaded" ? status : `Uploaded · ${status}`, { exact: true }).waitFor();
    assert.equal(await card.getByRole("button", { name: "Bind", exact: true, disabled: true }).count(), 1);
    assert.equal(await card.getByRole("button", { name: "Link", exact: true, disabled: false }).count(), 1);
  }
});

test("an upload offers only alias links for same-album streaming candidates", async t => {
  const source = { ...apple, catalog_id: "i.song", source_type: "upload" };
  const candidate = { ...spotify, distinct_album: false, requires_alias_link: true, source_type: "catalog" };
  const rows = [{ ...review, canonical_id: "source", choice_revision: "shown",
    source_track: { ...source, bindings: [source, { ...youtube, source_type: "upload" }] },
    candidates: [candidate, { ...candidate, catalog_id: "owned", canonical_id: "existing" }],
    research: null }];
  const { page } = await openApp(t, { rows });
  await candidateGroup(page).getByText("Uploads and catalog tracks need separate releases.").waitFor();
  assert.equal(await page.getByText("Upload ↔ Catalog").count(), 0);
  assert.equal(await page.locator(".review-binding").getByText("Uploaded", { exact: true }).count(), 2);
  assert.equal(await page.getByText("Catalog", { exact: true }).count(), 2);
  assert.equal(await page.getByRole("button", { name: "Bind", exact: true, disabled: true }).count(), 2);
  assert.equal(await page.getByRole("button", { name: "Link", exact: true, disabled: false }).count(), 2);
});

test("the type filters, clears the selection and preserves safe bulk targets on mobile", async t => {
  const base = { ...review, research: null, canonical_id: "source", choice_revision: "rev",
    source_track: { ...apple, album: "One" }, confidence_tier: "high" };
  const rows = [
    { ...base, decision_kind: "link_group", candidates: [{ ...spotify, distinct_album: true, album: "Two" }] },
    { ...base, review_id: "r2", decision_kind: "bind_release", candidates: [{ ...youtube, album: "One" }] },
  ];
  const { page } = await openApp(t, { rows, width: 360 });
  await page.locator('[data-review-id="r2"]').getByText("Artist · One", { exact: true }).first().waitFor();
  await page.getByText("Artist · Two", { exact: true }).waitFor();
  assert.equal(await page.getByText(/^(Same|Different) album$/).count(), 0);
  for (const box of await page.getByRole("checkbox", { name: "Select North" }).all()) await box.check();
  await button(page, "Bind candidate 1 (1)").waitFor();
  await button(page, "Link candidate 1 (1)").waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  await chooseType(page, "Link (1)");
  await button(page, "Filters 1").waitFor();
  assert.equal(await page.locator("[data-review-id]").count(), 1);
  await page.locator('[data-review-id="r1"]').waitFor();
  assert.equal(await button(page, "Clear selection").count(), 0);
  await page.getByRole("checkbox", { name: "Select North" }).check();
  const expected = { action: "link_alias", target_provider: "spotify", target_catalog_id: "abc123",
    expected_choice_revision: "rev" };
  const batch = page.waitForRequest("**/api/reviews/batch-resolve");
  await button(page, "Link candidate 1 (1)").click();
  assert.deepEqual((await batch).postDataJSON(), { items: [{ ...expected, review_id: "r1" }] });
  await button(page, "Clear filters").click();
  await button(page, "Bind").waitFor();
  assert.equal(await page.locator('[data-review-id="r1"]').count(), 0);
  await button(page, "Refresh").click();
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(page.locator('[data-review-id="r1"]'), "Link").click();
  assert.deepEqual((await request).postDataJSON(), expected);
});

async function checkOwnPage(page) {
  assert.equal(await page.getByRole("group", { name: "Review status" }).count(), 0);
  assert.equal(await button(page, "Filters").count(), 0);
  assert.equal(await page.locator("[data-review-id]").count(), 0);
}

const splitOriginal = { provider: "spotify", catalog_id: "main", album: "First", is_alias: false };
const splitAlias = { provider: "spotify", catalog_id: "alt", album: "Second", is_alias: true };
const splitTrack = {
  canonical_id: "split", title: "North", artist: "Artist", album: "First", liked: true, source_type: "upload",
  providers: [{ ...splitOriginal, aliases: [{ ...splitAlias, id: 7 }] }],
};

const firstVersion = {
  ...youtube, catalog_id: "Video_1-abc", album: "Original", duration_ms: 207000,
  provider_url: "https://music.youtube.com/watch?v=Video_1-abc",
};
const otherVersion = {
  ...youtube, catalog_id: "Video_2-def", album: "Compilation", duration_ms: 212000,
  provider_url: "https://music.youtube.com/watch?v=Video_2-def",
};
const comparisonGroup = scope => scope.getByRole("group", { name: "Compare on YouTube Music" });
const linkUrls = scope => scope.getByRole("link").evaluateAll(links => links.map(a => a.href));

test("Split Releases shows both recordings from a related review without adding the second to split choices", async t => {
  const { page, actions } = await openApp(t, { width: 320 });
  const primary = { ...splitOriginal, provider_url: "https://open.spotify.com/track/main" };
  const alias = { ...splitAlias, provider_url: "https://open.spotify.com/track/alt" };
  const note = "Compare the ending from 2:17.";
  const track = {
    ...splitTrack, source_type: "catalog",
    providers: [{ ...primary, aliases: [alias] }, firstVersion, { ...apple, provider_url: "javascript:alert(1)" }],
    listening_comparisons: [
      { review_id: "related", note, recordings: [firstVersion, otherVersion] },
      { review_id: "related", note, recordings: [firstVersion, youtube] },
    ],
  };
  await page.route("**/api/audit/tracks?*", route => route.fulfill({ json: { tracks: [track], total: 1 } }));
  await page.goto(origin + "/#review/splits");
  await page.getByText(note).waitFor();
  await page.locator(".split-card").getByText("Catalog", { exact: true }).waitFor();
  const group = comparisonGroup(page);
  assert.deepEqual(await linkUrls(group), [
    firstVersion.provider_url, "https://www.youtube.com/watch?v=Video_1-abc&t=137s",
    otherVersion.provider_url, "https://www.youtube.com/watch?v=Video_2-def&t=137s",
    youtube.provider_url,
  ]);
  assert.ok(await group.getByRole("link", { name: "Original · 3:27", exact: true }).isVisible());
  assert.ok(await group.getByRole("link", { name: "Compilation · 3:32", exact: true }).isVisible());
  const openLinks = scope => scope.getByRole("link", { name: /^Open in / }).evaluateAll(links => links.map(a => a.href));
  const expected = [primary.provider_url, alias.provider_url, firstVersion.provider_url];
  assert.deepEqual(await openLinks(page), expected);
  await button(page, "Link").click();
  const editor = page.getByRole("region", { name: "Split release" });
  assert.deepEqual(await openLinks(editor), expected);
  assert.equal(await editor.getByText(/Compilation/).count(), 0);
  assert.equal(await editor.locator("label a").count(), 0);
  assert.ok(await page.locator('.split-card a[href^="https://"]').evaluateAll(links => links.every(a =>
    a.target === "_blank" && a.relList.contains("noopener") && a.relList.contains("noreferrer"))));
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert.deepEqual(actions, []);
});

test("Link compares unique same-service bindings and only cues unambiguous, matching public IDs", async t => {
  const row = {
    ...review, decision_kind: "link_group", source_track: { ...apple, bindings: [firstVersion, apple] },
    candidates: [{ ...otherVersion, bindings: [otherVersion, spotify] }],
    research: { note: "Listen from 1:09", sources: [], candidate: null },
  };
  const rows = [
    row,
    { ...row, review_id: "ambiguous", research: { ...row.research, note: "From 1:03 or from 2:04" } },
    { ...row, review_id: "mismatch", candidates: [{ ...otherVersion, catalog_id: "Video_3-ghi" }, youtube] },
    { ...row, review_id: "unsafe", candidates: [firstVersion, { ...otherVersion, provider_url: "http://example.test" }] },
    { ...row, review_id: "private", source_track: { ...row.source_track, source_type: "upload" } },
    { ...row, review_id: "merge", decision_kind: "bind_release" },
  ];
  const { page, requests } = await openApp(t, { rows });
  await page.getByText("Compare on YouTube Music").first().waitFor();
  const group = id => comparisonGroup(page.locator(`[data-review-id="${id}"]`));
  assert.deepEqual(await linkUrls(group("r1")), [
    firstVersion.provider_url, "https://www.youtube.com/watch?v=Video_1-abc&t=69s",
    otherVersion.provider_url, "https://www.youtube.com/watch?v=Video_2-def&t=69s",
  ]);
  assert.deepEqual(await linkUrls(group("ambiguous")), [firstVersion.provider_url, otherVersion.provider_url]);
  assert.deepEqual(await linkUrls(group("mismatch")), [
    firstVersion.provider_url, "https://www.youtube.com/watch?v=Video_1-abc&t=69s",
    otherVersion.provider_url, youtube.provider_url,
  ]);
  for (const id of ["unsafe", "private", "merge"]) assert.equal(await group(id).count(), 0);
  assert.equal(await page.getByRole("group", { name: /Compare on (Apple Music|Spotify)/ }).count(), 0);
  assert.deepEqual(requests, []);
});

test("Split Releases previews, refreshes on conflict and updates counts after confirmation", async t => {
  const { page } = await openApp(t, { width: 360 });
  // The first page can still be loading while we install the reload fixture.
  await page.getByRole("checkbox", { name: "Select North" }).waitFor();
  let saved = false;
  let conflict = true;
  const gets = [];
  const posts = [];
  await page.route("**/api/audit/tracks?*", route => {
    const params = new URL(route.request().url()).searchParams;
    gets.push(Object.fromEntries(params));
    return route.fulfill({ json: { tracks: saved ? [] : [splitTrack], total: saved ? 0 : 1 } });
  });
  await page.route("**/api/tracks/split/split-release**", route => {
    const req = route.request();
    posts.push(req.postDataJSON());
    if (req.url().endsWith("/preview")) return route.fulfill({ json: {
      split_revision: conflict ? "old" : "new", extracted_bindings: [splitAlias], remaining_bindings: [splitOriginal],
      recording_group_effect: { auto_fallbacks: [], redirected_fallbacks: [] },
      reviews_effect: [], playlists_effect: [], warnings: [],
      likes_effect: { original_liked: true, extracted_liked: false, remaining_providers: ["spotify"],
        extracted_providers: [], projected_adds: [], projected_removes: [] },
    } });
    if (conflict) {
      conflict = false;
      return route.fulfill({ status: 409, json: { detail: "Preview again." } });
    }
    saved = true;
    return route.fulfill({ json: { new_canonical_id: "new" } });
  });
  await page.reload();
  await page.getByRole("checkbox", { name: "Select North" }).check();
  await chooseType(page, "Split Releases (1)");
  await page.getByText("Different album", { exact: true }).waitFor();
  assert.equal(new URL(page.url()).hash, "#review/splits");
  await checkOwnPage(page);
  for (const text of ["Primary", "Alias", "Liked", "Uploaded"]) await page.getByText(text, { exact: true }).waitFor();
  for (const revision of ["old", "new"]) {
    await button(page, "Link").click();
    await page.getByRole("checkbox", { name: /alt/ }).check();
    await button(page, "Preview split").click();
    await page.getByText("New release · Not liked").waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await button(page, "Confirm link").click();
    if (revision === "old") {
      await page.getByText(/Preview again/).waitFor();
      assert.equal(await button(page, "Link").count(), 0);
      await button(page, "Refresh").click();
    } else await page.getByText("No releases to split").waitFor();
    assert.equal(posts.at(-1).expected_split_revision, revision);
    assert.deepEqual(posts.at(-1).bindings, [["spotify", "alt"]]);
  }
  await page.getByText("No releases to split").waitFor();
  assert.ok(gets.every(p => p.release_state === "split_candidates"));
  assert.ok(gets.filter(p => p.limit === "1").length === 2);
  assert.ok(gets.filter(p => p.limit === "25" && p.offset === "0").length === 2);
  await allReviews(page);
  await page.locator("[data-review-id]").waitFor();
  assert.equal(new URL(page.url()).hash, "#review");
  assert.equal(await button(page, "Clear selection").count(), 0);
  await chooseType(page, "Split Releases (0)");
});

test("split bookmark, retry, paging and search keep the global count", async t => {
  const { page } = await openApp(t, { routeName: "holds" });
  let failed = false;
  await page.route("**/api/audit/tracks?*", route => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("limit") === "1") return route.fulfill({ json: { total: 26, tracks: [splitTrack] } });
    if (!failed) {
      failed = true;
      return route.fulfill({ status: 500, json: {} });
    }
    if (params.get("q") === "no match") return route.fulfill({ json: { total: 0, tracks: [] } });
    const offset = Number(params.get("offset"));
    const tracks = Array.from({ length: offset ? 1 : 25 }, (_, i) => ({
      ...splitTrack, canonical_id: String(i + offset), title: "Song " + (i + offset),
    }));
    return route.fulfill({ json: { total: 26, tracks } });
  });
  await page.goto(origin + "/#review/splits");
  await button(page, "Retry").click();
  await button(page, "Next").click();
  await page.getByText("Song 25", { exact: true }).waitFor();
  await page.getByLabel("Search reviews").fill("no match");
  await page.getByText("No matching split candidates").waitFor();
  await button(page.locator(".empty-panel"), "Clear search").click();
  await page.getByText("Song 0", { exact: true }).waitFor();
  assert.equal(await button(page, "Previous").isDisabled(), true);
  await allReviews(page);
  await chooseType(page, "Split Releases (26)");
});

test("Likes on hold show up among the pending cards, and old bookmarks lead there", async t => {
  const { page } = await openApp(t);
  const badge = page.getByRole("link", { name: "Review" }).first().locator(".pending-count");
  const held = page.getByRole("link", { name: /Likes on hold/ });
  await page.locator("[data-review-id]").waitFor();
  assert.equal(await held.count(), 0);
  assert.equal(await badge.textContent(), "1");
  let warnings = [];
  await page.route("**/api/likes/holds?*", route => route.fulfill({ json: {
    total: 2, counts: { songs: 2 }, songs: [], warnings,
  } }));
  await page.reload();
  await held.getByText("2", { exact: true }).waitFor();
  assert.equal(await badge.textContent(), "3");
  // They are no part of the resolved cards, nor of another type.
  await page.getByRole("button", { name: /^Resolved/ }).click();
  await held.waitFor({ state: "detached" });
  await page.getByRole("button", { name: /^Pending/ }).click();
  await chooseType(page, "Bind (1)");
  assert.equal(await held.count(), 0);
  await button(page, "Clear filters").click();
  warnings = ["Checkpoint incomplete"];
  await held.click();
  await page.getByText("Checkpoint incomplete").waitFor();
  assert.equal(new URL(page.url()).hash, "#review/holds");
  await checkOwnPage(page);
  await allReviews(page);
  await held.getByText("Hold count incomplete.").waitFor();
  await page.goto(origin + "/#overview");
  await page.goto(origin + "/#holds");
  await page.getByRole("region", { name: "Likes holds" }).waitFor();
  await allReviews(page);
  await page.getByRole("group", { name: "Review status" }).waitFor();
  assert.equal(new URL(page.url()).hash, "#review");
  await chooseType(page, "Likes Holds (2)");
  await page.getByRole("region", { name: "Likes holds" }).waitFor();
});

test("an unavailable holds count is flagged and recovers on retry", async t => {
  const { page } = await openApp(t);
  const held = page.getByRole("link", { name: /Likes on hold/ });
  await page.locator("[data-review-id]").waitFor();
  await page.route("**/api/likes/holds?kind=*", route => route.fulfill({ status: 500, json: {} }), { times: 1 });
  await page.goto(origin + "/#review/holds");
  await button(page, "Retry").waitFor();
  await allReviews(page);
  await held.getByText("Hold count unavailable.").waitFor();
  await held.click();
  await page.getByRole("region", { name: "Likes holds" }).waitFor();
  await allReviews(page);
  await page.locator("[data-review-id]").waitFor();
  assert.equal(await held.count(), 0);
});

test("Review shows candidate metadata and research without verdicts or repeated explanations", async t => {
  const row = {
    ...review, in_likes: true, source_in_likes: false, source_track: { ...apple, duration_ms: 201000, explicit: false },
    candidates: [{ ...spotify, artwork_match: "same", in_likes: true, duration_ms: 204000, album: "Live",
      content_rating: "clean", isrc: "USABC1234567", tracklist_verdict: "different", source_track_count: 6,
      candidate_track_count: 8 }, { ...youtube, artwork_match: "unknown", explicit: true }],
    research: { ...review.research, sources: ["https://example.test/release"],
      candidate: { ...review.research.candidate, artwork_match: "different" } },
  };
  const { page } = await openApp(t, { rows: [row] });
  const card = page.locator("[data-review-id]");
  const first = candidateGroup(card);
  await first.getByText("Artist · Live").waitFor();
  for (const text of ["Clean", "USABC1234567", "3:24", "+3.0s", "8 tracks vs 6 on source", "Liked"]) {
    assert.equal(await first.getByText(text, { exact: true }).count(), 1);
  }
  assert.equal(await card.getByText("Liked", { exact: true }).count(), 1);
  assert.equal(await card.getByText("Not explicit", { exact: true }).count(), 1);
  assert.equal(await candidateGroup(card, "Candidate 2").getByText("Explicit", { exact: true }).count(), 1);
  assert.equal(await card.locator(".artwork").count(), 4);
  assert.equal(await candidateGroup(card, "Research").getByText("Compare", { exact: true }).count(), 1);
  assert.equal(await card.getByRole("link", { name: "example.test/release" }).getAttribute("href"), "https://example.test/release");
  assert.doesNotMatch(await card.innerText(), /confidence|multiple candidates|same album|different album|matching cover|different cover|different tracklist|group only|comparison only|same release|research suggestion/i);
});

test("a confirmed cover preserves both actions without album or reason badges", async t => {
  const candidate = { ...spotify, album_match: "different", distinct_album: true,
    artwork_match: "same", cover_confirmed_release: true };
  const row = { ...review, reason: "album", canonical_id: "source", candidates: [candidate], research: null };
  const { page } = await openApp(t, { rows: [row] });
  const card = page.locator("[data-review-id]");
  await card.waitFor();
  assert.doesNotMatch(await card.innerText(), /Album names differ|Different album|Matching cover|group only/);
  assert.equal(await button(card, "Bind").isEnabled(), true);
  assert.equal(await button(card, "Link").isEnabled(), true);
});

test("pending types and decisions reuse one snapshot, then block stale writes until Refresh", async t => {
  const base = { ...review, research: null, canonical_id: "src", choice_revision: "v1", candidates: [spotify] };
  const rows = [
    { ...base, decision_kind: "bind_release" },
    { ...base, review_id: "r2", decision_kind: "link_group", candidates: [{ ...youtube, distinct_album: true }] },
  ];
  const { page } = await openApp(t, { rows });
  await page.locator('[data-review-id="r2"]').waitFor();
  const gets = [];
  page.on("request", req => {
    if (req.method() === "GET" && req.url().includes("/api/")) gets.push(new URL(req.url()).pathname);
  });
  await chooseType(page, "Link (1)");
  assert.equal(await page.locator("[data-review-id]").count(), 1);
  await chooseType(page, "All types");
  const other = page.locator('[data-review-id="r2"]');
  await other.evaluate(node => node.dataset.preserved = "yes");
  await button(page.locator('[data-review-id="r1"]'), "Bind").click();
  await page.locator('[data-review-id="r1"]').waitFor({ state: "detached" });
  assert.equal(await other.getAttribute("data-preserved"), "yes");
  await chooseType(page, "Link (1)");
  await page.route("**/api/reviews/r2/resolve", route =>
    route.fulfill({ status: 409, json: { detail: "This recording changed." } }));
  await button(other, "Link").click();
  await page.getByRole("alert").filter({ hasText: "This recording changed." }).waitFor();
  assert.equal(await button(other, "Link").isDisabled(), true);
  assert.deepEqual(gets, []);
  await button(page, "Refresh").click();
  await button(other, "Link").waitFor();
  assert.equal(await button(other, "Link").isEnabled(), true);
  assert.equal(gets.filter(p => p === "/api/reviews").length, 1);
});

test("a partial batch removes only successes and leaves the stale card visible", async t => {
  const row = { ...review, research: null, confidence_tier: "high", choice_revision: "displayed" };
  const { page } = await openApp(t, { rows: [row, { ...row, review_id: "other" }] });
  await page.route("**/api/reviews/batch-resolve", route => route.fulfill({ json: {
    succeeded: [{ review_id: "r1" }], failed: [{ review_id: "other", status_code: 409, detail: "Review changed." }],
  } }));
  const boxes = page.getByRole("checkbox", { name: "Select North" });
  await boxes.nth(1).waitFor();
  for (const box of await boxes.all()) await box.check();
  await button(page, "Separate (2)").click();
  await page.getByText("Resolved 1 item.").waitFor();
  assert.equal(await page.locator('[data-review-id="r1"]').count(), 0);
  assert.equal(await button(page, "Separate (1)").isDisabled(), true);
  assert.equal(await button(page.locator('[data-review-id="other"]'), "Skip").isDisabled(), true);
});

test("an exact review bookmark retrieves just its decision and both listening links", async t => {
  const { page } = await openApp(t, { routeName: "review/splits" });
  const request = page.waitForRequest(req => new URL(req.url()).searchParams.get("review_id") === "r1");
  await page.route("**/api/reviews?*", route => route.fulfill({ json: {
    reviews: [{ ...review, status: "resolved", decision_kind: "link_group", resolution_action: "link_alias",
      source_track: firstVersion, candidates: [otherVersion], research: null }],
    total: 1, counts_by_confidence: {},
  } }));
  await page.goto(origin + "/#review/item/r1");
  assert.equal(new URL((await request).url()).searchParams.get("status"), "all");
  await page.getByText("Linked", { exact: true }).waitFor();
  assert.deepEqual(await linkUrls(comparisonGroup(page)), [firstVersion.provider_url, otherVersion.provider_url]);
  assert.equal(await button(page, "Separate").count(), 0);
});

test("Undo pins the displayed decision and Link retires reciprocal cards", async t => {
  const row = { ...review, research: null, canonical_id: "src", choice_revision: "pinned",
    decision_kind: "link_group", candidates: [{ ...spotify, canonical_id: "target", distinct_album: true }] };
  const { page } = await openApp(t, { rows: [row, { ...row, review_id: "reverse" }] });
  await page.route("**/api/reviews/r1/resolve", route => route.fulfill({ json: {
    review_id: "r1", changed_review_ids: ["r1", "reverse"],
  } }));
  await button(page.locator('[data-review-id="r1"]'), "Link").click();
  await page.getByText("Nothing to review").waitFor();
  assert.equal(await page.locator("[data-review-id]").count(), 0);
  await button(page, "Resolved 2").click();
  await page.route("**/api/reviews/r1/undo", route => route.fulfill({ status: 409, json: { detail: "Saved decision changed." } }));
  const request = page.waitForRequest("**/api/reviews/r1/undo");
  const undo = button(page.locator('[data-review-id="r1"]'), "Undo");
  await undo.click();
  assert.deepEqual((await request).postDataJSON(), { expected_choice_revision: "pinned" });
  await page.getByRole("alert").filter({ hasText: "Saved decision changed." }).waitFor();
  assert.equal(await undo.isDisabled(), true);
});

test("overlapping splits remove both cards and retire resolved pending reviews", async t => {
  const { page } = await openApp(t);
  const tracks = ["first", "second"].map(title => ({ ...splitTrack, canonical_id: title, title }));
  await page.route("**/api/audit/tracks?*", route => route.fulfill({ json: { total: 2, tracks } }));
  let releaseFirst;
  const blocked = new Promise(resolve => { releaseFirst = resolve; });
  await page.route("**/api/tracks/*/split-release**", async route => {
    const url = route.request().url();
    const first = url.includes("/first/");
    if (url.endsWith("/preview")) return route.fulfill({ json: {
      split_revision: "r", extracted_bindings: [splitAlias], remaining_bindings: [splitOriginal],
      recording_group_effect: { auto_fallbacks: [], redirected_fallbacks: [] },
      reviews_effect: first ? [{ review_id: "r1", will_resolve: true, reason: "duplicate_recording" }] : [],
      playlists_effect: [], warnings: [], likes_effect: { original_liked: true, extracted_liked: false,
        remaining_providers: ["spotify"], extracted_providers: [], projected_adds: [], projected_removes: [] },
    } });
    if (first) await blocked;
    return route.fulfill({ json: { new_canonical_id: "new" } });
  });
  await page.reload();
  await chooseType(page, "Split Releases (2)");
  for (const title of ["first", "second"]) {
    const card = page.locator(".split-card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
    await button(card, "Link").click();
    await card.getByRole("checkbox", { name: /alt/ }).check();
    await button(card, "Preview split").click();
    await button(card, "Confirm link").click();
  }
  await page.getByRole("heading", { name: "second", exact: true }).waitFor({ state: "detached" });
  releaseFirst();
  await page.getByText("No releases to split").waitFor();
  await allReviews(page);
  await page.getByText("Nothing to review").waitFor();
  assert.equal(await page.locator("[data-review-id]").count(), 0);
  await chooseType(page, "Split Releases (0)");
});

test("a split finishing after Next keeps the last remaining page accessible", async t => {
  const { page } = await openApp(t);
  const tracks = Array.from({ length: 26 }, (_, i) => ({
    ...splitTrack, title: "Song " + i, canonical_id: String(i),
  }));
  await page.route("**/api/audit/tracks?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const start = Number(params.get("offset"));
    return route.fulfill({ json: { total: tracks.length, tracks: tracks.slice(start, start + Number(params.get("limit"))) } });
  });
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  await page.route("**/api/tracks/0/split-release**", async route => {
    if (route.request().url().endsWith("/preview")) return route.fulfill({ json: {
      split_revision: "r", extracted_bindings: [splitAlias], remaining_bindings: [splitOriginal],
      recording_group_effect: { auto_fallbacks: [], redirected_fallbacks: [] },
      reviews_effect: [], playlists_effect: [], warnings: [],
      likes_effect: { original_liked: true, extracted_liked: false, remaining_providers: ["spotify"],
        extracted_providers: [], projected_adds: [], projected_removes: [] },
    } });
    await blocked;
    return route.fulfill({ json: { new_canonical_id: "new" } });
  });
  await page.reload();
  await chooseType(page, "Split Releases (26)");
  const first = page.locator(".split-card").first();
  await button(first, "Separate").click();
  await first.getByRole("checkbox", { name: /alt/ }).check();
  await button(first, "Preview split").click();
  await button(first, "Confirm separation").click();
  await button(page, "Next").click();
  await page.getByText("Song 25", { exact: true }).waitFor();
  release();
  await page.getByText("Song 1", { exact: true }).waitFor();
  assert.equal(await page.locator(".split-card").count(), 25);
  await allReviews(page);
  await chooseType(page, "Split Releases (25)");
});

test("An edition conflict shows the displayed pair separately from a third binding", async t => {
  const { page } = await openApp(t, { width: 360, rows: [{
    ...review, canonical_id: "src", decision_kind: "binding_conflict", research: null,
    candidates: [{ ...spotify, canonical_id: "owner", requires_alias_link: true },
      { ...youtube, canonical_id: "owner", requires_alias_link: true,
      tracklist_verdict: "different", source_track_count: 8, candidate_track_count: 6,
      mixed_release: { position: 4, track_count: 8, other_provider: "apple", other_count: 6 } }],
  }] });
  await page.getByText("Which edition owns this copy?").waitFor();
  await page.getByText(/Both copies are track 4 of 8.*Apple Music binding has 6 tracks/).waitFor();
  assert.equal(await page.getByText(/Different tracklist/).count(), 0);
  assert.equal(await button(page.getByRole("group", { name: "Recording decision" }), "Bind").count(), 0);
});

test("an already linked copy sits under the source, and the real choice becomes candidate 1", async t => {
  const recording_group = { group_id: "group" };
  const own = { ...apple, canonical_id: "own", source_type: "upload", recording_group, requires_alias_link: true,
    album: "Windmill Century", comparison_reason: "A fill-in requires active streaming catalog recordings." };
  const { page, actions } = await openApp(t, { rows: [{ ...review, source_track: spotify, recording_group, canonical_id: "src",
    choice_revision: "shown", target_provider: "apple", research: null, decision_kind: "bind_release",
    candidates: [own, { ...apple, catalog_id: "456", canonical_id: null, album: "Same album" }] }] });
  const linked = page.getByRole("group", { name: "Already linked" });
  await linked.getByText("Windmill Century").waitFor();
  assert.equal(await linked.getByRole("button", { name: /^(Bind|Link|Use this)/ }).count(), 0);
  assert.equal(await page.getByText(/fill-in requires/).count(), 0);
  const source = await page.getByText("Source", { exact: true }).boundingBox();
  const own_box = await linked.boundingBox();
  const choice = page.getByRole("group", { name: "Candidate 1" });
  const right = await choice.boundingBox();
  assert.ok(own_box.y > source.y && Math.abs(own_box.x - right.x) > 100 && own_box.x < right.x);
  await choice.getByText("Same album").waitFor();
  assert.equal(await page.getByRole("group", { name: "Candidate 2" }).count(), 0);
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(choice, "Bind").click();
  assert.equal((await request).postDataJSON().target_catalog_id, "456");
  assert.deepEqual(actions, ["merge"]);
});

test("an album button answers all its songs in one request", async t => {
  const rows = [1, 2, 3].map(n => ({ ...review, review_id: "r" + n, canonical_id: "s" + n, choice_revision: "v" + n, target_provider: "apple",
    research: null, decision_kind: "bind_release", source_track: { ...spotify, title: "Part " + n, album: "Suite", duration_ms: 60000 * n },
    candidates: [{ ...apple, title: "Part " + n, catalog_id: "c" + n, album_id: "a1", album: "Suite", canonical_id: null, duration_ms: 60000 * n + 400 }] }));
  const { page } = await openApp(t, { rows });
  await page.locator('[data-review-id="r2"]').waitFor();
  assert.equal(await button(page, "Bind all 3 on this album").count(), 3);
  assert.equal(await button(page, "Link all 3 on this album").count(), 0);
  const request = page.waitForRequest("**/api/reviews/batch-resolve");
  await button(page.locator('[data-review-id="r2"]'), "Bind all 3 on this album").click();
  assert.deepEqual((await request).postDataJSON().items.map(i => [i.review_id, i.action, i.target_catalog_id, i.expected_choice_revision]),
    [["r1", "merge", "c1", "v1"], ["r2", "merge", "c2", "v2"], ["r3", "merge", "c3", "v3"]]);
  await page.locator("[data-review-id]").first().waitFor({ state: "detached" });
});

test("a same-title edition with other lengths can only be linked, one saved answer per song", async t => {
  const rows = [1, 2].map(n => ({ ...review, review_id: "r" + n, canonical_id: "s" + n, choice_revision: "v" + n, target_provider: "apple",
    research: null, decision_kind: "bind_release", source_track: { ...spotify, title: "Part " + n, album: "Suite", isrc: "CODE" + n, duration_ms: 60000 * n },
    candidates: [{ ...apple, title: "Part " + n, catalog_id: "c" + n, album_id: "a1", album: "Suite", isrc: "CODE" + n, canonical_id: null,
      duration_ms: 60000 * n + 1450, manual_link_available: true }] }));
  const { page } = await openApp(t, { rows });
  const saved = [];
  await page.route("**/api/reviews/*/resolve", route => {
    const id = new URL(route.request().url()).pathname.split("/")[3];
    saved.push([id, route.request().postDataJSON()]);
    return id === "r1" ? route.fulfill({ json: { review_id: id } }) : route.fulfill({ status: 409, json: { detail: "Changed meanwhile." } });
  });
  await page.locator('[data-review-id="r2"]').waitFor();
  assert.equal(await button(page, "Bind all 2 on this album").count(), 0);
  await button(page.locator('[data-review-id="r1"]'), "Link all 2 on this album").click();
  await page.locator('[data-review-id="r1"]').waitFor({ state: "detached" });
  await page.getByText(/Changed meanwhile/).waitFor();
  assert.deepEqual(saved.map(([id, body]) => [id, body.action, body.manual_release_choice, body.target_catalog_id, body.expected_choice_revision]),
    [["r1", "link_alias", true, "c1", "v1"], ["r2", "link_alias", true, "c2", "v2"]]);
  assert.equal(await page.locator('[data-review-id="r2"]').count(), 1);
});

test("a linked choice can confirm its fill-in only through its explicit button", async t => {
  const recording_group = { group_id: "group" };
  const candidate = { ...spotify, canonical_id: "sibling", recording_group, requires_alias_link: true };
  const base = { ...review, recording_group, reason: "album", decision_kind: "link_group",
    choice_revision: "shown", canonical_id: "src", target_provider: "spotify", research: null };
  const rows = [
    { ...base, candidates: [{ ...candidate, link_fallback: "confirm" }] },
    { ...base, review_id: "r2", candidates: [{ ...candidate, link_fallback: "set" }] },
    { ...base, review_id: "r3", candidates: [{ ...candidate, comparison_reason: "A catalog hold blocks this fill-in." }] },
  ];
  const { page, actions } = await openApp(t, { rows });
  const card = page.locator('[data-review-id="r1"]');
  await card.getByText(/Already linked/).waitFor();
  assert.equal(await button(page, "Use this on Spotify").count(), 2);
  assert.equal(await button(page.locator('[data-review-id="r3"]'), "Use this on Spotify").count(), 0);
  assert.equal(await page.getByText("No other matches. You can skip this one.").count(), 3);
  assert.equal(await button(page, "Separate").count(), 0);
  assert.equal(await button(page, "Bind").count(), 0);
  await card.getByRole("checkbox").check();
  await button(page, "Skip (1)").waitFor();
  assert.equal(await button(page, "Separate (1)").count(), 0);
  assert.equal(await button(page, "Link candidate 1 (1)").count(), 0);
  const request = page.waitForRequest("**/api/reviews/r1/resolve");
  await button(card, "Use this on Spotify").click();
  assert.deepEqual((await request).postDataJSON(), {
    action: "link_alias", target_canonical_id: "sibling", target_provider: "spotify",
    target_catalog_id: "abc123", expected_choice_revision: "shown",
  });
  assert.deepEqual(actions, ["link_alias"]);
});
