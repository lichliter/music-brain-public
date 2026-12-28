import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";

test("a followed YouTube source can be selected, shown on hold and turned off", async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 320, height: 800 }, reducedMotion: "reduce" });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const origin = "http://music.test";
  const playlist = {
    playlist_id: "recap", name: "2026 Recap", sync_mode: "ignored", drift_count: 1,
    from_ytm_eligible: true, mirror_eligible: false,
    providers: ["spotify", "apple", "ytm"].map(provider => ({
      provider, is_owner: provider !== "ytm", is_collaborative: false, track_count: 20,
    })),
  };
  const changes = [];
  await page.route("**/*", route => {
    const req = route.request();
    const { origin: host, pathname } = new URL(req.url());
    if (host !== origin) return route.abort();
    if (pathname === "/" || pathname === "/mark.svg" || pathname.startsWith("/assets/")) {
      const name = pathname === "/" ? "index.html" : pathname.slice(1);
      return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
    }
    if (pathname === "/api/status") return route.fulfill({ json: {
      read_only_mode: true, recent_sync_runs: [], provider_accounts: [],
      counts: { tracks: 20, likes: 0, playlists: 1, pending_reviews: 0 },
    } });
    if (pathname === "/api/likes/holds") return route.fulfill({ json: { total: 0, counts: {} } });
    if (pathname === "/api/settings/reconciliation") return route.fulfill({ json: {
      initial_drift_policy: "union", apple_likes_mapping: "favorites", max_deletes_per_run: 25, max_delete_ratio: 0.1,
    } });
    if (pathname === "/api/audit/playlists") return route.fulfill({ json: {
      total: 1, playlists: [playlist], two_way: 0, from_ytm: Number(playlist.sync_mode === "from_ytm"),
      ignored: Number(playlist.sync_mode === "ignored"),
    } });
    if (pathname === "/api/playlists/recap" && req.method() === "PATCH") {
      changes.push(req.postDataJSON());
      playlist.sync_mode = req.postDataJSON().sync_mode;
      playlist.sync_mode_locked = true;
      return route.fulfill({ json: playlist });
    }
    errors.push(req.method() + " " + pathname);
    return route.abort();
  });

  await page.goto(origin + "/#playlists");
  const mode = page.getByRole("combobox", { name: "Sync mode for 2026 Recap" });
  await page.getByText(/uses only the YouTube playlist to update existing copies/).waitFor();
  await mode.click();
  assert.equal(await page.getByRole("option", { name: "Two-way" }).isDisabled(), true);
  await page.getByRole("option", { name: "From YouTube Music" }).click();
  await page.getByText(/1 from YouTube Music · 0 ignored/).waitFor();
  assert.equal(await mode.innerText(), "From YouTube Music");
  assert.equal(await page.evaluate(() => document.body.scrollWidth), 320);
  await page.getByRole("button", { name: /2026 Recap/ }).click();
  await page.getByText("Source · Followed").waitFor();

  playlist.from_ytm_eligible = false;
  for (const copy of playlist.providers) copy.is_owner = false;
  await page.reload();
  await page.getByText(/Automatic sync is on hold/).waitFor();
  assert.equal(await mode.innerText(), "From YouTube Music");
  await mode.click();
  await page.getByRole("option", { name: "Ignore" }).click();
  await page.getByText(/0 from YouTube Music · 1 ignored/).waitFor();
  assert.deepEqual(changes, [{ sync_mode: "from_ytm" }, { sync_mode: "ignored" }]);
  assert.deepEqual(errors, []);
});
