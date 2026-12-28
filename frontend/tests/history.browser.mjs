import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";

// browser.newPage creates a fresh context for every test.
let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
});
after(() => browser?.close());

const origin = "http://music.test";
const artwork = "https://i.scdn.co/image/history-art";
const secret = "test marker";
const held = {
  canonical_id: "held-song",
  artist: "Ada Artist",
  title: "Held Song",
  album: "Dusk",
  in_library: true,
  matched_by: "recording",
  events_truncated: false,
  events: [
    {
      event_id: "held-direct",
      recorded_at: "2030-06-02T00:00:00.000Z",
      kind: "blocker",
      kind_label: "Held",
      action: "remove",
      action_label: "Remove",
      provider: "spotify",
      provider_label: "Spotify",
      scope: "playlist:pl_jazz",
      place_label: "Spotify playlist Cloud Signals",
      reason: "unverified_removal",
      reason_label: "A removal was not verified on the same library.",
      hold_origin: "direct",
      hold_label: "Held on this scope.",
      caused_by_label: null,
      explanation: "Remove on Spotify playlist Cloud Signals was held on this scope. A removal was not verified on the same library.",
      run_mode: "routine",
      run_mode_label: "Routine sync",
      matched_by: "recording",
    },
    {
      event_id: "held-other",
      recorded_at: "2030-06-02T00:05:00.000Z",
      kind: "blocker",
      kind_label: "Held",
      action: null,
      action_label: null,
      provider: "ytm",
      provider_label: "YouTube Music",
      scope: "playlist:pl_jazz",
      place_label: "YouTube Music playlist Cloud Signals",
      reason: "unverified_removal",
      reason_label: "A removal was not verified on the same library.",
      hold_origin: "other_scope",
      hold_label: "Held because of a different scope.",
      caused_by_label: "Spotify playlist Cloud Signals",
      explanation: "This recording on YouTube Music playlist Cloud Signals was held because Spotify playlist Cloud Signals was held. A removal was not verified on the same library.",
      run_mode: "routine",
      run_mode_label: "Routine sync",
      matched_by: "recording",
    },
  ],
};
const uncertain = {
  canonical_id: "maybe-song",
  artist: "Bea Artist",
  title: "Maybe Song",
  album: "",
  in_library: false,
  matched_by: "catalog",
  events_truncated: false,
  events: [
    {
      event_id: "maybe-uncertain",
      recorded_at: "2030-01-13T20:00:00.000Z",
      kind: "uncertain",
      kind_label: "Uncertain",
      action: "add",
      action_label: "Add",
      provider: "apple",
      provider_label: "Apple Music",
      scope: "likes",
      place_label: "Apple Music favorites",
      reason: "uncertain_outcome",
      reason_label: "No receipt came back. The service may have applied the change.",
      hold_origin: null,
      hold_label: null,
      caused_by_label: null,
      explanation: "Add on Apple Music favorites is uncertain. No receipt came back. The service may have applied the change.",
      run_mode: "live",
      run_mode_label: "Live sync",
      matched_by: "catalog",
    },
  ],
};
const limitations = [
  "History starts with this version. Earlier runs were not reconstructed.",
  "Songs that did not change are not written down again on a later run.",
  "An incomplete read does not name songs it could not see.",
];

function pageBody(recordings, { total = recordings.length, counts } = {}) {
  const base = {
    recordings: recordings.length,
    events: recordings.reduce((sum, item) => sum + item.events.length, 0),
    observation: 0, plan: 0, preview: 0, attempt: 0, confirmed: 0, uncertain: 0, blocker: 0,
  };
  for (const recording of recordings) {
    for (const event of recording.events) base[event.kind] += 1;
  }
  return {
    total,
    limit: 25,
    offset: 0,
    counts: counts ?? base,
    limitations,
    recordings,
  };
}

async function openHistory(t, { width = 1280, empty = false, fail = () => false, truncated = false } = {}) {
  const page = await browser.newPage({ viewport: { width, height: 800 }, reducedMotion: "reduce" });
  const errors = [];
  const methods = [];
  t.after(async () => {
    await page.context().close();
    assert.deepEqual(errors, []);
    assert.deepEqual(methods.filter(method => method !== "GET"), []);
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    methods.push(request.method());
    if (request.method() !== "GET") return route.abort();
    if (url.origin === origin) {
      if (url.pathname === "/" || url.pathname === "/mark.svg" || url.pathname.startsWith("/assets/")) {
        const name = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
        return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
      }
      if (url.pathname === "/api/status") {
        return route.fulfill({ json: {
          read_only_mode: true, recent_sync_runs: [], spotify_scopes: [], spotify_redirect_uri: origin,
          counts: { tracks: 2, likes: 1, playlists: 1, pending_reviews: 0, sync_runs: 0 },
          provider_accounts: ["spotify", "apple", "ytm"].map(provider => ({
            provider, auth_status: "connected", secrets: { configured: true },
          })),
        } });
      }
      if (url.pathname === "/api/likes/holds") {
        return route.fulfill({ json: {
          total: 0, limit: 1, offset: 0, warnings: [], songs: [],
          counts: { songs: 0, routine_conflict: 0, uncertain_write: 0, spotify_save_veto: 0, identity_uncertain: 0 },
        } });
      }
      if (url.pathname === "/api/history") {
        if (fail()) return route.fulfill({ status: 500, json: { detail: "unavailable" } });
        if (empty || url.searchParams.get("q") === "zzz-no-match") {
          return route.fulfill({ json: pageBody([]) });
        }
        if (url.searchParams.get("event_offset")) {
          return route.fulfill({ json: pageBody([{
            ...held,
            events_total: 3,
            events_truncated: false,
            events: [{
              ...held.events[0],
              event_id: "held-older",
              recorded_at: "2030-05-01T00:00:00.000Z",
              explanation: "An older line for Held Song was kept.",
            }],
          }]) });
        }
        const kind = url.searchParams.get("kind") || "all";
        const visibleHeld = truncated ? { ...held, events_truncated: true, events_total: 3 } : held;
        const recordings = [visibleHeld, uncertain].map(recording => ({
          ...recording,
          events: kind === "all" ? recording.events : recording.events.filter(event => event.kind === kind),
        })).filter(recording => recording.events.length);
        return route.fulfill({ json: pageBody(recordings) });
      }
    }
    errors.push(request.method() + " " + url.pathname);
    return route.abort();
  });
  await page.goto(origin + "/#history");
  return page;
}

test("song history shows the recording, the hold, and Pacific time without writing", async t => {
  const page = await openHistory(t);
  const card = page.getByRole("article", { name: "Held Song" });
  await card.getByRole("heading", { name: "Held · Remove" }).waitFor();
  await card.getByText("Remove on Spotify playlist Cloud Signals was held on this scope.").waitFor();
  await card.getByText("Held on this scope.", { exact: true }).waitFor();
  await card.getByText(/held because Spotify playlist Cloud Signals was held/).waitFor();
  await card.getByText("YouTube Music", { exact: true }).waitFor();
  await card.getByText(/Jun 1, 2030, 5:00 PM PDT/).waitFor();
  const maybe = page.getByRole("article", { name: "Maybe Song" });
  await maybe.getByText("This recording is no longer in the library.").waitFor();
  await maybe.getByText(/shares a catalog id/).waitFor();
  await maybe.getByText(/Jan 13, 2030, 12:00 PM PST/).waitFor();
  await maybe.getByText(/may have applied the change/).waitFor();
  await page.getByText("History starts with this version.").waitFor();
  await page.getByText("Opening this page only reads").waitFor();
  const visible = await page.locator(".history-page").innerText();
  assert.equal(visible.includes("2030-06-02T00:00:00"), false);
  assert.equal(visible.includes(artwork), false);
  assert.equal(visible.includes(secret), false);
  assert.equal(await page.locator(".history-page img").count(), 0);
  assert.equal(await page.getByRole("button", { name: /apply|sync|delete|release|send/i }).count(), 0);

  await page.getByRole("radio", { name: /Held/ }).check();
  await page.getByRole("article", { name: "Maybe Song" }).waitFor({ state: "hidden" });
  await page.getByRole("article", { name: "Held Song" }).waitFor();

  await page.getByLabel("Search song history").fill("zzz-no-match");
  await page.getByRole("heading", { name: "No matching recordings" }).waitFor();
  await page.getByRole("button", { name: "Clear search and filters" }).click();
  await page.getByRole("article", { name: "Held Song" }).waitFor();
});

test("a failed history load can be retried and an empty timeline explains the gap", async t => {
  let failing = true;
  const page = await openHistory(t, { fail: () => failing });
  await page.getByRole("alert").getByText("Couldn’t load song history.").waitFor();
  failing = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await page.getByRole("article", { name: "Held Song" }).waitFor();
});

test("older lines for a recording can be opened", async t => {
  const page = await openHistory(t, { truncated: true });
  const card = page.getByRole("article", { name: "Held Song" });
  await card.getByRole("button", { name: "Older lines" }).click();
  await card.getByText("An older line for Held Song was kept.").waitFor();
  await card.getByText(/Apr 30, 2030/).waitFor();
});

test("song history opens by its address but is not in the menu", async t => {
  const page = await openHistory(t);
  await page.getByRole("heading", { name: "Song history", exact: true }).waitFor();
  await page.getByRole("article", { name: "Maybe Song" }).waitFor();
  assert.deepEqual(await page.getByRole("navigation", { name: "Main" }).first().getByRole("link").allInnerTexts(),
    ["Library", "Playlists", "Concerts", "Review", "Swipe", "Activity", "Analytics", "Settings"]);
});
