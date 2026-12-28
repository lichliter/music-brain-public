# Static demo

From the repository root, build and serve the site with

```sh
cd frontend
npm ci
npm run build:demo
python3 -m http.server --bind 127.0.0.1 --directory dist-demo 4173
```

Open `http://127.0.0.1:4173/`. The contents of `dist-demo` also work under a subdirectory.
For local development, use `npm run dev:demo`. Only the static build adds the restrictive
Content Security Policy. The dev server needs its own connection for hot reload.

Run `npx playwright install chromium` once, then `npm run build:demo && node --test tests/demo.browser.mjs` in `frontend` to test the
built files at both sizes. Set `DEMO_SHOTS` to a directory to save screenshots.

## Where the music comes from

Each line in `records.txt` contains an artist, an album with three tracks and a single
with its own cover and title. The order sets the track numbers. Groups of five artists
cycle through soul, jazz, indie, electronic and pop for the synthesized previews.

To change the sample library, edit the records or scenarios, then run
`uv run demo/build_data.py` at the repository root. Commit the generated
`frontend/src/demo/library.json` with the changes. Building the website needs only Node.

The generator runs FastAPI against a temporary database with network connections
blocked. It compares two reads of the same playlist through the real planner. The
second read lacks 18 songs on YouTube Music. The safety limits keep the other copies
intact and put a question in Review. The sync receipts, timer and usage figures are
simulated. The browser moves the example dates to the visitor’s current day.

Decisions stay in memory until reset or reload. No scheduled sync runs in a browser,
so actions queued for the next sync stay queued. Account setup, live lookups and
manual edits to recording groups are unavailable. The regular production build uses
the server API and its original preview URL checks.
