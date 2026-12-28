import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";

const origin = "http://music.test";
const services = ["spotify", "apple", "ytm"];
const catalogId = "catalog-" + "abc123".repeat(12);
const artwork = "https://i.scdn.co/image/hold-art";
const overlap = {
  canonical_id: "overlap",
  artist: "Ada Artist",
  title: "Overlap Title",
  source_type: "upload",
  album: "Overlap Album",
  artwork_url: artwork,
  in_library: true,
  liked: true,
  identity_uncertain: true,
  holds: [
    {
      kind: "routine_conflict",
      provider: "apple",
      scope: "likes",
      gain_captured_at: "2026-04-01T00:00:00Z",
      reason: "The capture time is when that checkpoint was saved, not when the Like was added.",
      guidance: "Because this gain is still tied to the Apple Music favorites checkpoint, that sync can also end the hold when a fresh read of that list shows the song and the checkpoint still does not contain it. A read-only preview does not release it either.",
    },
    {
      kind: "uncertain_write",
      provider: "spotify",
      scope: "likes",
      action: "add",
      role: "requested",
      run_id: "run-overlap",
      catalog_id: catalogId,
      library_item_id: "spot-lib",
      requested_canonical_id: "overlap",
      unresolved_catalog: true,
      identity_uncertain: true,
      aliases: [{
        canonical_id: "stored-alias", artist: "Bea Artist", title: "Alias Title", in_library: true,
        source_type: "catalog",
      }, {
        canonical_id: "missing-alias", artist: "", title: "", in_library: false, source_type: null,
      }],
      reason: "An add on Spotify Liked songs may have reached the service without a receipt.",
      guidance: "This page does not send, cancel, or override it.",
    },
    {
      kind: "spotify_save_veto",
      provider: "spotify",
      scope: "likes",
      action: "remove",
      persistence: "provisional_and_live",
      saved_at: "2026-06-02T00:00:00Z",
      save_time_unreadable: false,
      reason: "Only removal from Spotify is blocked.",
      guidance: "Sync will not remove this song from Spotify. Other services can still change. This page does not release the hold or contact Spotify.",
    },
  ],
};
const plain = {
  canonical_id: "plain-conflict",
  artist: "Dee Artist",
  title: "Plain Title",
  source_type: "local",
  album: "",
  artwork_url: null,
  in_library: true,
  liked: false,
  identity_uncertain: false,
  holds: [{
    kind: "routine_conflict",
    provider: null,
    scope: null,
    gain_captured_at: null,
    reason: "No checkpoint is stored for that gain.",
    guidance: "No checkpoint is stored for this gain, so seeing the song on a later read does not end the hold. A read-only preview does not release it either.",
  }],
};
const timeSongs = [
  {
    canonical_id: "omitted-time",
    artist: "Ann Artist",
    title: "Omitted Time",
    album: "",
    artwork_url: "https://is1-ssl.mzstatic.com/image/thumb/omitted.jpg",
    in_library: true,
    liked: true,
    identity_uncertain: false,
    holds: [
      {
        kind: "routine_conflict",
        provider: "ytm",
        scope: "likes",
        gain_captured_at: null,
        reason: "The gain is tied to the YouTube Music likes checkpoint.",
        guidance: "A fresh read of that list shows the song and the checkpoint still does not contain it.",
      },
      {
        kind: "spotify_save_veto",
        provider: "spotify",
        scope: "likes",
        action: "remove",
        persistence: "live",
        saved_at: null,
        save_time_unreadable: false,
        reason: "Only removal from Spotify is blocked.",
        guidance: "Other services can still change.",
      },
    ],
  },
  {
    canonical_id: "invalid-time",
    artist: "Bea Artist",
    title: "Invalid Time",
    album: "",
    artwork_url: null,
    in_library: true,
    liked: false,
    identity_uncertain: false,
    holds: [
      {
        kind: "routine_conflict",
        provider: null,
        scope: null,
        gain_captured_at: "not-a-time",
        reason: "A checkpoint time is stored, but it is not a complete instant, so it is not shown.",
        guidance: "Seeing the song on a later read does not end the hold.",
      },
      {
        kind: "spotify_save_veto",
        provider: "spotify",
        scope: "likes",
        action: "remove",
        persistence: "live",
        saved_at: "yesterday",
        save_time_unreadable: true,
        reason: "A save time is stored, but it is not a complete instant, so it is not shown.",
        guidance: "Other services can still change.",
      },
    ],
  },
];
const songs = [overlap, plain];

function holdsBody(url, source = songs) {
  const kind = url.searchParams.get("kind") || "all";
  const query = (url.searchParams.get("q") || "").toLowerCase();
  const limit = Number(url.searchParams.get("limit") || "25");
  const offset = Number(url.searchParams.get("offset") || "0");
  const searched = source.filter(song => !query || JSON.stringify(song).toLowerCase().includes(query));
  const counts = {
    songs: searched.length,
    routine_conflict: searched.filter(song => song.holds.some(hold => hold.kind === "routine_conflict")).length,
    uncertain_write: searched.filter(song => song.holds.some(hold => hold.kind === "uncertain_write")).length,
    spotify_save_veto: searched.filter(song => song.holds.some(hold => hold.kind === "spotify_save_veto")).length,
    identity_uncertain: searched.filter(song => song.identity_uncertain).length,
  };
  const picked = kind === "all" ? searched : searched.filter(song => song.holds.some(hold => hold.kind === kind));
  return {
    total: picked.length,
    limit,
    offset,
    counts,
    warnings: ["Spotify's provisional save-time veto could not be read. Other holds are still listed."],
    songs: picked.slice(offset, offset + limit),
  };
}

async function openHolds(t, { width = 1280, empty = false, fail = () => false, source = songs, warnings = null } = {}) {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  const page = await browser.newPage({ viewport: { width, height: 800 }, reducedMotion: "reduce" });
  const errors = [];
  t.after(async () => {
    await browser.close();
    assert.deepEqual(errors, []);
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === origin && request.method() === "GET") {
      if (url.pathname === "/" || url.pathname === "/mark.svg" || url.pathname.startsWith("/assets/")) {
        const name = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
        return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
      }
      if (url.pathname === "/api/status") {
        return route.fulfill({ json: {
          read_only_mode: true, recent_sync_runs: [], spotify_scopes: [], spotify_redirect_uri: origin,
          counts: { tracks: 2, likes: 1, playlists: 0, pending_reviews: 0, sync_runs: 0 },
          provider_accounts: services.map(provider => ({
            provider, auth_status: "connected", secrets: { configured: true },
          })),
        } });
      }
      if (url.pathname === "/api/likes/holds") {
        if (fail()) return route.fulfill({ status: 500, json: { detail: "unavailable" } });
        if (empty) {
          return route.fulfill({ json: {
            total: 0, limit: 25, offset: 0, warnings: warnings ?? [], songs: [],
            counts: {
              songs: 0, routine_conflict: 0, uncertain_write: 0, spotify_save_veto: 0, identity_uncertain: 0,
            },
          } });
        }
        const body = holdsBody(url, source);
        if (warnings !== null) body.warnings = warnings;
        return route.fulfill({ json: body });
      }
      if (url.pathname === "/api/audit/tracks") {
        return route.fulfill({ json: { total: 0, offset: 0, limit: 50, tracks: [] } });
      }
      if (url.pathname === "/api/clean-ups") return route.fulfill({ json: { cards: [] } });
      if (url.pathname === "/api/reviews") {
        return route.fulfill({ json: { reviews: [], total: 0, counts_by_decision: {}, counts_by_confidence: {} } });
      }
    }
    errors.push(request.method() + " " + url.pathname);
    return route.abort();
  });
  await page.goto(origin + "/#review/holds");
  return page;
}

test("source badges identify each held song and other recording with local metadata", async t => {
  const missing = {
    ...plain, canonical_id: "missing", artist: "", title: "", in_library: false, source_type: null, liked: null,
  };
  const page = await openHolds(t, { source: [...songs, missing] });
  const card = page.getByRole("article", { name: "Overlap Title" });
  await card.locator(".hold-heading").getByText("Uploaded", { exact: true }).waitFor();
  const aliases = card.getByRole("listitem");
  await aliases.filter({ hasText: "Alias Title" }).getByText("Catalog", { exact: true }).waitFor();
  await page.getByRole("article", { name: "Plain Title" }).getByText("Local", { exact: true }).waitFor();
  const missingSong = page.getByRole("article", { name: "Untitled recording" });
  const missingAlias = aliases.filter({ hasText: "missing-alias" });
  for (const record of [missingSong, missingAlias]) {
    await record.waitFor();
    assert.equal(await record.getByText(/^(Uploaded|Catalog|Local)$/).count(), 0);
  }
});

test("overlapping holds stay visible while filtering, searching, and opening the Library", async t => {
  const page = await openHolds(t);
  const overlapCard = page.getByRole("article", { name: "Overlap Title" });
  await overlapCard.getByRole("heading", { name: "Conflicting copies" }).waitFor();
  await overlapCard.getByRole("heading", { name: "Interrupted change" }).waitFor();
  await overlapCard.getByRole("heading", { name: "Spotify save time" }).waitFor();
  await overlapCard.getByText("Identity uncertain").waitFor();
  await overlapCard.getByText("Alias Title").waitFor();
  await overlapCard.getByText("Blocked action").waitFor();
  await overlapCard.getByText(catalogId).waitFor();
  await page.getByText("This page does not release the hold or contact Spotify.").waitFor();
  await page.getByText(/blocks removing the song from Spotify only/).waitFor();
  await page.getByText(/not when the Like was added/).waitFor();
  await overlapCard.getByText("Checkpoint captured", { exact: true }).waitFor();
  await overlapCard.getByText(/Mar 31, 2026, 5:00 PM PDT/).waitFor();
  await overlapCard.getByText("Save time", { exact: true }).waitFor();
  await overlapCard.getByText(/Jun 1, 2026, 5:00 PM PDT/).waitFor();
  await overlapCard.getByText(/fresh read of that list shows the song/).waitFor();
  const plainCard = page.getByRole("article", { name: "Plain Title" });
  await plainCard.getByText(/later read does not end the hold/).waitFor();
  assert.equal(/no longer|is gone/i.test(await plainCard.innerText()), false);
  await page.getByText(/Other services can still change/).waitFor();
  const visible = await overlapCard.innerText();
  assert.equal(visible.includes("2026-04-01T00:00:00Z"), false);
  assert.equal(visible.includes("2026-06-02T00:00:00Z"), false);
  assert.equal(visible.split("Mar 31, 2026").length, 2);
  assert.equal(visible.split("Jun 1, 2026").length, 2);
  assert.equal(visible.includes(artwork), false);
  assert.equal(await page.locator(".holds-page img").count(), 0);
  assert.equal(await page.locator(".hold-mark").count(), 2);
  await page.getByRole("status").getByText(/provisional save-time veto could not be read/).waitFor();
  assert.equal(await page.locator(".holds-page").getByRole("button", { name: /release|override|unhold/i }).count(), 0);
  assert.equal(await page.getByText(/stay unchanged|leaving it unchanged|leaving them unchanged/i).count(), 0);

  await page.getByRole("radio", { name: /Spotify save times/ }).check();
  await page.getByText("Other holds on these songs stay visible.").waitFor();
  await overlapCard.getByRole("heading", { name: "Conflicting copies" }).waitFor();
  await page.getByRole("article", { name: "Plain Title" }).waitFor({ state: "hidden" });

  await page.getByLabel("Search reviews").fill("zzz-no-match");
  await page.getByRole("heading", { name: "No matching songs" }).waitFor();
  await page.getByRole("button", { name: "Clear search and filters" }).click();
  await page.getByRole("article", { name: "Plain Title" }).waitFor();

  await page.getByRole("link", { name: "Library", exact: true }).click();
  await page.getByRole("link", { name: /2 songs are held\. See which Likes change sync is blocking/ }).click();
  await page.getByRole("region", { name: "Likes holds" }).waitFor();
});

test("a failed holds load can be retried", async t => {
  let failing = true;
  const page = await openHolds(t, { fail: () => failing });
  await page.getByRole("alert").getByText("Couldn’t load Likes holds.").waitFor();
  failing = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await page.getByRole("article", { name: "Overlap Title" }).waitFor();
  assert.equal(await page.locator(".holds-page").getByRole("button", { name: /release|override|unhold/i }).count(), 0);
});

test("no holds has an empty state", async t => {
  const page = await openHolds(t, { empty: true });
  await page.getByRole("heading", { name: "No songs are held" }).waitFor();
  assert.equal(await page.getByRole("article").count(), 0);
  await page.getByText(/not waiting on a conflicting Like/).waitFor();
});

test("warnings with no records are not an all-clear", async t => {
  const page = await openHolds(t, {
    empty: true,
    warnings: ["Spotify's provisional save-time veto could not be read. Other holds are still listed."],
  });
  await page.getByRole("status").getByText(/provisional save-time veto could not be read/).waitFor();
  await page.getByRole("heading", { name: "Holds could not be fully checked" }).waitFor();
  await page.getByText(/not a confirmation that nothing is held/).waitFor();
  assert.equal(await page.getByRole("heading", { name: "No songs are held" }).count(), 0);
  assert.equal(await page.getByText(/not waiting on a conflicting Like/).count(), 0);
  assert.equal(await page.locator(".holds-page img").count(), 0);
});

test("omitted and invalid times are not shown, including an external artwork URL", async t => {
  const page = await openHolds(t, { source: timeSongs, warnings: [] });
  const omitted = page.getByRole("article", { name: "Omitted Time" });
  const invalid = page.getByRole("article", { name: "Invalid Time" });
  await omitted.getByText(/fresh read of that list shows the song/).waitFor();
  await omitted.getByText(/Other services can still change/).waitFor();
  await invalid.getByText(/later read does not end the hold/).waitFor();
  await invalid.getByText(/not a complete instant/).first().waitFor();
  assert.equal(await page.getByText("Checkpoint captured", { exact: true }).count(), 0);
  assert.equal(await page.getByText("Save time", { exact: true }).count(), 0);
  assert.equal(await page.getByText("not-a-time").count(), 0);
  assert.equal(await page.getByText("yesterday").count(), 0);
  assert.equal(await page.locator(".holds-page img").count(), 0);
  assert.equal(await page.locator(".hold-mark").count(), 2);
});

test("holds stay readable on a narrow screen", async t => {
  const page = await openHolds(t, { width: 320 });
  await page.getByRole("region", { name: "Likes holds" }).waitFor();
  await page.getByText(catalogId).waitFor();
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 320);
  await page.getByRole("radio", { name: /Interrupted changes/ }).check();
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 320);
});

test("a shared Like can be resolved for the chosen release after confirmation", async t => {
  const hold = {
    kind: "shared_like", provider: "spotify", scope: "likes", catalog_id: "shared",
    canonical_ids: ["overlap", "plain"], hold_revision: "first", reason: "Shared Like missing from Spotify.",
    guidance: "Choose one release to keep liked, or unlike all releases.",
  };
  const source = [overlap, plain].map(song => ({ ...song, holds: [hold] }));
  const page = await openHolds(t, { source, warnings: [] });
  const requests = [];
  await page.route("**/api/holds/shared-like/resolve", route => {
    requests.push(route.request().postDataJSON());
    source.length = 0;
    return route.fulfill({ json: { resolved: true } });
  });
  const card = page.getByRole("article", { name: "Overlap Title" });
  page.once("dialog", dialog => dialog.dismiss());
  await card.getByRole("button", { name: "Unlike all" }).click();
  assert.deepEqual(requests, []);
  page.once("dialog", dialog => dialog.accept());
  await card.getByRole("button", { name: "Keep only this release" }).click();
  await page.getByRole("heading", { name: "No songs are held" }).waitFor();
  assert.deepEqual(requests, [{
    provider: "spotify", scope: "likes", catalog_id: "shared", canonical_ids: hold.canonical_ids,
    action: "keep_one", keep_canonical_id: "overlap", expected_hold_revision: "first",
  }]);
});

test("a changed shared Like refreshes after a conflict and requires a new choice", async t => {
  const hold = {
    kind: "shared_like", provider: "spotify", scope: "likes", catalog_id: "shared",
    canonical_ids: ["overlap", "plain"], hold_revision: "old", reason: "Shared Like missing.",
    guidance: "Choose one release to keep liked, or unlike all releases.",
  };
  const source = [{ ...overlap, holds: [hold] }];
  const page = await openHolds(t, { source, warnings: [] });
  const revisions = [];
  await page.route("**/api/holds/shared-like/resolve", route => {
    revisions.push(route.request().postDataJSON().expected_hold_revision);
    if (revisions.length === 1) {
      hold.hold_revision = "new";
      hold.reason = "Changed shared Like.";
      return route.fulfill({ status: 409, json: { detail: "Refresh this hold." } });
    }
    source.length = 0;
    return route.fulfill({ json: { resolved: true } });
  });
  const action = page.getByRole("button", { name: "Unlike all" });
  page.once("dialog", dialog => dialog.accept());
  await action.click();
  await page.getByText("Changed shared Like.").waitFor();
  assert.deepEqual(revisions, ["old"]);
  page.once("dialog", dialog => dialog.accept());
  await action.click();
  await page.getByRole("heading", { name: "No songs are held" }).waitFor();
  assert.deepEqual(revisions, ["old", "new"]);
});
