import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";

const dist = fileURLToPath(new URL("../dist-demo/", import.meta.url));
let browser;
before(async () => {
  if (!existsSync(dist + "index.html")) execFileSync("npm", ["run", "build:demo"]);
  browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
});
after(() => browser?.close());

for (const [width, height] of [[390,844], [1280,800]]) test(`Static demo at ${width}`, async t => {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: "reduce" });
  page.setDefaultTimeout(5500);
  const errors = [];
  t.after(async () => {
    await page.context().close();
    assert.deepEqual(errors, []);
  });
  page.on("console", msg => { if (msg.type() === "error") errors.push(msg.text()); });
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(() => {
    addEventListener("demo-unhandled", e => console.error("Unhandled API", e.detail));
  });
  const root = "https://demo.invalid" + (width === 390 ? "/music/" : "/");
  page.on("popup", popup => errors.push(popup.url()));
  await page.context().route("**/*", route => {
    const url = route.request().url();
    const file = url.slice(root.length) || "index.html";
    if (url.startsWith(root) && /^(index\.html|mark\.svg|assets\/[\w.-]+)$/.test(file)) {
      return route.fulfill({ path: dist + file });
    }
    errors.push(url);
    return route.abort();
  });
  const button = name => page.getByRole("button", { name, exact: typeof name === "string" });
  async function count(pageName, expected) {
    const badge = page.locator(`nav:visible a[href="#${pageName}"] .pending-count`);
    await badge.filter({ hasText: new RegExp(`^${expected}$`) }).waitFor();
  }
  async function layout(hash) {
    await page.evaluate(() => document.fonts.ready);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width, hash);
    assert.deepEqual(errors, []);
  }
  async function open(hash, selector) {
    await page.evaluate(hash => { location.hash = hash; }, hash);
    await page.locator(selector).first().waitFor();
    await layout(hash);
  }
  async function shot(name) {
    if (process.env.DEMO_SHOTS) await page.screenshot({ path: `${process.env.DEMO_SHOTS}/${name}-${width}.png`, animations:"disabled" });
  }

  await page.goto(root);
  await page.locator(".track-list img").first().waitFor();
  await layout("library");
  await count("review", 11);
  await count("swipe", 12);
  const policy = await page.locator('meta[http-equiv="Content-Security-Policy"]').getAttribute("content");
  assert.match(policy, /default-src 'none'/);
  assert.match(policy, /media-src blob:/);
  await shot("library-dark");
  assert.match(await page.getByRole("link", { name: "Fork it with your agent" }).getAttribute("href"), /^https:\/\/github\.com\//);
  assert.equal(await page.getByRole("link", { name: "Buy me a coffee" }).getAttribute("href"), "https://buymeacoffee.com/lichliter");
  await button("Switch to light mode").click();
  await shot("library-light");
  await page.evaluate(() => { location.hash = "review/research"; });
  await page.getByText("Live at the Marigold Lift", {exact: false}).first().waitFor();
  await layout("review/research");
  await shot("review-light");
  await open("overview/liked", ".track-list");
  await button("Next page").click();
  await page.locator("ol[start='51']").waitFor();
  const search = page.getByLabel("Search library");
  await search.fill("Ada Paperbell");
  await page.locator(".track-count").filter({hasText:/^3$/}).waitFor();
  await button("Clear search").click();
  await page.getByText("99", { exact:true }).first().waitFor();
  await button("Filter tracks").click();
  await page.getByLabel("Music service", { exact:true }).click();
  await page.getByRole("option", { name:"YouTube uploads" }).click();
  await button("Done").click();
  await page.locator(".track-list .song-badges").first().waitFor();
  await page.getByRole("button",{name:"YouTube uploads"}).click();
  await button("Grid view").click();
  await page.locator(".track-grid .song-title").first().click();
  for (const name of ["Spotify", "Apple Music", "YouTube Music"]) {
    await button(new RegExp("^Preview .* on " + name + "$")).click();
    await page.waitForFunction(() => document.querySelector(".track-preview audio")?.currentTime > 0);
    assert.equal(await page.locator("iframe").count(),0);
  }
  await button("Close details").click();
  await page.locator(".song-services a").first().click();
  await page.locator(".demo-note").waitFor();
  await open("review", "[data-review-id=r34]");
  await page.locator("[data-review-id=r34]").getByRole("button",{name:"Link",exact:true}).click();
  await count("review", 10);
  await button(/^Resolved 1/).click();
  await button("Undo").click();
  await button(/^Pending /).click();
  await page.locator("[data-review-id=r34]").waitFor();
  assert.equal(await page.locator("[data-review-id]").count(),6);
  await count("review", 11);
  await page.locator("[data-review-id=r12]").getByRole("button", {name:"Bind",exact:true}).click();
  await count("review", 10);
  await open("overview", ".track-list");
  await search.fill("Sleeper to Mica");
  await page.locator(".track-count").filter({hasText:/^1$/}).waitFor();
  assert.equal(await page.locator(".track-list .song-services a").count(),2);
  await open("swipe",".swipe-card");
  await shot("swipe-light");
  assert(await page.locator("audio").evaluate(el => el.paused));
  await button("Play").click();
  await button("Pause").waitFor();
  await button("Pause").click();
  await button("Save").click();
  await page.getByText(/11 left/).waitFor();
  await count("swipe", 11);
  await button("Back").click();
  await page.getByText(/12 left/).waitFor();
  await count("swipe", 12);
  await button("Switch to dark mode").click();
  await shot("swipe-dark");
  await button("None").click();
  await page.getByText(/11 left/).waitFor();

  await open("live", ".mb-activity");
  await page.getByText(/18 songs are gone/).waitFor();
  await shot("activity-dark");
  await open("review", "[data-review-id=r2]");
  await button("Put them back").click();
  await page.getByText(/puts 18 songs back/).waitFor();
  await count("review", 9);
  await open("live", ".mb-activity");
  assert.equal(await page.getByText(/18 songs are gone/).count(),0);
  await open("review/doubles", ".double-card");
  await button("Play the copy that stays").first().click();
  await button("Pause the copy that stays").waitFor();
  await button("Keep both").first().click();
  await count("review", 8);
  await button("Undo").click();
  await page.locator(".double-card").nth(1).waitFor();
  await open("review/questions", ".rq-sections");
  await button(/^Optional 3/).click();
  await button("Unsure").first().click();
  await button(/^Answered 1/).waitFor();
  await open("review/splits", ".empty-panel");
  await open("review/item/r25", "[data-review-id=r25]");
  await open("review/holds", ".hold-list");
  page.once("dialog", dialog => dialog.accept());
  await button("Keep only this release").first().click();
  await page.getByText("No songs are held").waitFor();
  await count("review", 7);

  await open("playlists", ".mb-playlist-row");
  const mode = page.getByLabel("Sync mode for Sunday in Socks");
  await mode.click();
  await page.getByRole("option", { name:"Ignore" }).click();
  await page.locator(".mb-playlist-lock").first().waitFor();
  await page.getByRole("tab", {name:"Settings"}).click();
  await layout("playlist settings");
  await open("audit", ".report-stats");
  await open("history", ".history-card");
  await open("concerts", ".concert-row");
  await shot("concerts-dark");
  await page.locator(".concert-ticket-link").first().click();
  await page.locator(".demo-note").waitFor();
  await page.locator(".concert-chip-label").first().click();
  await page.locator(".artist-track-title").first().waitFor();
  await page.keyboard.press("Escape");
  await button("Configure sources & settings").click();
  assert.equal(await page.locator('.concert-config input[type="password"]:disabled').count(),3);
  await page.keyboard.press("Escape");
  await open("setup", ".account");
  await open("setup/spotify", '[aria-label="Client secret"]');
  assert(await page.getByLabel("Client secret").isDisabled());
  for (const id of ["apple", "ytm"]) {
    await open("setup/" + id, ".account-body");
    await page.getByText("This connector is not included.").waitFor();
    assert.equal(await page.locator(".account-body :is(input,textarea,button)").count(), 0);
  }
  await open("swipe", ".swipe-card");
  await page.getByText(/11 left/).waitFor();
  await page.goto("about:blank");
  await page.goto(root);
  await page.locator(".library-hero").waitFor();
  await count("review", 11);
  await open("swipe", ".swipe-card");
  await page.getByText(/12 left/).waitFor();
});
