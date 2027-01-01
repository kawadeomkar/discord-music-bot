---
name: verify-discord-music-bot
description: Drive discord-music-bot the way a Discord user does to prove a change works end to end. Launches an isolated local instance on a DEV bot token with a private Redis, sends real prefix commands (every one, -play to -settings) from the user's Discord account through Claude in Chrome on discord.com, and captures the channel, Redis state and the ffmpeg process as evidence. `vmb up --archive` adds a private Postgres for -leaderboard and -analytics. Use after changing playback, queueing, commands or embeds, or when a branch "owes a smoke test".
---

# Verify discord-music-bot

The bot answers only humans: prefix commands dispatch from discord.py's `on_message`,
which skips bot authors. So the user path is a person's Discord account typing in a
guild channel. Here that is the user's own Chrome, logged into Discord, driven through
the Claude in Chrome tools (`mcp__claude-in-chrome__*`; load the `claude-in-chrome`
skill first). Everything else (the process, Redis, evidence) goes through `vmb`.

```
V=.claude/skills/verify-discord-music-bot/scripts/vmb   # run from the repo root
```

## Last proven live

- **Every command:** 2026-12-31 on the `src/` of 4ebb2516, in one run under
  `vmb up --archive`, with two `vmb restart --crash` resumes.
- **Every step of all 18 recipes in `features/`:** 2026-12-31 at 07b223ad, over four runs,
  the last one under `vmb up --archive`. That includes `vmb restart --crash`
  (`crash-resume.md`, and `history.md` surviving it).

Both were driven from a worktree (`just install`, copy `.env`, and run its own `vmb`: `REPO`
is the checkout holding the script). The few steps one account in a one-voice-channel guild
cannot reach are listed in `features/README.md`, which records which steps each run drove.

## Isolation: one instance, never the live token

- `.env`'s `DISCORD_TOKEN` is the LIVE production bot. A second process on that token
  answers every command twice in every guild. `vmb up` refuses any token for the same
  application and asks Discord who the token is before opening a gateway session.
- One dev token supports one instance: two processes on it double-answer too. `vmb up`
  refuses while a run is active. Never drive an instance this run did not start.
- Redis is a private `redis-server` on a random localhost port with no persistence,
  so verification never touches the live bot's state or the compose volume.
- Docker is not required for a plain `vmb up`: the archive (Postgres) is off and OTel is
  disabled. `vmb up --archive` needs Docker and adds a Postgres container private to the
  run (`vmb-pg-<run id>`), never the compose stack's `discord-postgres`.

## Launch

One-time config, written by the user (it holds a secret; never print it):
`~/.config/verify-discord-music-bot/env`, mode 600:

```
DISCORD_TOKEN=<dev bot token — a separate application from .env's>
VERIFY_BOT_ID=<dev bot user id>
VERIFY_GUILD_ID=<test server id>
VERIFY_TEXT_CHANNEL_ID=<text channel id the commands are typed in>
VERIFY_VOICE_CHANNEL_ID=<voice channel id the user sits in>
```

Ids are snowflakes (Discord: Settings → Advanced → Developer Mode, then right-click →
Copy ID). The dev bot needs the two privileged intents `_build_intents` requests
(Developer Portal → Bot: Message Content and Server Members), plus View Channel,
Send Messages, Embed Links, Attach Files (the `-analytics` chart), Add Reactions and Read
Message History in the text channel, and View Channel, Connect and Speak on the voice
channel. `-settings bot` and `-debug`'s host blocks answer only the bot's operator:
the dev application's owner, or an Admin/Developer of the team that owns it.

```
$V up            # ~5-15s; prints run dir, redis port, bot pid, "Bot: <name> # <id>", READY
$V up --archive  # the same with the history archive on, against a private Postgres
```

What it does: preflight (redis-server, ffmpeg, `.venv`), token checks, starts the
private Redis, then `just run` with `DISCORD_TOKEN`, `REDIS_URL`,
`OTEL_SDK_DISABLED=true`, `HISTORY_ARCHIVE_ENABLED=false`, `ENVIRONMENT=verify` and a
`LIVENESS_FILE` exported (exports beat `.env`; every other `.env` variable still reaches
the bot, `DEBUG_MODE` and the bot-setting knobs included). READY means `on_ready` logged the
expected bot id and the `MusicBot` cog loaded. The first `-play` after launch is slower
(yt-dlp pool warm-up). The instance runs the code that was on disk at launch; restart
it (`down`, `up`) after editing `src/`.

`--archive` first starts `vmb-pg-<run id>` from the image `docker-compose.yml`'s
`postgres` service names, bound to a free 127.0.0.1 port with a random password (so the
bot's default-password ERROR never fires), waits for `pg_isready`, applies `migrations/`
with `src.db_migrate` (log in `evidence/migrate.log`), then exports
`HISTORY_ARCHIVE_ENABLED=true` and `POSTGRES_URL` for the bot. The first use pulls the
image. `vmb restart` keeps the same container, so the archive survives it.

YouTube's PO-token sidecar (`discord-pot-provider`, 127.0.0.1:4416), which yt-dlp needs
for made-for-kids and age-gated videos, runs only while a run is up: the user's standing
rule. `vmb up` starts it when Docker is running and goes on without it otherwise; `vmb
down` stops it, unless the live bot's container (`discord-music-bot`) runs on this machine,
which shares it. Never leave it running between runs. `vmb doctor` prints its state; report
it when an extraction fails.

## Doctor

Run first, and again whenever anything looks off. Read-only.

```
$V doctor    # ok/FAIL per line, then HEALTHY or UNHEALTHY (exit 1)
```

Checks: the bot pid is alive and is `src.main`; the liveness file was touched in the
last 10s (event loop turning); the log shows `VERIFY_BOT_ID` (not the live bot); the
private Redis answers and its port belongs to our redis pid; HEAD and the `src/` diff
match launch. With `--archive`: the container answers `pg_isready`, `schema_migrations`
holds the highest version in `migrations/`, and `matplotlib` imports (the `charts`
extra `-analytics` draws with). Also prints the ERROR-line count. A FAIL on "code unchanged" means the
proof would test old code: `down`, `up`.

## Drive

Open a NEW tab (never reuse one the user is in) at
`https://discord.com/channels/<VERIFY_GUILD_ID>/<VERIFY_TEXT_CHANNEL_ID>`.

- **Send a command.** Click the message box — `div[role="textbox"]` whose
  `aria-label` starts with `Message #` — type the command exactly, press Enter.
  Discord shows no autocomplete for `-`, so the text goes as typed.
- **Read replies.** Messages are `li[id^="chat-messages-<channelId>-"]`; a reply's
  embeds are `article` elements inside it. Read the newest replies with
  `javascript_tool`:
  ```js
  [...document.querySelectorAll('li[id^="chat-messages-"]')].slice(-4).map(li => ({
    id: li.id.split('-').pop(),
    who: (li.querySelector('[id^="message-username-"]')?.innerText ?? '(same author)').split('\n')[0],
    text: li.querySelector('[id^="message-content-"]')?.innerText ?? '',
    embeds: [...li.querySelectorAll('article')].map(a => a.innerText),
    reactions: [...li.querySelectorAll('[aria-label*="reaction"]')].map(e => e.getAttribute('aria-label')),
  }))
  ```
  Keep the key `who`: Claude in Chrome replaces the value of a result key named `author`
  with `[BLOCKED: Sensitive key]`, and any value holding a URL with a query string with
  `[BLOCKED: Cookie/query string data]`: strip query strings before returning
  (`s.replace(/\?\S*/g, '?…')`). A reaction reads as `wave, 1 reaction, press to react`.
  Emoji in embed titles render as images, so `innerText` omits them: assert on the words.
  Wait for the bot's reply by polling this (1s, up to 30s; 120s for playlists), not
  with a fixed sleep. Raise the slice for a reply spread over several messages
  (`-history --limit 50` sends seven). Reading the DOM is observation only; every action is typed.
- **Voice.** `-play` needs the user's account in `VERIFY_VOICE_CHANNEL_ID`. The
  sidebar row is `[data-list-item-id="channels___<VERIFY_VOICE_CHANNEL_ID>"]`; people
  connected to it are listed under that row. If the user is not there, ask them to
  join (desktop app or this tab) rather than clicking through Chrome's microphone
  prompt. The bot appears under the same row once it joins.
- **Every reply is an embed** (golden rule 4): Now Playing replies carry the NP block
  above the response embed. Assert on embed text, never on loose message content.
- Send only to the test channel. Every message is visible to that server's members.

Feature recipes, with exact commands and the end state that proves each:
[`features/README.md`](features/README.md). Drive every entry point the map lists for
the feature you are proving.

## Evidence

All proof goes in the run's evidence directory (`$V where` + `/evidence`, under
`~/.local/state/verify-discord-music-bot/runs/<run-id>/`). It survives `down`.

- **Before and after each action:** `$V snap <label>` writes Redis guild state
  (`guild:<id>:state|now_playing|queue|history|config`), the bot's child processes, an
  `## ffmpeg children: N` line (N > 0 means audio is being encoded; the four
  `multiprocessing` children are the yt-dlp pool) and the last 40 log lines. It reads
  only `guild:<id>:*`: read `bot:<app_id>:config` and `history:outbox` with
  `$V redis`, and archive rows with `$V pg`.
- **The channel:** a screenshot with `save_to_disk: true` showing the typed command
  and the bot's reply; copy the saved file into the evidence dir with a feature-named
  filename. For multi-step journeys record a GIF (`gif_creator`, downloads to
  `~/Downloads`) and move it in.
- **Standards:** exercise the real path (typed commands from the user's account, never
  Redis writes or internal calls); capture the action AND the resulting state; check
  side effects beside the embed (the now_playing hash, the ffmpeg child, the bot under
  the voice channel); a reply that says "Now Playing" with no ffmpeg child is NOT
  playback. `vmb down` copies the full bot log to `evidence/bot.log`.

## Cleanup

If the bot is in voice, type `-stop` first so it leaves the channel. Then:

```
$V down      # SIGINT the bot (graceful close), kill leftovers WE started, stop our redis
```

It stops only processes this run started, including ones a crashed bot orphaned, and never
matches by name alone. An `--archive` run's container goes too, with its data volume,
after its log is copied to `evidence/postgres.log`: only a `vmb-pg-*` container labelled
with this run's id. It
removes the instance dir and keeps `evidence/`. Close the Chrome
tab you opened and leave the user's voice state alone. A bot that fails to start is torn
down by `up` itself, and a run whose bot died is cleaned up by the next `up`.

## Helpers

`scripts/vmb` (executable, bash):

| Command | Does |
|---|---|
| `vmb up` | launch and wait for READY |
| `vmb up --archive` | the same with the archive on, against this run's own Postgres |
| `vmb doctor` | read-only health of the active instance |
| `vmb snap <label> [guild_id]` | write a state + process + log snapshot into evidence |
| `vmb state <guild_id>` | print the guild's Redis keys |
| `vmb redis <args…>` | `redis-cli` against the private instance |
| `vmb pg <sql>` | `psql` in an `--archive` run's container, unaligned output: `$V pg 'select count(*) from play_history'` |
| `vmb logs [n]` | tail the bot's JSON log |
| `vmb where` | path of the active run |
| `vmb restart --crash` | SIGKILL the bot and start it again on the same Redis: what a deploy does (`docker stop`'s SIGTERM reaches no handler, so `close()` never runs). Proves a parked song resumes: `features/crash-resume.md` |
| `vmb restart` | the same through SIGINT, which runs `close()`: its voice teardown ends the song and the loop clears the parked one, so it proves nothing about resume |
| `vmb down` | teardown, keeping evidence; stops the PO-token sidecar and removes this run's Postgres |

Env overrides for the script itself: `VMB_CONF` (config path), `VMB_STATE_ROOT`.
