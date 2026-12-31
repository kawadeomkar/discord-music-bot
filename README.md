# discord-music-bot

[![CI](https://github.com/kawadeomkar/discord-music-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/kawadeomkar/discord-music-bot/actions/workflows/ci.yml)
[![Security](https://github.com/kawadeomkar/discord-music-bot/actions/workflows/security.yml/badge.svg)](https://github.com/kawadeomkar/discord-music-bot/actions/workflows/security.yml)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/downloads/)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)

<!-- Pytest Coverage Comment:Begin -->
<!-- Pytest Coverage Comment:End -->

A self-hosted Discord music bot that streams audio from YouTube, Spotify, SoundCloud, and any other yt-dlp-supported site
into voice channels. Built as a single-process Python asyncio application on
[discord.py](https://github.com/Rapptz/discord.py), [yt-dlp](https://github.com/yt-dlp/yt-dlp),
and FFmpeg, with Redis for playback state, caching, and crash recovery.

## Features

- **Multi-source playback** — YouTube URLs and playlists, plain-text YouTube search,
  Spotify tracks, albums and playlists (expanded to YouTube searches), SoundCloud links, and
  any other site yt-dlp supports (TikTok, Vimeo, Bandcamp, Twitch clips, …)
- **Prefetched playback** — a three-phase yt-dlp pipeline resolves metadata at enqueue
  time, prefetches stream URLs in the background while the current song plays, and
  caches them in Redis
- **Live Now Playing card** — an embed with a live-updating progress bar that stays at
  the bottom of the channel, re-attaching beneath every bot response
- **`-play --now` interjection** — interrupt the current song with another one; the
  interrupted song resumes afterward from the position it left off
- **`-play --next` queue jump** — put a song (or a whole playlist) at the front of the
  queue without interrupting what is playing
- **`-play --timestamp` start offset** — start any song partway in, whatever the link:
  a search, a Spotify track and a SoundCloud link can all take one, and it beats a `?t=`
  on the link it is given
- **Crash recovery** — queue, current song (with playback position), volume, and
  history persist in Redis; on restart the bot rejoins voice and resumes from the
  saved position
- **Per-guild isolation** — every server has its own player, queue, history, and volume
- **Queue management** — shuffle, clear, remove by link (one album or playlist link takes out every track it queued), per-song ETA estimates,
  persistent play history
- **Opt-in play-history archive** — off by default, and a default deployment keeps
  nothing long-term: the newest 50 plays per guild live in Redis and no Postgres is
  deployed at all. One flag (`HISTORY_ARCHIVE_ENABLED=true`) makes a deploy bring up
  Postgres, apply the schema, and record every play permanently
  ([details](#operating-the-play-history-archive))
- **Timestamp seeks** — a YouTube link with `?t=90` starts playback at 1:30
- **`-help` manual** — a man-page-style help command with aliases, examples, and
  per-command notes
- **Resilient YouTube extraction** — PO-token sidecar support makes yt-dlp's fallback
  client usable when the primary client is throttled or blocked
- **Observability** — structured JSON logging (structlog) always; OpenTelemetry traces
  and logs into a bundled Grafana LGTM stack when you opt in with one flag
  ([details](#observability-opt-in))
- **Sharding-ready** — built on `AutoShardedBot`; FFmpeg streaming reconnects on
  network drops

## Commands

The command prefix is `-`. Run `-help` for the full manual or `-help <command>` for
details, aliases, and examples.

### Playback

| Command | Aliases | Description |
|---|---|---|
| `-play [--now\|--next] [--timestamp <time>] <url\|search>` | `p`, `sing` | Queue a song and start playing. `--now` plays it immediately and the interrupted song resumes after; `--next` puts it at the front of the queue without interrupting anything. `--timestamp` (or `-ts`) starts the song partway in — `1:32`, `2:04:30`, `90`, `90s`, `2h30m15s` — and beats a `?t=` on the link; a time past the end of the song queues nothing and says so. The options go before the song, in any order. A playlist that takes more than a couple of seconds to read shows a live card with its progress, which disappears when the songs land |
| `-playnow <url\|search>` | `pn` | The same request as `-play --now`, kept as its own command; takes `--timestamp` too |
| `-playnext <url\|search>` | `pnx` | The same request as `-play --next`, kept as its own command; takes `--timestamp` too |
| `-skip` | `sk` | Skip to the next song in the queue |
| `-pause` | `po` | Pause the current song (reports the exact position) |
| `-resume` | `r` | Resume from where the song was paused |
| `-replay` | `rp`, `previous` | Play the last song that finished again, from the beginning. A song that is playing is interrupted and resumes after it |
| `-restart` | `rs` | Play the current song again from the beginning (nothing is dropped from the queue) |
| `-stop` | `st` | Stop playback and disconnect, keeping the queue for `-resume` (24h) |
| `-volume <0–100>` | `v`, `vol`, `sound` | Set playback volume (usually applies two songs later, since the next one is built ahead of time; saved per server). `-settings volume` changes the same saved level |

### Queue

| Command | Aliases | Description |
|---|---|---|
| `-queue` | `q` | List the songs waiting to play (up to 10) |
| `-now` | `np`, `rn`, `nowplaying` | Show the currently playing song |
| `-history [--limit N]` | `h` | Show recently played songs, most recent first. `--limit` is 1–50 (default 10); 50 is also the whole retained record, and it persists across restarts |
| `-leaderboard [--days N]` | `lb`, `top` | Top 10 listeners and top 10 songs by listening time, each song labelled with how it was asked for (Spotify, search, a pasted host) — needs the [play-history archive](#operating-the-play-history-archive) |
| `-analytics [--days N]` | `an` | A six-panel chart of this server's listening — plays per day by source, when it listens, listening time, how much of each song gets played, song lengths and queue wait — plus top listeners, artists and songs. `--days` is one of 7, 30, 90, 365; the window covers COMPLETE UTC days, so today is not included — needs the [play-history archive](#operating-the-play-history-archive) |
| `-shuffle` | — | Randomly reorder the queue (needs 4+ queued songs) |
| `-clear` | `c` | Empty the queue (the current song keeps playing) |
| `-remove <url\|search>` / `-remove --pos <positions>` | `rm` | Remove the narrowest thing the argument names: the exact text or link you queued with removes that request (so one album or playlist link takes back out every track it queued), a collection link removes everything queued from that collection, and a song's own link removes that song however it was spelled. `--pos 3` removes the song at that queue position, `--pos 3 5` two of them, as the queue stands when the command runs |
| `-jump <position>` | `j` | Skip to the song at that queue position: the song playing and every queued song before it are skipped and removed, and it plays now. `-jump 1` is `-skip` |

### Utility

| Command | Aliases | Description |
|---|---|---|
| `-join` | `summon` | Connect the bot to your voice channel (`-play` does this automatically) |
| `-settings [<setting> [<value>\|reset]]` | `config`, `cfg`, `prefs` | This server's settings: `-settings` lists them, each with what it does and the command that changes it, `-settings idle-timeout` shows one in full, `-settings idle-timeout 10m` changes it and `-settings idle-timeout reset` puts it back. Anyone can look; changing one needs Manage Server, and `volume` can also be changed from the bot's voice channel, or from any voice channel while the bot isn't in one, as with `-volume`. The bot's operator can change them too, and also has `-settings bot`, which shows and changes the bot-wide settings |
| `-ping` | `latency`, `l`, `delay`, `health`, `status` | Live health check: Discord/Redis/Spotify/Postgres/OTEL latency + bot/yt-dlp/ffmpeg versions |
| `-debug [--enable\|--disable]` | `dbg` | Diagnostic snapshot: what is running and how it is configured (where `-ping` answers "are my dependencies up?"). Everyone sees the versions, this server's player/voice state and the settings changed here; build, configuration, runtime, storage and health checks are **bot-owner only**. `--enable`/`--disable` turn debug mode on or off for this server — a footer on every embed the bot sends there, the live Now Playing card included, carrying the trace id, timing and the bot process's runtime load — and need **Manage Server** |
| `-help [command]` | — | Full command manual |

### Supported inputs

```
https://www.youtube.com/watch?v=VIDEO_ID
https://www.youtube.com/watch?v=VIDEO_ID&t=90    # start at timestamp
https://youtu.be/VIDEO_ID?t=90
https://www.youtube.com/playlist?list=LIST_ID    # whole playlist
https://www.youtube.com/watch?v=ID&list=LIST_ID&index=4  # playlist from #4 on
https://open.spotify.com/track/TRACK_ID
https://open.spotify.com/playlist/PLAYLIST_ID
https://open.spotify.com/album/ALBUM_ID
spotify:track:TRACK_ID                           # a Spotify URI works too
https://spotify.link/CODE                        # a Spotify or SoundCloud short link
https://soundcloud.com/artist/track
https://www.tiktok.com/@user/video/VIDEO_ID      # any other yt-dlp-supported site
never gonna give you up                          # plain text searches YouTube
```

Any one of these can start partway in: `-play --timestamp 1:32 <input>`.

A video link carrying `&list=` queues that whole list, not just the video. The link
YouTube's player hands you for a song you reached through a Mix carries
`&list=RD…`, and a Mix is hundreds of songs, each queued once. Delete the
`&list=…` part to queue only the video, or `-remove` the link to take the Mix back out.

A link wrapped the way Discord lets you wrap one still plays: `<link>` to hide its
preview, a spoiler, a masked `[text](link)`, or a sentence's full stop on the end.
Spotify artist and podcast links are refused with a message saying so.
Short links from `spotify.link`, `spotify.app.link` and `on.soundcloud.com` are opened
once to find the link they stand for, and that link plays.

YouTube, Spotify, and SoundCloud get first-class handling (timestamps, playlist
expansion, Spotify→YouTube matching). Any other link is handed straight to
[yt-dlp](https://github.com/yt-dlp/yt-dlp) — if it's one of the ~1800 sites yt-dlp
supports (TikTok, Vimeo, Bandcamp, Twitch clips, …) it just plays; if not, the bot
replies that the link isn't from a site it can play.

## Quick start

### Requirements
<a id="requirements"></a>

**To run the bot** — Docker, plus credentials:

- A [Discord bot token](https://discord.com/developers/applications)
- _Optional:_ a [Spotify app](https://developer.spotify.com/dashboard) (client ID + secret) — only needed to play Spotify links. Without it the bot starts normally and Spotify links are declined; YouTube, SoundCloud, other yt-dlp sites, and search all still work. When credentials are provided, the bot validates them against the Spotify API on startup — invalid credentials are logged as an error and Spotify links are declined (everything else keeps working). Run `-ping` to see the current Spotify status. Spotify limits what a Development Mode app may read, and it can refuse such an app another user's playlist tracks even while its credentials work; the bot then answers "Spotify won't share that playlist's tracks" and logs which playlist.

The Docker Compose stack contains its own Redis to enable persistence, caching, and crash recovery.
Credentials *must* be set in a `.env` file at the project root before starting anything:
`docker-compose.yml` declares `env_file: .env`, and Compose treats a missing one as
an error rather than a warning. The format is under [step 2](#install-and-configure).

`docker compose up` starts the default stack: the bot, Redis and the bgutil POT
provider. The Grafana observability stack is opt-in
([Observability](#observability-opt-in)), and so is the Postgres archive below.

**Long-term storage is opt-in.** By default the bot archives nothing: plays live
only in a capped per-guild Redis list (the newest 50, serving `-history`), and no
Postgres is deployed at all — so `-leaderboard`, which aggregates over the
permanent record, replies with a notice instead of a board. Opting in —
`HISTORY_ARCHIVE_ENABLED=true` in `.env`, then `just up` — permanently records
every play (guild id, user id, title, timestamp) in Postgres until you erase the
volume. That is a decision the
deployer makes explicitly, never a side effect of `docker compose up`: the deploy
tooling derives Compose's `archive` profile from that one flag, and a raw
`docker compose up` deploys the default stack whatever the flag says. The
enable/disable/erase procedures are under
[Operating the play-history archive](#operating-the-play-history-archive).

While the archive is enabled, Postgres is required — the bot refuses to start
without `POSTGRES_URL`, rather than quietly buffering history into a Redis outbox
nothing would ever drain. `POSTGRES_PASSWORD` falls back to `password` so an
archive-enabled `docker compose up` still works with nothing else configured; the
bot logs an ERROR at startup and shows a warning on every `-ping` until you
replace it with [`./setup_env.sh`](#install-and-configure). To use a
Postgres you already run instead of the bundled service, set `POSTGRES_URL` in `.env`
and that is all — Compose builds its DSN as `${POSTGRES_URL:-<parts>}`, so yours wins
without editing any tracked file. If port 5432 is
already taken on your machine, set `POSTGRES_HOST_PORT` — the bot uses host
networking, so it reaches the database through the published port.

The schema is applied by a migration runner, not by the bot, and **every deploy
applies pending migrations before the new bot starts** — so a `git pull` that brings
schema changes needs no extra step, and re-running applies nothing. Against an
external Postgres, or to migrate without deploying:

```bash
just db-migrate            # apply pending migrations
```

The bot verifies the schema version on its first connection and refuses to archive
into an unmigrated database, with a message naming that command. See
[Operating the play-history archive](#operating-the-play-history-archive).

**To contribute**, add:

- [`just`](https://just.systems) — the task runner every command below goes
  through (`brew install just`)
- [Poetry](https://python-poetry.org/) 2.x
- Python 3.14+ (`pyproject.toml` pins `requires-python = '>=3.14,<4.0'`)
- [FFmpeg](https://ffmpeg.org/) on `PATH`
- [Redis](https://redis.io/) 7+ if you run the bot outside Compose — strongly
  recommended; the bot runs degraded without it

`just` must be installed system-wide, not only in the virtualenv. `just install`
places a copy at `.venv/bin/just`, but a virtualenv's `bin/` is on `PATH` only
while the environment is activated, and the pre-push git hook does not activate it.

With `just` and Docker, Poetry, Python and FFmpeg are not required: every check
runs in a container by default — see [Just recipes](#just-recipes).

### 1. Create the Discord application

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications)
2. Under **Bot**, enable the **Message Content Intent** and **Server Members Intent**
3. Under **OAuth2 → URL Generator**, select the `bot` scope with these permissions:
   - **Voice**: Connect, Speak
   - **Text**: Send Messages, Embed Links, Attach Files, Add Reactions, Read Message History
4. Invite the bot to your server with the generated URL

### 2. Install and configure
<a id="install-and-configure"></a>

```bash
git clone https://github.com/kawadeomkar/discord-music-bot.git
cd discord-music-bot
poetry install
```

Create a `.env` file in the project root:

```env
DISCORD_TOKEN=your_discord_bot_token
SPOTIFY_CLIENT_ID=your_spotify_client_id
SPOTIFY_CLIENT_SECRET=your_spotify_client_secret
```

Or start from the template and let the helper fill in the generated values:

```bash
./setup_env.sh     # copies .env.example -> .env, generates POSTGRES_PASSWORD
```

`POSTGRES_PASSWORD` is a fresh 128-bit random value. Re-running is safe: an existing
password is left alone, because Postgres reads it only when it first initializes its
data volume, and a silently-changed value would lock the bot out of its own database.
`--force` regenerates anyway and warns about exactly that.

`poetry install` installs the bot's runtime dependencies only. The `test`, `lint`
and `dev` groups are optional, so running the bot does not pull in pyright and its
bundled Node runtime. It also leaves out the `charts` extra — matplotlib and its
tree, 133 MB — which only `-analytics` needs; add `--extras charts` to run that
command from a local checkout.

Contributors should use `just install`, which adds those three groups and the extra.
`just check` requires them; the error "ruff not found … run 'just install' first"
means they are missing.

Every recipe below uses the project's virtualenv. With pyenv-virtualenv (this
project ships a `.python-version`), `poetry install` installs into that environment
rather than `./.venv`, so every recipe follows `$VIRTUAL_ENV` when it is set and
falls back to `./.venv` otherwise. Recipes report which interpreter they resolved
to when something is missing; `just --evaluate` prints it directly.

### 3. Run

```bash
# Backing services: Redis, plus Postgres and the schema one-shot when
# HISTORY_ARCHIVE_ENABLED=true in .env, plus otel-lgtm when
# OBSERVABILITY_ENABLED=true. The recipe reads the flags, so there is nothing to
# remember. (db-migrate exits 0 when the database is up to date — the bot
# refuses to archive against an unmigrated one.)
just services

just run
```

`just run` loads `.env` and derives `POSTGRES_URL` from the same
`POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB`/`POSTGRES_HOST_PORT` values
Compose uses. A local run archives only if `.env` also sets
`HISTORY_ARCHIVE_ENABLED=true` — the flag, not the presence of a database, is
what turns archiving on. The bot process itself reads only the environment — it
has no `.env` support — so `poetry run bot` works too, but only once you have
exported `POSTGRES_URL` (and `DISCORD_TOKEN`) yourself.

## Just recipes
<a id="just-recipes"></a>

[`just`](https://just.systems) is the task index: one recipe per entry point. Run
`just` with no arguments to list every recipe with its description, grouped by
purpose.

Multi-step pipelines live in the shell scripts (`./build_docker.sh`,
`./deploy_docker.sh`); the justfile indexes the primitives those scripts compose.

**Recipes run inside the test image by default** — `fmt`, `fmt-check`, `lint`,
`types`, `test` and `check` each run in a container, so **with only Docker and `just`**
a contributor needs no Python, Poetry or Node on the host. Prefix `DOCKER=0` to run a
recipe against a local virtualenv instead (faster, but needs the Python toolchain from
`just install`):

```bash
just check             # the full gate, container-only
just fmt               # ruff rewrites your working tree (bind-mounted), not the image's
DOCKER=0 just check    # opt out: run against the local venv instead
```

The prefix must come **before** the recipe name. `just check DOCKER=0` is an error
(`just` reads it as a second recipe to run), unlike `make check DOCKER=0`.

`src/`, `tests/` and `pyproject.toml` are bind-mounted, so the container reads and
writes your working tree. Formatting runs as your uid, so rewritten files are owned
by you rather than by root. The image is built automatically the first time; after
changing `pyproject.toml` or `poetry.lock`, run `just test-image-rebuild` so the
container picks up the new dependencies.

Docker is the default so a fresh contributor needs nothing but Docker and `just`. The
native path (`DOCKER=0`) is faster: the difference is container startup, paid on every
invocation, and it dominates the short recipes (a bare `just lint` is ~0.05s native
against ~0.6s containerized). It needs the Python toolchain installed by `just install`.

`just test-pg` and `just test-redis` always run against the local venv, whatever
`DOCKER` says: each starts its own server container or dials one on the host, and the
test image can do neither. They need `just install` as well as Docker.

**Setup**

| Recipe | Does |
|---|---|
| `just install` | Create the venv with main + test + lint + dev + mutation dependencies |
| `just setup` | Create or refresh `.env` with a generated Postgres password (wraps `./setup_env.sh`) |
| `just services` | Start the backing services `just run` needs — Postgres included only when the archive is enabled |
| `just hooks` | Install the git hooks (see [Git hooks](#git-hooks)) |
| `just hooks-run` | Run every hook against every file, not just staged ones |
| `just hooks-update` | Bump the pinned hook revisions in `.pre-commit-config.yaml` |
| `just test-image-rebuild` | Rebuild the test image recipes run in by default — needed after a dependency change |

**Develop** — ordered fastest first (costs are the native `DOCKER=0` path; the default
container path adds ~0.5s of startup per recipe)

| Recipe | Does | Cost |
|---|---|---|
| `just fmt` | Format and auto-fix `src/` and `tests/` — **rewrites files** | ~0.1s |
| `just fmt-check` | `ruff format --check`, no rewrites | ~0.05s |
| `just lint` | `ruff check`, no rewrites | ~0.05s |
| `just types` | pyright over `src/` **and** `tests/` | ~19s |
| `just test` | pytest across all cores, with coverage | ~35s |
| `just test-report` | `test`, plus the coverage/JUnit artifacts CI's PR comment consumes | ~35s |
| `just check` | `fmt-justfile` + `pins` + `fmt-check` + `lint` + `types` + `test` — **run this before pushing** | ~38s |
| `just container-test` | Build the test image and run the suite inside it | ~2min |
| `just ci` | `check` + `container-test` + `test-pg` + `test-redis` — full local mirror of CI | ~4min |

`just check` is a dependency list, not a script: `fmt-justfile`, `pins`, `fmt-check`
and `lint` run in order and stop at the first failure (~1.3s combined), then
`check-heavy` runs `types` and `test` **concurrently** and reports both outcomes — so a
pyright failure no longer hides what pytest would have said, and the total is roughly
the longer of the two rather than their sum.

`just container-test`'s number is for a warm image; the first run after a dependency
change also rebuilds it, roughly doubling that.

**`just test` behaves differently with and without arguments**, and the split is
deliberate:

```bash
just test                          # whole suite: parallel (-n auto), coverage gated
just test tests/test_youtube.py    # one file:    serial, no coverage
just test -k spotify               # one pattern: serial, no coverage
just test --maxfail=1              # stop at the first failure
```

No arguments is the whole suite, so it runs across all cores under `-n auto` and
enforces the 80% coverage floor. **That is the only way the whole suite runs**, which
is the point: `just check`, the pre-push hook and CI all go through it, so a test that
is not safe to run in parallel fails the gate rather than quietly breaking a separate
"fast" command nobody runs before pushing.

Any argument is a subset, which runs **serially** with coverage off. That matters for
more than the flat ~4s of worker startup a narrow selection cannot amortize: every flag
xdist is known to break is itself an argument, so it lands on the serial path and simply
works. `-s` is *silently swallowed* under `-n` (worker stdout is not forwarded), `--pdb`
disables distribution, `--lf`/`--ff` re-run everything, and `--sw`/`--maxfail` stop late.
All of them behave normally here.

To run the whole suite serially — reproducing a failure that only appears in parallel —
use `just test tests/`. It is an argument, so it takes the serial path.

The worker count is a plateau rather than a tuned number: below your physical core
count costs about 20%, and above it costs nothing measurable. `-n auto` is xdist's own
count, so there is nothing to configure.

**Build**

| Recipe | Does |
|---|---|
| `just build` | Build the runtime image as `:latest` and `:<git-sha>`, plus the `-slim` pair without the chart renderer — no test gate |

`just build` has no test gate; the gate lives in the pipeline
(`./build_docker.sh`). Use `just build` when you want the artifact and have already
run `just check`.

**Database** — see [Operating the play-history archive](#operating-the-play-history-archive)

| Recipe | Does |
|---|---|
| `just db-migrate` | Apply pending play-history schema migrations — every deploy does this too, so this is for external databases and out-of-band runs |
| `just db-backfill [--dry-run]` | Copy pre-archive Redis history into Postgres — **run once, before deploying this build** (the 50-entry cap applies in both archive modes — see [the 2.5.0 notes](CHANGELOG.md#250--2026-08-02)) |
| `just db-backfill-docker [--dry-run]` | The same, through the Compose one-shot — for hosts with Docker and no Python toolchain |
| `just db-rejects [count]` | List play_history rows Postgres refused (expected: nothing) |
| `just db-backup` | Dump the play-history database to `backups/` |
| `just db-restore <file> [db]` | Restore a dump into a scratch DB (or a named one) |
| `just outbox [idle_ms]` | Outbox health: depth, in flight, stranded entries, and lost plays |
| `just bot-settings [reset <application_id>]` | List the stored bot-wide overrides, one hash per bot application; `reset` deletes one bot's, and the bot drops them at its next restart |

These resolve `POSTGRES_URL` from the environment first, then `.env`, and finally by
building a host DSN from `POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB`/
`POSTGRES_HOST_PORT` — Compose builds the bot's URL internally, so it never appears in
`.env`. They therefore work the same against the bundled Compose Postgres and an
external one. A value already exported in your shell wins over `.env`, so
`POSTGRES_URL=…staging just db-migrate` targets staging.

**Deploy**

| Recipe | Does |
|---|---|
| `just deploy` | Pull the current branch, build the image, and (re)deploy the containers — all three steps, no test gate. Covers a first run (no image, no containers) as well as a refresh |
| `just up [sha]` | Deploy an already-built image — HEAD's by default, or the given SHA. With `HISTORY_ARCHIVE_ENABLED=true` it also deploys Postgres and applies pending migrations first, aborting the deploy if they fail |
| `just down` | Stop the compose stack (volumes are kept) |
| `just restart` | Restart the running bot in place — does **not** pick up a new image |
| `just logs [args]` | Follow the bot's logs (`just logs --tail 50`) |
| `just ps` | Show compose service status |
| `just compose <args>` | Any `docker compose` command, with the `archive` profile derived from the flag |

`just deploy` needs no prior `just build`: it fast-forwards to `origin/<branch>`
(best-effort — offline or diverged falls through to the current tree), builds, and
deploys exactly the SHA it built. It builds the full image only, not the `-slim`
pair, and it has no test gate — the gated form is `./build_docker.sh`. On a host
without `just`, `./scripts/deploy.sh` is the same code path.

`just up` never builds. If no image exists for the current commit it fails rather
than letting Compose build one and label it with that SHA — see
[Rolling back](#rolling-back).

Shell completions ship in the binary: `just --completions zsh` (or `bash`/`fish`).

**Typical flows**

```bash
# Inner loop while writing code
just fmt && just check

# Gate, build and deploy in one step
./build_docker.sh

# Pull, build and deploy in one step — no gate
just deploy

# The same steps individually
just check && just build && just up

# Inspect a running deployment, then roll back
just logs
just up <last-good-sha>
```

## Docker

The Compose stack runs the bot plus its supporting services:

| Service | Purpose |
|---|---|
| `discord-music-bot` | The bot itself (host networking) |
| `redis` | Redis 7 with AOF persistence — queue/state/cache storage |
| `postgres` | Postgres 18 — the durable play-history archive. **Opt-in**: on the `archive` profile, which the deploy tooling activates when `HISTORY_ARCHIVE_ENABLED=true` |
| `db-migrate` | One-shot schema migration for the archive — same `archive` profile. Every deploy runs it before recreating the bot, and `docker compose up` runs it too; re-running applies nothing |
| `db-backfill` | One-shot copy of pre-archive Redis history into Postgres, run by hand ([procedure](#backfilling-history-that-predates-the-archive)). On the `ops` profile, **not** `archive`, so it is never started by `up` — only by `just db-backfill-docker` |
| `bgutil-pot-provider` | Mints YouTube Proof-of-Origin tokens so yt-dlp's fallback client works; optional — the bot degrades gracefully without it |
| `otel-lgtm` | Grafana LGTM observability stack — UI at [localhost:3014](http://localhost:3014) (admin/admin). **Opt-in**: on the `observability` profile, which the deploy tooling activates when `OBSERVABILITY_ENABLED=true` ([details](#observability-opt-in)) |
| `otelcol-metrics` | Per-container CPU/memory/network metrics into `otel-lgtm`'s Prometheus. **Opt-in** on the `metrics` profile, because it mounts the Docker socket; needs `OBSERVABILITY_ENABLED=true` too, and the deploy refuses `metrics` without it |

```bash
# Full pipeline: test gate → build image → deploy
./build_docker.sh

# Or the individual steps
just check            # lint + type-check + tests (the gate)
just build            # build the runtime image, no gate
./deploy_docker.sh    # deploy the image already built for HEAD

# Just the essentials (bot + Redis, no PO-token sidecar)
docker compose up -d discord-music-bot redis
```

**Observability (opt-in)**
<a id="observability-opt-in"></a>

A default deployment exports no telemetry and runs no Grafana: the bot writes
structured JSON logs to stdout (`just logs`), and that is all. To get traces, logs
and dashboards in Grafana, set one line in `.env`

```env
OBSERVABILITY_ENABLED=true
```

then `just up` (or `./build_docker.sh`, or `./deploy_docker.sh`). The deploy tooling
derives Compose's `observability` profile from the flag and starts `grafana/otel-lgtm`
(a ~1 GB pull the first time; Grafana at [localhost:3014](http://localhost:3014),
admin/admin), and the bot exports traces and logs to it. Like the archive, a raw
`docker compose up` never reads the flag; `just compose up -d` does. To turn it off
again: `just down` first (it always stops every profile), then set the flag to `false`,
then `just up`. `just up` warns when it finds `discord-otel-lgtm` still running with
the flag off. To send telemetry to a collector you already run instead, set
`OTEL_EXPORTER_OTLP_ENDPOINT` in `.env` as well.

`build_docker.sh` composes those three steps rather than reimplementing them. Its
gate is `just check`, so there is one definition of "will CI pass".
`build_common.sh` is a sourced library, not a runnable script; running it directly
exits 64.

Compose reads credentials from the same `.env` file and uses host networking. A named
volume persists yt-dlp's disk cache across container restarts so the first song after
a restart stays fast.

**Rolling back**
<a id="rolling-back"></a>

Deploys are separate from builds, so a rollback never requires a rebuild:

```bash
just up <git-sha>              # any SHA whose image is still in the local store
docker images discord-music-bot --format '{{.Tag}}\t{{.CreatedSince}}'
```

The script refuses to deploy a tag it cannot find locally rather than letting
Compose build one from your working tree and label it with that SHA.

A rollback re-runs the *older* image's migrations, which is a no-op: every version it
knows about is already applied, and a database ahead of that image is accepted with a
note rather than refused. Rolling back the code does not roll back the schema — nothing
here drops columns, which is what makes an older build safe against a newer database.

A tag identifies exactly what was built. Building from anything other than a clean
checkout produces `<git-sha>-dirty.<digest>`, so a tag never identifies a commit it
was not built from. A clean tree produces the bare SHA, which is what you roll back
to.

Untracked files also count as unclean: they are not in the commit, but `COPY src/`
adds them to the image. The digest is a hash of the tree that was built, so two
different sets of local edits never share a tag. Rebuilding after an edit produces
a new tag, which is how `just up` detects there is a new image to deploy.

`just restart` is not a deploy — it restarts the existing container with the image
it already has. To run a newly built image, use `just up` (or `./deploy_docker.sh`).

## Configuration

All configuration is via environment variables (a `.env` file is loaded by Docker
Compose; for local runs, export them or use your shell's dotenv tooling). The bot's
operator can also change some of them at runtime with `-settings bot`, within a narrower
range; a value set that way is stored in Redis and wins over the variable until it is
reset. A variable you set outside that range still applies, and `-settings bot` marks it
`outside chat range`. Server settings (`-settings`) live in Redis too.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DISCORD_TOKEN` | ✅ | — | Discord bot token |
| `SPOTIFY_CLIENT_ID` | | — | Spotify app client ID (Client Credentials flow). Enables Spotify links; omit both Spotify vars to run without Spotify support |
| `SPOTIFY_CLIENT_SECRET` | | — | Spotify app client secret. Required alongside `SPOTIFY_CLIENT_ID` to enable Spotify links |
| `REDIS_URL` | | `redis://localhost:6379` | Redis connection URL |
| `HISTORY_ARCHIVE_ENABLED` | | `false` | **The consent switch for long-term storage.** `true` turns on the Postgres archive: every play (guild id, user id, title, timestamp) is recorded permanently. Unset or `false` — the default — nothing is written to long-term storage and no Postgres is required. Strictly parsed (`true/1/yes` or `false/0/no`, case-insensitive); anything else refuses startup rather than silently picking a side — and refuses the deploy too, for the same value. It is also the **only** switch: the deploy tooling derives Compose's `archive` profile from it, so nothing else needs setting. See [Operating the play-history archive](#operating-the-play-history-archive) |
| `COMPOSE_PROFILES` | | derived | Read by Docker Compose itself, never by the bot. `build_common.sh` sets it on every deploy path, adding or removing `archive` (from the flag above) and `observability` (from `OBSERVABILITY_ENABLED`) and preserving any other profile you set, such as `metrics`. Set it by hand only to drive `docker compose` directly |
| `POSTGRES_URL` | when the archive is enabled | built by Compose from the three vars below | Play-history archive connection URL. With `HISTORY_ARCHIVE_ENABLED=true` the bot refuses to start without it, rather than quietly buffering history into an outbox nothing drains; with the archive disabled it is ignored (an INFO line says so — the flag, never URL presence, is what enables archiving). To point at a Postgres you already run, set this in `.env`; Compose falls back to the parts-built DSN only when it is unset, so no tracked file needs editing |
| `POSTGRES_PASSWORD` | — | `password` | Password for the bundled Postgres service. The default exists so a first `docker compose up` needs no setup; while it is in use the bot logs an ERROR at startup and renders a warning embed on every `-ping`. Replace it with `./setup_env.sh` (a fresh 128-bit value, independent of every other secret). **Changing it later needs three, in order** — Postgres reads this only when initializing an empty data directory, so an existing volume keeps its old password: (1) `ALTER USER <user> PASSWORD '<new>'`, (2) edit `.env`, (3) `docker compose up -d`. Doing (2) first silences the warning while the server still accepts the old password. To start clean instead, drop only the database volume (`docker compose down && docker volume rm discord-music-bot_postgres-data`) — not `down -v`, which also removes the Redis volume holding un-drained plays |
| `POSTGRES_USER` | | `musicbot` | Role owning the bundled Postgres service's database |
| `POSTGRES_DB` | | `musicbot` | Database name on the bundled Postgres service |
| `POSTGRES_HOST_PORT` | | `5432` | Host port the bundled Postgres publishes on (loopback only). Change it when something else already owns 5432 — the bot runs on host networking and connects through this port |
| `POSTGRES_MIGRATE_URL` | | falls back to `POSTGRES_URL` | DSN used by `just db-migrate`, so the migrating role can be one with DDL rights while the bot's role has only `SELECT`/`INSERT` |
| `POSTGRES_STATEMENT_CACHE` | | `100` | asyncpg prepared-statement cache size per connection. **Set to `0` behind PgBouncer in transaction-pooling mode** — prepared statements are per-connection state, and transaction pooling hands each transaction a different backend |
| `HISTORY_OUTBOX_MAX` | | `0` (unbounded) | Opt-in ceiling on the un-archived history outbox — meaningful only while the archive is enabled (disabled, the outbox is never written). `0` keeps the durability contract: entries leave only once Postgres has them. A non-zero value drops the oldest entries above the cap — data loss, logged at ERROR — for operators who would rather bound Redis memory. A drop here is unrecoverable: the Redis history list is capped at 50 entries per guild, so anything older that the cap discards existed only in the outbox. See [Operating the play-history archive](#operating-the-play-history-archive) |
| `ENVIRONMENT` | | `development`; inferred from the git branch (`main` → `production`) when unset and a repo is present | Environment name reported in logs/telemetry |
| `POT_PROVIDER_URL` | | `http://127.0.0.1:4416` | bgutil PO-token sidecar base URL |
| `HOSTGUARD_ALLOW_HOSTS` | | *(empty)* | Comma-separated `http(s)://host[:port]` URLs the bot may play from although they are on your own network. Empty, a link leading to a private or local address is refused. Each entry allows that host on that port only |
| `YTDLP_POOL_WORKERS` | | `4` | Worker processes in the yt-dlp extraction pool. Each holds a full CPython + yt-dlp import (~80–120 MB RSS), so the default is deliberately conservative — raise it if multi-guild extraction bursts become the bottleneck. Floored at 1 |
| `PLAY_INFLIGHT_MAX` | | `16` | Per-server ceiling on `-play` requests admitted at once; past it a request is declined. One admitted request is one coroutine, one open span and one typing keepalive, so this bounds memory — pool time is `PLAY_RESOLVE_CONCURRENCY` below. Floored at 1 |
| `PLAY_RESOLVE_CONCURRENCY` | | `2` | How many of a server's admitted requests may hold a yt-dlp worker at once. The pool above is process-wide and FIFO, so admission alone bounds nothing on it: sixteen pasted links is sixteen jobs against four workers, and what queues behind them includes the extractions other servers' playback loops make between songs. Half the default pool, so no one server can hold all of it; requests wait here rather than being refused, for as long as `PLAY_RESOLVE_WAIT_SECS` allows. Raise it with `YTDLP_POOL_WORKERS`. Floored at 1 |
| `PLAY_RESOLVE_WAIT_SECS` | | `120.0` | How long a request waits for one of those slots before giving up. Bounds the WAIT alone, never the lookup holding the slot — a 5,547-track playlist legitimately runs 99s, and cutting that off would fail the request it is serving. Waiting is the half that produces nothing, so leaving it unbounded is what makes a busy bot look like a stopped one. Generous on purpose: every second of it can be another member's legitimate lookup, and expiring early is a refusal nobody needed. A request that expires is declined having looked up and queued nothing, so trying again cannot double-queue the song. Floored at 1.0 |
| `PLAY_SLOW_NOTICE_SECS` | | `6.0` | How long a single-track `-play` takes before the bot says it is still looking the song up; a playlist shows the live progress card instead. One notice per channel at a time, and the message is taken back as soon as the song is queued. Comfortably above the 1–4s a warm lookup takes, so it marks the unusual rather than commenting on every `-play`. Floored at 0.5. A server can set its own with `-settings slow-notice` (4–60s), or turn the notice off |
| `STREAM_PROBE_TIMEOUT_SECS` | | `2.0` | Cap on the pre-playback probe that checks a stream URL is still live. Deliberately short: a single resolve can pay it twice, and firing early is cheap because an unconfirmed URL still plays — it just is not cached. Raise it only if `stream URL probe did not complete` warnings correlate with songs that then play fine. Floored at 0.1 |
| `LOUDNESS_SCAN_TIMEOUT_SECS` | | `8.0` | How long a play in a server running `-settings loudness normalize` waits for its song to be measured, when it has not been in the last 30 days. YouTube songs normally skip it — their loudness arrives with the extraction — and a song queued behind another is measured while it waits its turn, so it is paid mostly by the first song of a session from another source. Every second of it is silence before that play. Past it the song plays at its own level under the peak ceiling alone, and the measurement finishes in the background for its next play. A song longer than 20 minutes is measured from its first twenty. Only that mode scans, and livestreams never do. Floored at 1.0; `-settings bot loudness-scan-timeout` moves it within 2–20s |
| `NOW_PLAYING_UPDATE_INTERVAL_SECS` | | `3.0` | Progress-bar edit interval for the Now Playing card. Floored at 1.0: every edit counts against the channel's rate limit, which the bot's other messages share. A server can make its own bar slower with `-settings np-refresh`, never faster |
| `HEARTBEAT_INTERVAL_SECS` | | `3.0` | How often a playing guild records its playback position, which bounds how much audio a crash replays — recovery resumes at the last heartbeat. Floored at 0.5s: each tick is a Redis write per playing guild, not a local timer |
| `QUEUE_PROGRESS_DELAY_SECS` | | `2.5` | How long a playlist enqueue resolves before the live progress card appears. Above the ~2.0s a ten-track collection takes end to end, so the common case still sees exactly what it saw before. One card per channel. Floored at 0.05. A server can set its own with `-settings queue-progress-delay` (2–60s) |
| `QUEUE_PROGRESS_TICK_SECS` | | `5.0` | How often that card is re-rendered. Higher than the dashboards' 1.0s because it shares a channel with the Now Playing bar's 3.0s edits, and Discord allows ~5 edits per 5s per channel. The card only edits when the render actually changes: a card with a bar costs at most ten edits for a whole enqueue, while one with no total (a YouTube Mix) edits every 5s. Floored at 2.0 |
| `QUEUE_PROGRESS_MAX_SECS` | | `300.0` | How long the card keeps editing before it settles on "still working" and stops. Not a timeout: the enqueue carries on, and the card is still deleted when it lands. `PLAY_RESOLVE_WAIT_SECS` bounds the wait for a slot, this bounds the editing. Must be at least `QUEUE_PROGRESS_DELAY_SECS` + `QUEUE_PROGRESS_TICK_SECS` (7.5 by default); below that the bot refuses to start. Whatever this says, the ceiling is never below the card's delay plus two ticks, counted from the start of the request |
| `PING_TICK_SECS` | | `1.0` | `-ping` health dashboard: how often the embed is re-edited as probes return |
| `PING_DEADLINE_SECS` | | `3.0` | `-ping` health dashboard: how long a probe may run before the row is marked failed |
| `DEBUG_MODE` | | `false` | Debug mode adds a footer carrying the trace id, elapsed time and live runtime metrics to every embed the bot sends in that server — including the Now Playing card, which refreshes its numbers on every progress tick. Note what that publishes: the runtime figures describe the whole bot process, and the Now Playing card shows them to anyone who can read the channel for as long as music plays. Observation-only, it never changes how the bot plays, queues or stores anything. This is the default **for servers that have never chosen**: a server's `-settings debug on`/`off` (or `-debug --enable`/`--disable`, the same choice) persists to Redis and wins over this value from then on, across restarts, until `-settings debug reset`. So changing it moves every server that never ran the command and none that did — a server that opted out stays out when you turn this on. The operator's `-settings bot debug-default on`/`off` replaces this default until the bot restarts; it is never stored. Strictly parsed like `HISTORY_ARCHIVE_ENABLED`; a typo refuses startup rather than silently reading as off |
| `BOT_SETTINGS_OVERRIDES` | | `apply` | Set `ignore` to run the bot on its environment and code values, ignoring the bot-wide overrides stored in Redis, and to stop them being changed from chat. The stored values stay: remove the variable and restart to use them again. Anything but `apply` or `ignore` refuses startup. `just bot-settings reset <application_id>` deletes them instead |
| `DEBUG_PROMETHEUS_URL` | | — (Compose sets `http://localhost:9090`) | Where `-debug` reads the Postgres container's CPU/memory from — the bot cannot see another container's cgroup, and Postgres reports no OS metrics over SQL. The series come from the `otelcol-metrics` sidecar, which is **opt-in via the `metrics` Compose profile** because it mounts the Docker socket, and the Prometheus this URL points at is `otel-lgtm`'s, deployed by `OBSERVABILITY_ENABLED=true` (which `metrics` requires). Without them that one row reads `n/a (no metrics source)` even though this URL is set. Unset, the same row and nothing else changes |
| `PROMETHEUS_HOST_PORT` | | `9090` | Host port the metrics stack's Prometheus publishes on (loopback only). Read by Compose, never by the bot; `DEBUG_PROMETHEUS_URL`'s default follows it. Change it when something on this machine already owns 9090 — a collision fails the whole `docker compose up`, not just the metrics row |
| `DEBUG_TICK_SECS` | | `1.0` | `-debug` snapshot: a ceiling on how long the card can be stale, not a polling interval — the loop wakes as soon as a block is ready |
| `DEBUG_DEADLINE_SECS` | | `8.0` | `-debug` snapshot: how long a block may collect before it renders `timed out`. Longer than `-ping`'s because each block does strictly more work (a Postgres stats query, a Prometheus round trip) and a straggler is not retried |
| `ANALYTICS_RENDER_DEADLINE_SECS` | | `20.0` | `-analytics`: how long to wait for the chart before sending the card without one. Sized for the COLD path, which dominates. Expiry is **silent** — the card still sends, just without its chart — so raise this rather than lower it if charts go missing |
| `LIVENESS_FILE` | | — (`/tmp/bot-alive` in the image) | Path a loop-resident task touches every `LIVENESS_INTERVAL_SECS`, read by the container `HEALTHCHECK`. A stale mtime (>90s) means the event loop wedged while the process stayed up — something `restart: always` cannot see, because it only observes the process exiting. It **reports**; Compose takes no action on an unhealthy container. Not a dependency probe: a Redis blip must not mark the bot dead. Unset outside Docker, where the task never starts |
| `LIVENESS_INTERVAL_SECS` | | `15.0` | How often that file is touched. Must stay well under the healthcheck's 90s staleness window, so it is accepted between 1 and 60 |
| `GUILD_READY_TIMEOUT_SECS` | | `0.5` | How long the bot waits for another server to arrive before it considers itself ready. The library ends that wait only by letting it expire, so the whole value is spent on every start whatever your server count, and crash recovery cannot begin until it does — which is why this is well under the library’s own 2.0. A server that arrives late is still picked up, so it is a dial rather than a threshold: raise it if a server is ever missing at startup. Accepted between 0.1 and 10 |
| `OBSERVABILITY_ENABLED` | | `false` | **The switch for telemetry export.** `true` makes the bot export OpenTelemetry traces and logs, and makes the deploy tooling start the bundled Grafana stack (`otel-lgtm`) through Compose's `observability` profile. Unset or `false` — the default — the bot exports nothing (stdout logs are unaffected) and no observability container runs. Strictly parsed like `HISTORY_ARCHIVE_ENABLED`; anything else refuses startup and the deploy. See [Observability](#observability-opt-in) |
| `OTEL_SERVICE_NAME` | | `discord-music-bot` | OpenTelemetry service name |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | | `http://localhost:4317` | OTLP gRPC endpoint for traces |
| `OTEL_SDK_DISABLED` | | `false` | Set `true` to turn export off even while `OBSERVABILITY_ENABLED=true` |

## Upgrading

Release notes live in **[CHANGELOG.md](CHANGELOG.md)** — what changed, what a deployment
has to do about it, and whether it rolls back. Newest first.

One of them is not optional: **[2.5.0](CHANGELOG.md#250--2026-08-02)** describes a
one-shot history backfill that must run BEFORE that build is deployed, and the window
closes silently. It applies whether or not you turn the archive on.


## Operating the play-history archive

The archive is **off by default**. Everything in this section applies to a deployment that
has opted in — with one exception: the 50-entry cap described in
[the 2.5.0 notes](CHANGELOG.md#250--2026-08-02) applies in **both** modes, and the
backfill runbook below is the only tool that preserves data against it.

### Enabling the archive

One line in `.env`:

```env
HISTORY_ARCHIVE_ENABLED=true
```

then `just up` (or `./build_docker.sh`, or `./deploy_docker.sh`). Postgres and the
`db-migrate` one-shot come up, the bot creates its outbox consumer group at the
next start, and every play from then on is archived. Plays from before enabling
were never collected — that was the point of the default — but the newest ≤50 per
guild still sit in the Redis display lists, and the
[backfill](#backfilling-history-that-predates-the-archive) can move exactly that
window into the new archive.

**It has to be one of those commands, not a bare `docker compose up`.** Compose
activates a profile only from `COMPOSE_PROFILES` or `--profile` and never reads
this flag, so the deploy scripts translate one into the other
(`resolve_archive_profile` in `build_common.sh`). A raw `docker compose up`
deploys the default stack with no Postgres behind an archive-enabled bot. If you
want to drive Compose directly, name the services
(`docker compose up -d postgres db-migrate`) or export `COMPOSE_PROFILES=archive`
yourself — both still work, and `just compose <args>` does the derivation for
arbitrary compose commands.

### Disabling — and erasing

Order matters, because `docker compose down` only removes services in the active
model:

```bash
just down                                   # FIRST — always passes --profile archive
# then set HISTORY_ARCHIVE_ENABLED=false in .env
just up
```

Doing it in the other order leaves Postgres running: deactivating a profile never
stops what it already started, and a `down` without the profile cannot see it.
`just up` warns when it finds that container with the archive disabled.
On the next start the bot logs a warning if the outbox still holds plays that
were buffered but never archived — they will not drain while the archive is off.
Re-enable to drain them, or discard them with `DEL history:outbox` (inspect
first: `just outbox`).

**Disabling stops collection; it does not erase.** Already-archived rows stay in
the `postgres-data` volume until you remove it:

```bash
docker volume rm discord-music-bot_postgres-data   # the erasure step
```

**There is a second copy, and it is not in Postgres.** Every deployment — including
one that never enabled the archive — keeps the newest 50 plays per guild in
`guild:{id}:history`, holding requester id, title and timestamp. That list is
deliberately `PERSIST`ed: it has no TTL, ever, because it is the only thing serving
`-history` and length is what bounds it. So it survives the volume removal above, and
a request to erase a user's data is not satisfied by that command alone:

```bash
# with the bot stopped, so nothing rewrites the keys mid-delete
docker compose stop discord-music-bot
docker compose exec redis sh -c \
    "redis-cli --scan --pattern 'guild:*:history' | xargs -r redis-cli del"
docker compose up -d
```

Erasing one user rather than everything means editing the lists rather than deleting
them — there is no tooling for that, and the 50-entry cap means an active guild ages a
given play out on its own within 50 further plays.

### The write path

While enabled, play history is written twice on every song end, in one Redis
pipeline: to the guild's display list, and to a global **outbox** the background
drainer moves into Postgres. The playback loop never waits on Postgres — an
unreachable database just means the outbox grows and drains later.

Reads go the other way. `-history` is served from the Redis list alone: it is capped at
50 entries per guild, which is exactly the command's own `--limit` ceiling, and it is
written synchronously at song end, so it always holds every play the command can be
asked for — including plays the drainer has not archived yet. Postgres is the permanent
record behind it, queried by the commands built on that record rather than by `-history`.

The outbox is a Redis **stream** with a consumer group, not a list. That is what makes
running two bot processes against one Redis safe: the server hands each drainer a
disjoint set of entries, and each settles only the IDs it actually archived. Overlap
costs duplicated work, which the archive's unique index collapses; it cannot destroy a
play that was never inserted.

### Schema

**Every deploy applies pending migrations before the new bot starts**, so a `git pull`
that brings schema changes needs no extra step — `just up`, `./deploy_docker.sh` and
`./build_docker.sh` all run them and abort the deploy if they fail, leaving the running
bot untouched. Out-of-band runs (an external database, or applying a migration without
deploying) go through the recipe:

```bash
just db-migrate            # apply pending migrations (idempotent, concurrency-safe)
```

Migrations live in `migrations/NNNN_name.sql`; the bot never runs DDL. Each version is
recorded in `schema_migrations` inside the same transaction as its own DDL, under an
advisory lock, so re-running applies nothing and two runners racing is fine — that is
what makes it safe on every deploy. On its first connection the bot reads that table and
refuses to serve a database older than the version it was built for, naming this command.
A *newer* database is accepted with a warning by both the bot and the migration runner —
migrations are additive, so rolling the bot back must not become an outage.

### Backfilling history that predates the archive

The archive only records songs played *after* it was deployed. Everything already on the
`guild:{id}:history` lists needs moving across once:

```bash
just db-backfill --dry-run   # count what would move, write nothing
just db-backfill             # do it

# Docker-only host (no local venv). Build FIRST — see below:
just build
just db-backfill-docker --dry-run
just db-backfill-docker

# Without `just`, activate the archive profile explicitly — db-backfill depends
# on postgres, which is undefined without it:
COMPOSE_PROFILES=archive docker compose run --rm db-backfill --dry-run
```

**The Docker path needs `just build` first, and the order is build → backfill → deploy.**
`docker compose run` uses a locally-present tag and will not rebuild a stale one, but
`db-backfill` is pinned to `discord-music-bot:${GIT_SHA:-latest}` — the tag your *running*
deployment already has. On a host that has not built this commit yet, that image predates
the backfill and the run ends at:

```
/app/.venv/bin/python: No module named src.backfill_history
```

It fails loudly rather than silently, but the obvious reaction ("deploy the new image
first, then backfill") is the unrecoverable direction. `just build` builds and tags
without deploying anything, which is why it is a separate step from `./build_docker.sh`.

Rehearse with `--dry-run` first: it checks the database is reachable and migrated, then
walks the same keys and reports the same counts without writing.

**Safe to re-run and safe to interrupt.** Every insert is idempotent, so a run that dies
part-way is resumed by running it again — there is no "figure out where it stopped" step.
It exits non-zero and prints `INCOMPLETE` if any guild failed, so **re-run until it
reports zero failures**.

**Order matters, and one direction is unrecoverable.** This must complete *before* this
build is deployed. It caps each guild's Redis history list at 50 entries,
trimming it at that guild's next song end — exactly the entries this command exists to
move, with Postgres as the only other copy.

Nothing can detect that you got the order wrong. A list sitting at 50 entries is what a
trimmed guild and a healthy migrated guild both look like, so `db-backfill` prints the
ordering notice on every run, including successful ones, and its counts are meaningful
only when the run preceded the deploy. Verify with the reported guild count and a
`SELECT count(*) FROM play_history` before you deploy.

#### After the deploy

The trim is **lazy**: a guild's list is capped at that guild's *next song end*, not at
startup. Dormant guilds — often the ones holding the most history — keep their full lists
until they play again, or until you `DEL` those keys by hand once the backfill has them.

`docker stats` will not move when they are reclaimed. The saving shows up in Redis'
`used_memory` (measured: 262 MB → 1.6 MB for a 500k-entry list), which is what `maxmemory`
and eviction actually gate on. But jemalloc does not return the pages to the OS: RSS stays
flat and `mem_fragmentation_ratio` climbs (1.27 → 1.49 over three cycles in testing). Check
`redis-cli info memory | grep used_memory:`, not the container's RSS. Add `--activedefrag
yes` to the redis command in `docker-compose.yml` if you want the pages back, at some CPU
cost.

### Backlog and sizing

The outbox is deliberately **not** evictable (Redis runs `volatile-lru`, and the
outbox key carries no TTL): an entry in it is a play that is not durable yet. Normally
it is empty within seconds. It only grows while Postgres is unreachable, at a measured
**≈ 487 B per entry** — `MEMORY USAGE ... SAMPLES 0` against the bundled
`redis:7-alpine` (7.4.9) at 100 000 entries, for a 420-byte wire payload with a full
title, a YouTube URL, a thumbnail URL and snowflake ids:

| Backlog | Redis memory |
|---|---|
| 10 000 entries | ≈ 5 MB |
| 100 000 entries | ≈ 49 MB |
| 1 000 000 entries | ≈ 487 MB |

Measure on the server you actually run. These figures were previously quoted as
≈ 410 B/entry, which was correct — for Redis 8, where the same payload costs 424 B. The
stream encoding is ~12% heavier on the 7.x line the bundled image tracks (433 B/entry as
a plain list there), so a horizon derived from the wrong major is optimistic by about a
fifth.

**The bundled Compose Redis runs `--maxmemory 256mb`**, which is ≈ 525 000 outbox
entries on its own, and that budget is shared with every guild's state, queue mirror and
the `ytdl:*`/`spotify:*` caches — so the practical ceiling is a few hundred thousand,
not a million. Past it, Redis has nothing evictable left (the outbox carries no TTL by
design) and starts refusing
**every** write in the process, not just history's. Either raise `maxmemory` for the
backlog you want to survive, or set `HISTORY_OUTBOX_MAX` and accept the loss. A backlog
past 10 000 escalates the drainer's
retry log from WARNING to ERROR; each drain cycle is also an OTEL span
(`history.drain`) carrying batch size, so with [observability](#observability-opt-in)
on, drain latency and throughput are visible in Grafana. If you would rather bound the memory than keep every play, set
`HISTORY_OUTBOX_MAX` — the drainer then drops the oldest entries above the cap and
logs each drop at ERROR.

Entries Postgres will never accept (the drainer isolates them one at a time rather
than letting one bad row block the batch) are parked, never deleted:

```bash
just db-rejects            # list rows Postgres refused; expected to print nothing
```

Each row is page-worthy: `HistoryEntry` clamps every field into the column domain at
construction, so a refusal means that validator regressed or the build is talking to a
schema it was not written for. Counts are exact — the insert dedups on
`(guild_id, error_type, digest of payload)`, so three rows means three distinct
failures, not one seen three times.

### Inspecting or resetting the outbox

```bash
just outbox              # depth, in flight, stranded entries, and lost plays
just outbox 5000         # same, with a tighter idle threshold for "stranded"
```

That is the one to reach for. It answers the four states `XLEN` alone cannot tell
apart — undelivered, in flight, acked-but-undeleted, and **tombstoned** — and the last
of those is a set of plays that reached no table at all, visible nowhere else. It also
names the two failure modes with remedies: a `WRONGTYPE` left by a pre-R1 build, and a
missing consumer group.

By hand, if you are on a host without the checkout:

```bash
redis-cli XLEN history:outbox                        # entries not yet in Postgres
redis-cli XPENDING history:outbox drainers           # of those, how many are in flight
redis-cli XINFO GROUPS history:outbox                # consumers, last-delivered id
```

`XLEN` is the backlog gauge. Prefer it to `XINFO GROUPS`' `lag`, which Redis returns as
nil whenever a deletion leaves a gap it cannot reconcile — including after a manual
`XDEL` — so it can go blank exactly when you are looking at it.

**Resetting it destroys plays, and there is one safe way to do it:**

```bash
docker compose stop discord-music-bot
redis-cli DEL history:outbox
docker compose start discord-music-bot
```

Stop the bot first. `DEL` removes the consumer group along with the key, and the next
`XADD` recreates the key *without* one — every read then fails `NOGROUP`. The drainer
heals that on its next tick, so doing it live is recoverable rather than fatal, but the
window costs whatever the drainer was mid-batch on. Never `DEL` this key to "clear a
backlog": every entry in it is a play that is not in Postgres yet.

### Growth and retention

Nothing prunes `play_history` — keeping every play is the point of the tier. Measured on
`postgres:18`, 1 000 000 rows is **≈ 373 MB of table plus ≈ 146 MB of indexes**, so a
busy server accumulates on the order of a gigabyte per few million plays. There is no
action to take at current scale; the thresholds worth revisiting are **10 M rows or
5 GB**, at which point monthly range partitions on `played_at`, or swapping the b-tree
for BRIN, are the obvious next steps. Migration `0002` added an `inserted_at` column
that a future retention job can key off; nothing reads it today.

### Backups

```bash
just db-backup                              # -> backups/play_history_<timestamp>.dump
just db-restore backups/play_history_...    # -> <db>_restore_check, live untouched
```

`db-restore` targets a **scratch** database by default. Overwriting the live one is
deliberately awkward, because it drops and replaces every row — including every play
since the dump:

```bash
CONFIRM=1 just db-restore backups/play_history_... musicbot
```

A nightly dump gives an **RPO of ≤ 24 h** for archived history. Plays newer than the
last dump survive only in the Redis history list (`guild:{id}:history`) — *not* in the
outbox, which is emptied within seconds of each batch committing. That list holds only the
newest 50 plays per guild, so for anything older the nightly dump is the only copy and the
24 h window is real exposure. Schedule it with
cron or a systemd timer and prune old files:

```cron
0 4 * * *  cd /srv/discord-music-bot && /usr/local/bin/just db-backup && ls -1t backups/*.dump | tail -n +15 | xargs rm -f
```

Two details that bite in cron specifically: it runs with a minimal `PATH`, so `just`
needs its absolute path (`command -v just` to find yours), and `xargs -r` is a GNU
extension — `xargs rm -f` is the portable way to tolerate an empty list.

Test the restore quarterly — an untested backup is a hypothesis. `just db-restore
<file>` already restores into `<db>_restore_check` rather than the live database, so
the drill is just that command followed by `SELECT count(*) FROM play_history` against
that scratch database. WAL archiving / PITR is
out of scope for the bundled Compose stack; on a managed Postgres, use the platform's
own PITR.

### Backfill before deploying this build

Order is load-bearing: **backfill → verify zero failures → deploy**. Deploying first caps
the Redis lists at 50 entries per guild, trimming away exactly the entries the backfill
exists to preserve, and Postgres is the only other copy.

"This build", not "the archive build": the cap ships in **both** modes, so an operator who
stays opted out is on the same clock — they just have no backfill to run. See
[the 2.5.0 notes](CHANGELOG.md#250--2026-08-02) for what to do instead.

The full procedure — dry-run rehearsal, the Docker-only path, and what to check before
deploying — is under
[Backfilling history that predates the archive](#backfilling-history-that-predates-the-archive).
Deliberately not repeated here: two copies of an irreversible runbook is how one of them
ends up missing the step that matters.

## Troubleshooting

### The bot sounds muffled or quiet to one person

The stream every listener receives is the same packets. When one person hears it muffled,
thin or quiet and nobody else does, the cause is on their side:

- **A phone with the microphone live.** iOS and Android switch the app into call
  processing while a mic is open, which narrows the phone's own output. Push-to-talk, or
  muting, restores it.
- **Per-user volume.** Right-click the bot in the voice channel — that slider is theirs
  alone, and it starts wherever they last left it.
- **The output device.** A headset switching between its call and media profiles, or an
  equaliser left on, changes the bot and nothing else in the channel.

Discord's Automatic Gain Control and Noise Suppression are worth ruling out of the
question rather than trying: both process that person's own microphone, so neither can
change how the bot sounds to them.

If *everyone* hears it, it is the stream, and the only two settings that change how a song
sounds are `-settings volume` and `-settings loudness` (whose `off` is the default, and the
only value that sends YouTube's own bitstream through untouched). Which format a song is
playing from is not in chat — it rides the `ytdl.format_id` and `ytdl.opus_passthrough`
attributes on that song's trace.

## Architecture

One `MusicPlayer` per guild orchestrates a playback loop that streams Opus audio to
Discord over UDP via FFmpeg. Every `-play` goes through a three-phase yt-dlp pipeline:

1. **Resolve** — the input is classified (URL / search / playlist / Spotify /
   SoundCloud) and resolved to lightweight metadata, hitting a Redis search cache
   before ever invoking yt-dlp, so queueing is instant.
2. **Prefetch** — immediately after enqueue (and again while each song plays), a
   background task runs the full yt-dlp extraction and caches the stream URL in Redis.
3. **Stream** — when the song reaches the front, the loop usually finds a warm cache
   entry and starts FFmpeg with no extraction call at all.

A guild's queue is **one deque plus a cursor into it**, privately owned by a
`GuildQueue` domain class and mirrored to a Redis list. Everything before the cursor is
claimed by the playback loop but not yet settled; everything after it is pending. That
replaced an `asyncio.Queue` and a parallel deque whose agreement had to be maintained by
hand. Redis also stores the current song and playback position, which is how the bot
survives crashes: on startup it detects interrupted sessions, rejoins voice, and resumes
the queue.

The full reference lives in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

### Project structure

```
src/
├── main.py             # entrypoint: MusicBotApp (AutoShardedBot), MusicContext, Redis pool
├── musicbot.py         # MusicBot cog — command REGISTRATION and one try/except each,
│                       # plus the per-guild player registry. No command bodies
├── commands/           # ONE MODULE PER COMMAND — play.py, queue.py, skip.py, …
│                       # each exposing run(); _common.py holds the shared restore guard
├── musicplayer.py      # per-guild playback loop, prefetch, Now Playing host, ETA
├── play_pipeline.py    # the machinery behind -play/-playnow/-playnext
├── play_placement.py   # -play's flag grammar, its voice gate, and PlayRegistry
├── recovery.py         # rejoin-after-restart, the alone-in-channel watchdog, cold starts
├── guild_queue.py      # GuildQueue — one deque + a cursor, and the Redis mirror
├── guild_history.py    # GuildHistory — play history: capped Redis list + cache
├── guild_state.py      # Redis schema: frozen value objects + field constants
├── redis_client.py     # connection pool, GuildRedisStore, cache helpers
├── history_archive.py  # the opt-in Postgres archive and its outbox drainer
├── db_migrate.py       # SQL migration runner; backfill_history.py is the one-shot import
├── youtube.py          # yt-dlp integration, YTDL audio source, prefetch pipeline
├── ytdlp_pool.py       # the extraction ProcessPoolExecutor's lifecycle
├── sources.py          # input parsing → YTSource / SpotifySource / SoundcloudSource
├── spotify.py          # Spotify Client Credentials API client with Redis caching
├── leaderboard.py      # -leaderboard tunables, cache codec, embed renderer
├── analytics_card.py   # -analytics: the pure half and the IO half
├── analytics_render.py # the six-panel figure; chart_pool.py owns its worker
├── ping.py             # -ping probes and render; dashboard.py drives both live cards
├── debug.py            # -debug snapshot machinery (observation-only by rule)
├── help.py             # custom man-page-style -help command
├── telemetry.py        # OpenTelemetry + structlog setup
├── config.py           # ENVIRONMENT detection, tunables
├── settings.py         # -settings: what chat may change, its ranges and its grammar
├── settings_card.py    # -settings' cards and replies
└── util.py             # logging factory, embed helpers, task helpers

tests/                  # one test_*.py per src/ module, plus:
├── commands/           # mirrors src/commands/ — a command's tests live with its body
├── conftest.py         # shared fixtures and seams
├── helpers.py          # test-only builders
├── mock_spec_cache.py  # memoizes unittest.mock spec introspection
└── test_context.py     # Discord context doubles

migrations/             # NNNN_*.sql, applied in numeric order — the only source of schema
docs/                   # architecture reference + design docs
```

Nearly every module has a matching `tests/test_<name>.py`. The coverage gate
(`fail_under = 80`, project-wide) is enforced by `just test`; the project measures
about 96%, and `db_migrate.py` is the lowest at 60%.

## Development

Every command lives in the justfile — see [Just recipes](#just-recipes) for the
full list. This section covers behavior beyond the recipe list itself.

**`just check` is the contract for CI's lint and test jobs:** if it passes, those
two pass. Those jobs call the same recipes — `just fmt-justfile`, `just pins`,
`just fmt-check`, `just lint`, `just types`, `just test-report` — so there is one
definition of each check and both callers use it. CI invokes them individually rather
than calling `check`, so its jobs fail independently of that ordering.

`just check` does not cover the whole pipeline:

| CI job | Covered locally by |
|---|---|
| Lint & Type Check | `just check` |
| Test Suite | `just check` |
| Postgres Integration | `just ci` (adds `just test-pg`) |
| Redis Integration | `just ci` (adds `just test-redis`) |
| Container Test | `just ci` (adds `just container-test`) |
| Build Image | nothing — it builds the `runtime` stage, which no local recipe exercises |
| Security / pip-audit | nothing — it audits `poetry.lock` against advisories |

A green `just check` is therefore a strong signal, not a guarantee of a green PR: a
dependency that breaks only the runtime image, or a CVE published against a locked
package, turns the PR red with no local warning. `just ci` closes the container and
integration gaps; the other two run only remotely. Green CI on `main` publishes the runtime image to
GHCR.

`just types` passes `--pythonpath` explicitly for the same reason: pyright resolves
imports from the interpreter it is given, and pointing it at a path that `just
install` does not populate produces "green locally, red in CI". Every recipe uses
the same venv — `$VIRTUAL_ENV` when one is active, otherwise `./.venv`, which is
what CI and the Dockerfile use.

**Git hooks**
<a id="git-hooks"></a>

`just hooks` installs two stages, split by how long they take:

| Stage | Runs | Cost |
|---|---|---|
| pre-commit | `ruff check --fix`, `ruff format`, `just --fmt --check`, whitespace/YAML/TOML checks | ~0.1s |
| pre-push | `just check` | ~100s |

The hooks are a convenience, not the gate — CI runs every one of these checks, and
`--no-verify` is available. The formatting hooks **rewrite files**: a commit that
trips one fails and leaves the fixes unstaged, so `git add` them and commit again.
This is intended behavior.

The pre-push hook needs `just` on the `PATH` git provides, which the previous
`make`-based hook did not require: `/usr/bin/make` was always present, and a `just`
that exists only inside your virtualenv is not. A push failing with `just: command
not found` means `just` is not installed system-wide (see
[Requirements](#requirements)).

## License

[GPL-3.0](LICENSE)
