import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";

let browser;
before(async () => { browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH }); });
after(() => browser?.close());

const origin = "http://music.test";
const sample = id => `https://audio-ssl.itunes.apple.com/itunes-assets/${id}.m4a`;

/** Thirty seconds of silence as a WAV file. */
function silence() {
  const rate = 8000, bytes = 30 * rate, wav = Buffer.alloc(44 + bytes, 128);
  wav.write("RIFF", 0); wav.writeUInt32LE(36 + bytes, 4); wav.write("WAVEfmt ", 8); wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22); wav.writeUInt32LE(rate, 24); wav.writeUInt32LE(rate, 28);
  wav.writeUInt16LE(1, 32); wav.writeUInt16LE(8, 34); wav.write("data", 36); wav.writeUInt32LE(bytes, 40);
  return wav;
}

const song = (id, title, ...guess) => ({ id, title, artist: "Band", cover: null, guess, tags: [],
  apple: String(id.length) + id.charCodeAt(0), provider: "apple", provider_url: "https://music.apple.com/de/song/1" });
const SONGS = [song("a", "Larch", "Dawn"), song("b", "Rill", "Reef"), song("c", "Glass", "Dawn", "Foam"), song("d", "Cove")];

const VIBES = ["Dawn", "Foam", "Glass & Tin", "Mist", "North Wind", "Canopy", "Reef", "Wave", "Peak", "Dusk"];

async function open(t, { width = 390, height = 664, songs = SONGS, lists = ["Dawn", "Foam", "Reef"], mute = [], named = [], refuse = [], hash = "swipe", platform } = {}) {
  const state = { waiting: songs.length, samples: [] };
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: "reduce" });
  if (platform) await page.addInitScript(([name, touch]) => {
    Object.defineProperty(navigator, "platform", { get: () => name });
    Object.defineProperty(navigator, "maxTouchPoints", { get: () => touch });
  }, platform);
  const errors = [], answers = [], given = new Map();
  t.after(async () => {
    await page.context().close();
    assert.deepEqual(errors, []);
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request();
    const { href, origin: host, pathname } = new URL(request.url());
    if (href.startsWith("https://audio-ssl.itunes.apple.com/")) {
      const wav = silence();
      state.samples.push(href);
      return route.fulfill({ status: 206, contentType: "audio/wav", body: wav,
        headers: { "Access-Control-Allow-Origin": "*", "Accept-Ranges": "bytes", "Content-Range": `bytes 0-${wav.length - 1}/${wav.length}` } });
    }
    if (host === origin && request.method() === "GET") {
      if (pathname === "/" || pathname === "/mark.svg" || pathname.startsWith("/assets/")) {
        const name = pathname === "/" ? "index.html" : pathname.slice(1);
        return route.fulfill({ path: fileURLToPath(new URL("../dist/" + name, import.meta.url)) });
      }
      if (pathname === "/api/status") return route.fulfill({ json: {
        read_only_mode: true, recent_sync_runs: [], spotify_scopes: [], spotify_redirect_uri: origin, provider_accounts: [],
        counts: { tracks: 0, likes: 0, playlists: 0, pending_reviews: 0, sync_runs: 0, swipe: state.waiting },
      } });
      if (pathname === "/api/likes/holds") return route.fulfill({ json: { total: 0, limit: 1, offset: 0, warnings: [], songs: [],
        counts: { songs: 0, routine_conflict: 0, uncertain_write: 0, spotify_save_veto: 0, identity_uncertain: 0 } } });
      if (pathname === "/api/swipe") return route.fulfill({ json: {
        lists, cards: songs.filter(one => !given.has(one.id)), done: given.size,
      } });
      if (/^\/api\/swipe\/\w+\/sample$/.test(pathname)) {
        const url = named.includes(pathname.split("/")[3]) ? sample("named") : null;
        return route.fulfill({ json: { provider: "apple", catalog_id: url ? "111111111" : "", available: !!url, preview_url: url, reason: url ? null : "No sample." } });
      }
      if (pathname.startsWith("/api/preview/apple/")) {
        const id = pathname.split("/").at(-1), url = mute.includes(id) ? null : sample(id);
        return route.fulfill({ json: { provider: "apple", catalog_id: id, available: !!url, preview_url: url, reason: url ? null : "No sample." } });
      }
    }
    if (host === origin && request.method() === "POST" && pathname.startsWith("/api/swipe/")) {
      const id = pathname.split("/").at(-1), { lists, unlike } = request.postDataJSON();
      answers.push(unlike ? [id, lists, "unlike"] : [id, lists]);
      if (refuse.includes(id)) return route.fulfill({ status: 409, json: { detail: "These cards have changed. Reload the page." } });
      if (lists) given.set(id, lists); else given.delete(id);
      return route.fulfill({ status: 204 });
    }
    errors.push(request.method() + " " + pathname);
    return route.abort();
  });
  await page.goto(origin + "/#" + hash);
  const card = title => page.getByRole("article", { name: `${title} by Band` });
  const button = name => page.getByRole("button", { name, exact: true });
  const lit = () => page.getByRole("group", { name: "What fits" }).getByRole("button", { pressed: true }).allInnerTexts();
  async function drag(title, by) {
    const box = await card(title).boundingBox(), x = box.x + box.width / 2, y = box.y + box.height / 3;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + by, y, { steps: 6 });
    await page.mouse.up();
  }
  const plays = id => page.waitForFunction(id => {
    const audio = document.querySelector("audio");
    return !audio.paused && audio.dataset.song === id && audio.currentTime > 0;
  }, id);
  return { page, answers, state, card, button, lit, drag, plays };
}

test("right saves the vibes that are lit, left saves none", async t => {
  const { page, answers, card, button, lit, drag, plays } = await open(t);
  const [one, two, three] = SONGS.map(entry => entry.id);
  await card("Larch").waitFor();
  assert.equal(await page.evaluate(() => document.querySelector("audio").paused), true); // no sound without a tap
  await button("Play").click();
  await plays(one);
  // A small move is no answer, and it does not stop the sound.
  await drag("Larch", 45);
  await plays(one);
  assert.deepEqual(answers, []);
  // The guess is lit, and a song can have more vibes than one.
  assert.deepEqual(await lit(), ["Dawn"]);
  await button("Foam").click();
  assert.deepEqual(await lit(), ["Dawn", "Foam"]);
  await drag("Larch", 150);
  await card("Rill").waitFor();
  await plays(two); // the next song starts by itself
  assert.deepEqual(await lit(), ["Reef"]);
  await drag("Rill", -150);
  await card("Glass").waitFor();
  await plays(three);
  assert.deepEqual(answers, [["a", ["Dawn", "Foam"]], ["b", []]]);
  // Back takes the answer back and still knows what was picked.
  await button("Back").click();
  await button("Back").click();
  await card("Larch").waitFor();
  assert.deepEqual(answers.slice(2), [["b", null], ["a", null]]);
  assert.deepEqual(await lit(), ["Dawn", "Foam"]);
  await button("Dawn").click();
  await button("Save").click();
  await button("None").click();
  await card("Glass").waitFor();
  assert.deepEqual(answers.slice(4), [["a", ["Foam"]], ["b", []]]);
  await page.getByText("2 left · 2 done").waitFor();
  // The song that was paused stays paused after a swipe.
  await button("Pause").click();
  await button("Save").click();
  await card("Cove").waitFor();
  assert.equal(await page.evaluate(() => document.querySelector("audio").paused), true);
});

test("the next samples are there before the swipe, and Pause and Play count for the next songs too", async t => {
  const { page, state, card, button, plays } = await open(t);
  const audio = () => page.evaluate(() => ({ ...document.querySelector("audio").dataset, src: document.querySelector("audio").src, paused: document.querySelector("audio").paused }));
  const loaded = n => page.waitForFunction(n => performance.getEntriesByType("resource").filter(one => one.initiatorType === "fetch" && one.name.includes("audio-ssl")).length === n, n);
  await card("Larch").waitFor();
  await loaded(2);
  await button("None").click();
  await card("Rill").waitFor();
  await page.waitForFunction(() => document.querySelector("audio").dataset.song === "b");
  let now = await audio();
  assert.equal(now.paused, true); // it starts paused
  assert.match(now.src, /^blob:/);
  await button("Play").click();
  await plays("b");
  await loaded(3);
  await page.context().setOffline(true);
  await button("None").click();
  await plays("c");
  now = await audio();
  assert.match(now.src, /^blob:/);
  await page.context().setOffline(false);
  await button("Back").click();
  await plays("b");
  await button("Pause").click();
  await button("Skip").click();
  await page.waitForFunction(() => document.querySelector("audio").dataset.song === "c");
  assert.equal((await audio()).paused, true);
  assert.equal(new Set(state.samples).size, 4);
});

test("each card leads to the whole song, and the sample stops", async t => {
  const { page, answers, card, button, drag, plays } = await open(t);
  await page.context().route("https://music.apple.com/**", route => route.fulfill({ body: "The whole song" }));
  await card("Larch").waitFor();
  await button("Play").click();
  await plays(SONGS[0].id);
  const link = page.getByRole("link", { name: "Open in Apple Music" });
  const [other] = await Promise.all([page.waitForEvent("popup"), link.click()]);
  assert.equal(other.url(), `https://music.apple.com/us/song/${SONGS[0].apple}`);
  await other.close();
  await page.waitForFunction(() => document.querySelector("audio").paused);
  assert.deepEqual(answers, []);
  // The next song has its own link, and swiping still works.
  await drag("Larch", 150);
  await card("Rill").waitFor();
  await plays(SONGS[1].id); // nobody pressed Pause
  assert.equal(await link.getAttribute("href"), `https://music.apple.com/us/song/${SONGS[1].apple}`);
  assert.equal(await link.count(), 1);
});

test("on a Mac the whole song opens in the Music app", async t => {
  const { page, card } = await open(t, { width: 1280, height: 800, platform: ["MacIntel", 0] });
  await page.context().route("https://music.apple.com/**", route => route.fulfill({ body: "The website" }));
  const session = await page.context().newCDPSession(page), left = [];
  await session.send("Page.enable");
  session.on("Page.frameRequestedNavigation", ({ url }) => left.push(url));
  await card("Larch").waitFor();
  const link = page.getByRole("link", { name: "Open in Apple Music" }), song = `music.apple.com/us/song/${SONGS[0].apple}`;
  assert.equal(await link.getAttribute("href"), `https://${song}`);
  await link.click();
  await page.waitForTimeout(200);
  assert.deepEqual(left, [`music://${song}`]);
  assert.equal(page.context().pages().length, 1);
  await card("Larch").waitFor();
  // A click for a new tab is left alone, so it still leads to the website.
  assert.equal(await link.evaluate(a => {
    let kept;
    const stop = event => { kept = !event.defaultPrevented; event.preventDefault(); };
    window.addEventListener("click", stop, { once: true });
    a.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, metaKey: true }));
    return kept;
  }), true);
  assert.equal(left.length, 1);
});

test("an iPad, which calls itself a Mac, gets the normal link", async t => {
  const { page, card } = await open(t, { platform: ["MacIntel", 5] });
  await page.context().route("https://music.apple.com/**", route => route.fulfill({ body: "The website" }));
  await card("Larch").waitFor();
  const [tab] = await Promise.all([page.waitForEvent("popup"), page.getByRole("link", { name: "Open in Apple Music" }).click()]);
  assert.equal(tab.url(), `https://music.apple.com/us/song/${SONGS[0].apple}`);
});

test("a song that isn't yours can be unliked, and Back takes that back", async t => {
  const { page, answers, card, button } = await open(t);
  await card("Larch").waitFor();
  await button("Unlike").click();
  await card("Rill").waitFor();
  assert.deepEqual(answers, [["a", [], "unlike"]]);
  await button("Back").click();
  await card("Larch").waitFor();
  assert.deepEqual(answers.slice(1), [["a", null]]);
  await button("None").click();
  await card("Rill").waitFor();
  assert.deepEqual(answers.slice(2), [["a", []]]);
});

test("the keys work too, a skipped song comes last, and the deck ends", async t => {
  const { page, answers, card, button, lit, plays } = await open(t, { width: 1280, height: 800, mute: [SONGS[1].apple] });
  await card("Larch").waitFor();
  await page.keyboard.press("Space");
  await plays(SONGS[0].id);
  await button("Skip").click();
  await card("Rill").waitFor();
  // The cover then says where else to hear it, instead of offering to play.
  await page.getByRole("status").filter({ hasText: "There’s no sample of this song" }).waitFor();
  assert.equal(await page.getByRole("link", { name: "Open in Apple Music" }).getAttribute("href"),
    `https://music.apple.com/us/song/${SONGS[1].apple}`);
  assert.equal(await button("Play").count() + await button("Pause").count(), 0);
  await page.keyboard.press("ArrowLeft");
  await card("Glass").waitFor();
  await plays(SONGS[2].id);
  await button("Dawn").click();
  await page.keyboard.press("Space"); // pauses, and doesn't light Dawn again
  await page.waitForFunction(() => document.querySelector("audio").paused);
  assert.deepEqual(await lit(), ["Foam"]);
  await page.keyboard.press("ArrowRight");
  await card("Cove").waitFor();
  assert.deepEqual(await lit(), []);
  await page.keyboard.press("ArrowRight");
  await card("Larch").waitFor();
  assert.ok(await button("Skip").isDisabled());
  await page.keyboard.press("ArrowRight");
  await page.getByRole("heading", { name: "That’s all for now" }).waitFor();
  assert.deepEqual(answers, [["b", []], ["c", ["Foam"]], ["d", []], ["a", ["Dawn"]]]);
  await page.reload();
  await page.getByRole("heading", { name: "That’s all for now" }).waitFor();
});

test("the menu says how many songs wait, and a song can be missing on Apple Music", async t => {
  const other = { ...song("e", "Glow"), apple: null, provider: "ytm", provider_url: "https://music.youtube.com/watch?v=abcdefghijk" };
  const { page, card, button } = await open(t, { width: 1280, height: 800, songs: [other, { ...other, id: "f", title: "Lost", provider: null, provider_url: null }] });
  await card("Glow").waitFor();
  const menu = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Swipe" });
  assert.equal(await menu.innerText(), "Swipe\n2");
  assert.equal(await page.getByRole("link", { name: "Open in YouTube Music" }).getAttribute("href"), other.provider_url);
  await button("Save").click();
  await card("Lost").waitFor();
  await page.getByText("There’s no sample of this song.").waitFor();
  assert.equal(await page.getByRole("link", { name: /^Open in/ }).count(), 0);
  await button("None").click();
  await page.getByText("The next sync puts them on your playlists.").waitFor();
  await menu.filter({ hasText: /^Swipe$/ }).waitFor(); // the number goes right after that
});

test("a song that is only a file on Apple Music, or has a dead number there, still plays", async t => {
  const songs = [{ ...song("a", "Marble"), apple: null }, song("b", "Rill")];
  const { page, card, button, drag, plays } = await open(t, { songs, mute: [songs[1].apple], named: ["a", "b"] });
  await card("Marble").waitFor();
  await button("Play").click();
  await plays("a");
  assert.equal(await page.getByText("There’s no sample").count(), 0);
  await drag("Marble", -150);
  await card("Rill").waitFor();
  await plays("b");
});

test("on a phone Swipe is right after Review and has the number too, also when new songs come while the app is open", async t => {
  const { page, state } = await open(t, { songs: [], hash: "setup" });
  const menu = page.locator(".mobile-nav");
  await menu.waitFor();
  assert.deepEqual(await menu.locator("a, button").allInnerTexts(), ["Library", "Concerts", "Review", "Swipe", "More"]);
  state.waiting = 3;
  await page.evaluate(() => {
    const now = Date.now;
    Date.now = () => now() + 61_000;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await menu.getByRole("link", { name: "Swipe" }).filter({ hasText: /^Swipe3$/ }).waitFor();
});

test("a song can be on Dusk already while the card asks about the vibe", async t => {
  const { page, answers, card, button, lit } = await open(t, {
    songs: [{ ...song("a", "Almost Plum", "Foam", "Glass & Tin"), tags: ["Dusk"] }, song("b", "Rill", "Dusk")],
    lists: VIBES,
  });
  await card("Almost Plum").waitFor();
  await page.getByText("Already on Dusk").waitFor();
  assert.equal(await button("Dusk").count(), 0);
  assert.deepEqual(await lit(), ["Foam", "Glass & Tin"]);
  await button("Save").click();
  // On the next card it is a guess like the others.
  await card("Rill").waitFor();
  assert.deepEqual(await lit(), ["Dusk"]);
  await page.getByText("Already on Dusk").waitFor({ state: "detached" });
  await button("Dusk").click();
  await button("Foam").click();
  await button("Save").click();
  assert.deepEqual(answers, [["a", ["Foam", "Glass & Tin"]], ["b", ["Foam"]]]);
});

test("a song whose answer isn't saved comes back", async t => {
  const { page, card, button, lit } = await open(t, { refuse: ["a"] });
  await button("Foam").click();
  await button("Save").click();
  await page.getByRole("alert").getByText("Larch: These cards have changed. Reload the page.").waitFor();
  await card("Larch").waitFor();
  assert.deepEqual(await lit(), ["Dawn", "Foam"]);
  await page.getByText("4 left").waitFor();
  assert.ok(await button("Back").isDisabled());
});

test("everything fits on a phone, and without cards the page says so", async t => {
  const songs = [{ ...SONGS[0], tags: ["Dusk"], artist: "Band", title: "Larch" }];
  const { page, button } = await open(t, { width: 360, height: 640, lists: VIBES, songs });
  await button("Save").waitFor();
  const nav = await page.locator(".mobile-nav").boundingBox(), save = await button("Save").boundingBox();
  assert.ok(save.y + save.height <= nav.y, "the buttons are above the menu");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  const empty = await open(t, { songs: [] });
  await empty.page.getByRole("heading", { name: "Nothing to swipe yet" }).waitFor();
});
