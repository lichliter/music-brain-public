# Setting up Music Brain

The details for you and your coding agent. The short version is in the [README](README.md).

## What is included

| | Included |
| --- | --- |
| Library, matching, review, playlists, sync engine, concerts, web app | Yes |
| Spotify connector | Yes |
| Apple Music and YouTube Music connectors | No. Stubs show what to fill in |
| Import of export files | Not yet. This is a good first job for your agent |

## Start with an export

An export fills your library without connecting an account. It is a snapshot: good for seeing everything in one place and finding what's missing, but it can't change anything on the service.

- **Apple Music:** in the Music app on a Mac, choose **File → Library → Export Library**. [Apple's guide](https://support.apple.com/guide/music/mus27cd5060f/mac)
- **YouTube Music:** in [Google Takeout](https://takeout.google.com), choose only YouTube and YouTube Music, then playlists and the music library.
- **Spotify:** ask for **Account data** on your [privacy page](https://www.spotify.com/account/privacy/). It has your playlists and saved songs.

## Where a service plugs in

Apple Music and YouTube Music already have their place in the data, the matching and the web app. What's missing raises "This connector is not included", so your agent can search for `ConnectorNotIncluded` to find every spot. All paths are in `src/music_brain`.

**To import export files**, turn each one into a `ProviderDump` (`ingest/models.py`) and pass them all to `apply_dumps` (`matching/matcher.py`) in one call, starting with an empty library. Songs are matched across services within one call, so whenever you add a file or connect a service, start again with an empty library and pass everything together. `ingest/spotify.py` shows what a filled dump looks like, and `_execute` in `matching/audit.py` shows the order: back up first, then apply. Use complete exports only.

Keep your export files in `data/`, which git ignores. A fork of a public repo is public too, and Spotify's files can include your address and part of your card number. Never commit them, and use invented songs in tests.

Playlists with the same name on different services are joined into one, even when their songs differ. Before you adopt them, check that in the preview, and rename any that should stay separate.

**To connect a service**, follow the Spotify version of each step:

| Step | Spotify example | To fill in |
| --- | --- | --- |
| Sign in | `auth/spotify.py`, the setup routes in `app.py`, `frontend/src/Setup.tsx` | `auth/apple.py`, `auth/ytm.py` |
| Read the library | `fetch_spotify_dump` in `ingest/spotify.py` | `fetch_apple_dump`, `fetch_ytm_dump` |
| Read playlists and likes | `read_spotify` in `playlist_sync/reads.py` | `AppleReader`, `read_ytm`, and `_read_apple`, `_read_ytm` in `playlist_sync/likes.py` |
| Find a song | `spotify_search` in `sync/catalog_lookup.py` | the other branches of `CatalogQueries` |
| Change something | `SpotifyWriter` in `sync/writers.py` | `AppleWriter`, `YtmWriter` |
| Switch it on, last | | remove its line from `provider_holds` in `playlist_sync/engine.py` |

The sync was made for all three services at once. With fewer connected, playlists that you adopt still sync, but likes and new playlists wait, and so do optional lookups after a long Spotify rate limit. If you use only one or two, ask your agent to make the engine expect just those.

A service that isn't one of these three also needs a place in `constants.py`, `schema.sql` and the web app's types.

## Run it

You need Python 3.12 with [uv](https://docs.astral.sh/uv/), and Node.

The demo:

```bash
cd frontend
npm ci
npm run dev:demo
```

The real app, with an empty library:

```bash
uv sync
cd frontend && npm ci && npm run build && cd ..
uv run uvicorn music_brain.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Your library is saved in `data/`, which git ignores. The app has no login of its own, so keep it on your own machine or put it behind something that has one.

For Spotify, you need Premium. Make an app in the [developer dashboard](https://developer.spotify.com/dashboard), register `http://127.0.0.1:8000/auth/spotify/callback` as its redirect address, and enter its details under **Settings**.

Then run the first audit under **Analytics**. After that, this shows what a sync would do, without changing anything:

```bash
uv run python -m music_brain.playlist_sync preview --adopt all
```

Likes are separate: name them with `--adopt likes`.

Checks:

```bash
uv run ruff check .
uv run pytest
cd frontend && npx playwright install chromium && npm test
```

To sort new likes on the Swipe page, first add the playlists you want to choose from to the `vibes` table.

## How the sync stays safe

1. **Read-only is the default.** Until `MUSIC_BRAIN_READ_ONLY=false` is set, nothing can be changed on a service.
2. **Every change comes from a comparison.** A song counts as removed only if it was there last time and a complete read says that it's gone now.
3. **Big removals wait for you.** An automatic run holds them above 25 removals in one run (a song removed from two services counts twice) or above 10% of a playlist, and asks in Review. One or two songs from a playlist normally go through. A plan that you reviewed and approved yourself has no such limit.
4. **Nothing is forgotten.** A removed song keeps a marker in the database, so it doesn't come back by accident.
5. **An unclear answer stays unclear.** When a service times out, the song waits for a check before anything is sent again.

## How it's built

Python 3.12, FastAPI and SQLite behind a React and TypeScript web app.

- `src/music_brain/matching`: which recording is which, and the review queue
- `src/music_brain/playlist_sync`: the comparison, the plan and the limits
- `src/music_brain/ingest`, `sync`, `auth`: reading from and writing to services
- `frontend/src`: the web app, with the demo in `frontend/src/demo`
- [`demo`](demo/README.md): the invented library and how it's made
