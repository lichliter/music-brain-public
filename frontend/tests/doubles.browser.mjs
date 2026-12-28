import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";

let browser;
before(async () => { browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH }); });
after(() => browser?.close());

const origin = "http://music.test";

/** Silence that takes the given time, as a WAV file. */
function silence(seconds) {
  const rate = 8000, bytes = seconds * rate, wav = Buffer.alloc(44 + bytes, 128);
  wav.write("RIFF", 0); wav.writeUInt32LE(36 + bytes, 4); wav.write("WAVEfmt ", 8); wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22); wav.writeUInt32LE(rate, 24); wav.writeUInt32LE(rate, 28);
  wav.writeUInt16LE(1, 32); wav.writeUInt16LE(8, 34); wav.write("data", 36); wav.writeUInt32LE(bytes, 40);
  return wav;
}

function copy(video, more = {}) {
  return { video, title: "This Is Rain", artist: "Band", seconds: 60, apple: false, playlists: {}, audio: true, ...more };
}

const CARDS = [
  { title: "This Is Rain", album: "Album", answer: null, sound: "identical", note: "The copy that stays has the higher bit rate.",
    stays: copy("war", { apple: true, playlists: { Rise: 2, Run: 1 } }), goes: copy("warB", { artist: "The Band" }) },
  { title: "Aria", album: "", answer: null, sound: null, note: null,
    stays: copy("aria", { audio: false }), goes: copy("ariaB", { audio: false }) },
  { title: "River Bell", album: "Album", answer: null, sound: "same", note: null, stays: copy("wind"), goes: copy("windB") },
];

async function open(t, { width = 1280, cards = CARDS } = {}) {
  const page = await browser.newPage({ viewport: { width, height: 800 }, reducedMotion: "reduce" });
  const errors = [], answers = [];
  t.after(async () => {
    await page.context().close();
    assert.deepEqual(errors, []);
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", error => errors.push(error.message));
  const saved = structuredClone(cards);
  await page.route("**/*", route => {
    const request = route.request();
    const { origin: host, pathname } = new URL(request.url());
    if (host === origin && request.method() === "GET") {
      if (pathname === "/" || pathname === "/mark.svg" || pathname.startsWith("/assets/")) {
        const name = pathname === "/" ? "index.html" : pathname.slice(1);
        return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
      }
      if (pathname === "/api/status") return route.fulfill({ json: {
        read_only_mode: true, recent_sync_runs: [], spotify_scopes: [], spotify_redirect_uri: origin, provider_accounts: [],
        counts: { tracks: 0, likes: 0, playlists: 0, pending_reviews: 0, sync_runs: 0,
          doubles: saved.filter(card => !card.answer).length },
      } });
      if (pathname === "/api/doubles") return route.fulfill({ json: { cards: saved } });
      if (/^\/api\/doubles\/\w+\/audio$/.test(pathname)) {
        const wav = silence(60);
        return route.fulfill({ status: 206, contentType: "audio/wav", body: wav,
          headers: { "Accept-Ranges": "bytes", "Content-Range": `bytes 0-${wav.length - 1}/${wav.length}` } });
      }
      if (pathname === "/api/clean-ups") return route.fulfill({ json: { cards: [] } });
      if (pathname === "/api/reviews") return route.fulfill({ json: {
        total: 0, counts_by_confidence: {}, counts_by_status: {}, counts_by_reason: {}, reviews: [],
        counts_by_decision: { link: 0, bind: 0, choose: 0 },
      } });
      if (pathname === "/api/audit/tracks") return route.fulfill({ json: { total: 0, offset: 0, limit: 1, tracks: [] } });
      if (pathname === "/api/likes/holds") return route.fulfill({ json: { total: 0, limit: 1, offset: 0, warnings: [], songs: [],
        counts: { songs: 0, routine_conflict: 0, uncertain_write: 0, spotify_save_veto: 0, identity_uncertain: 0 } } });
    }
    if (host === origin && request.method() === "POST" && pathname.startsWith("/api/doubles/")) {
      const spare = pathname.split("/")[3], body = request.postDataJSON();
      const card = saved.find(other => other.goes.video === spare);
      answers.push([spare, body.stays, body.answer]);
      if (card.stays.video !== body.stays) return route.fulfill({ status: 409, json: { detail: "This pair has changed. Reload the page." } });
      card.answer = body.answer;
      return route.fulfill({ status: 204 });
    }
    errors.push(request.method() + " " + pathname);
    return route.abort();
  });
  await page.goto(origin + "/#review/doubles");
  await page.getByRole("article", { name: "This Is Rain" }).waitFor();
  return { page, answers, saved };
}

test("both copies play from the same spot, one at a time", async t => {
  const { page } = await open(t);
  const card = page.getByRole("article", { name: "This Is Rain" });
  const sound = video => page.locator(`audio[src="/api/doubles/${video}/audio"]`);
  const playing = () => page.evaluate(() =>
    [...document.querySelectorAll("audio")].filter(audio => !audio.paused).map(audio => audio.getAttribute("src").split("/")[3]));
  const until = async video => {
    await page.waitForFunction(id => {
      const on = [...document.querySelectorAll("audio")].filter(audio => !audio.paused && audio.currentTime > 0);
      return on.length === 1 && on[0].src.includes(`/${id}/`);
    }, video);
  };
  await card.getByText("in Rise (2 times), Run").waitFor();
  await card.getByText("the sound of both files is identical. The copy that stays has the higher bit rate.").waitFor();
  assert.equal(await card.getByRole("link", { name: /that can go/ }).getAttribute("href"), "https://music.youtube.com/watch?v=warB");
  await card.getByRole("button", { name: "Play the copy that stays" }).click();
  await until("war");
  await card.getByLabel("Spot in the song").fill("30");
  await card.getByRole("button", { name: "Play the copy that can go" }).click();
  await until("warB");
  const at = await sound("warB").evaluate(audio => audio.currentTime);
  assert.ok(at >= 30 && at < 35, `the other copy went on at ${at}`);
  await card.getByRole("button", { name: "Play the copy that stays" }).waitFor();
  // Another card takes over.
  await page.getByRole("article", { name: "River Bell" }).getByRole("button", { name: "Play the copy that stays" }).click();
  await until("wind");
  await card.getByRole("button", { name: "Play the copy that can go" }).waitFor();
  await page.getByRole("button", { name: "Pause the copy that stays" }).click();
  await page.getByRole("button", { name: /^Pause/ }).waitFor({ state: "detached" });
  assert.deepEqual(await playing(), []);
  // Without the files there is only the way to YouTube Music.
  const silent = page.getByRole("article", { name: "Aria" });
  assert.equal(await silent.getByRole("button", { name: /^Play/ }).count(), 0);
  assert.equal(await silent.getByText("No sound here. Listen in YouTube Music.").count(), 2);
  assert.equal(await silent.getByLabel("Spot in the song").count(), 0);
});

test("an answer is saved, counted and can be undone", async t => {
  const { page, answers, saved } = await open(t, { width: 390 });
  const badge = page.locator(".mobile-nav .pending-count");
  assert.equal(await badge.textContent(), "3");
  await page.getByRole("article", { name: "This Is Rain" }).getByRole("button", { name: "Same song" }).click();
  await page.getByRole("heading", { name: "Checked 1" }).waitFor();
  // The next card has moved up. A second tap does not answer it.
  assert.ok(await page.getByRole("button", { name: "Same song" }).first().isDisabled());
  assert.equal(await badge.textContent(), "2");
  await page.getByRole("article", { name: "Aria" }).getByRole("button", { name: "Keep both" }).click();
  await page.getByText("Both copies stay.").waitFor();
  // An answered card still plays.
  const done = page.getByRole("article", { name: "This Is Rain" });
  await done.getByRole("button", { name: "Listen" }).click();
  await done.getByRole("button", { name: "Play the copy that can go" }).click();
  await done.getByRole("button", { name: "Pause the copy that can go" }).click();
  await done.getByRole("button", { name: "Close" }).click();
  assert.equal(await done.locator("audio").count(), 0);
  await done.getByRole("button", { name: "Undo" }).click();
  await page.getByRole("heading", { name: "Checked 1" }).waitFor();
  assert.deepEqual(answers, [["warB", "war", "same"], ["ariaB", "aria", "keep"], ["warB", "war", null]]);
  // The list has changed in the meantime.
  saved[2].stays.video = "other";
  await page.getByRole("article", { name: "River Bell" }).getByRole("button", { name: "Same song" }).click();
  await page.getByText("This pair has changed. Reload the page.").waitFor();
  assert.equal(await badge.textContent(), "2");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  // The pending cards lead back here.
  await page.getByRole("link", { name: "All reviews" }).click();
  await page.waitForURL("**/#review");
  await page.getByRole("link", { name: /Duplicates\s*2/ }).click();
  await page.getByText("Both copies stay.").waitFor();
});
