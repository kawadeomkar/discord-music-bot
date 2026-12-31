# Debug snapshot and debug mode

`-debug` posts a live-editing "Debug snapshot" embed. Everyone sees versions and this
server's player, voice and changed settings; the bot's owner also sees build, config,
runtime, Discord, Redis, Postgres and health checks. `-debug --enable` turns on debug mode
for this server: every embed the bot sends here gains a `🐞` footer with the environment,
elapsed ms, shard and the bot process's load. `-debug --disable` turns it off. Toggling
needs Manage Server (or being the bot's owner). The choice is saved in Redis.

## Sub-features

- `debug-snapshot` posts the card at once and edits it as each block lands (8s deadline).
- `debug-owner-blocks` shows the host blocks to the bot owner only; others get a notice.
- `debug-enable` / `debug-disable` store `debug_mode` 1/0 in `guild:<id>:config` and
  confirm with a blue embed.
- `debug-footer` adds the `🐞` line to every later embed, including the Now Playing block.
- `debug-bad-option` answers a wrong option with a red usage or did-you-mean embed.
- `debug-archive` (archive on): the Postgres block shows live SQL rows.

## How to get to it (user POV)

- Type `-debug` or `-dbg`. No voice needed.
- Type `-debug --enable` or `-debug --disable`. `-settings debug on|off|reset` is the same
  switch.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. Voice is not needed.
- The user owns the dev bot application, so the owner blocks render. If the description
  ends with "Host details (configuration, storage, runtime) are shown to the bot owner
  only.", they don't; check only Versions and This server, and note it.
- `$V snap debug-before`. Record `guild:<guild>:config` from `$V state <guild>`.

- **Snapshot.** Type `-debug`. A "Debug snapshot" embed appears at once. Build, Runtime,
  Redis, Postgres and Checks may read "⏳ collecting…"; the same message then edits
  itself. Description: "Debug mode is off for this server (host default)." Fields in order:
  Build, Versions, Config (may split into "Config (cont.)"), Runtime, Discord, Redis,
  Postgres, This server, Checks. Footer: "environment: verify" and nothing else.
- **Verify-run values.**
  - Config: `ENVIRONMENT` verify, `HISTORY_ARCHIVE_ENABLED` false, `OTEL_SDK_DISABLED`
    true, `DEBUG_PROMETHEUS_URL` unset.
  - Postgres: "off (archive disabled)".
  - This server: `debug        off (host default)`, `settings     none changed`.
  - Checks: ⚠️ `eviction` "maxmemory-policy noeviction (must be volatile-lru)" (the
    private redis-server's default), ✅ `persistence` "bgsave ok · aof ok", ✅ `outbox`
    "empty", ✅ `history ttl` "persistent (no expiry)".
- **Bad option.** Once the card stops changing, type `-debug enable`. Red: "Did you mean
  `-debug --enable`? Options take two dashes." Type `-debug foo`. Red: "Unknown option.
  Usage: `-debug`, `-debug --enable`, `-debug --disable`". Redis unchanged.
- **Enable.** Type `-debug --enable`. Blue: "Debug mode is now on for this server. Embeds
  carry a debug footer; …". Footer starts "🐞 verify · <n> ms · shard 0". `$V state
  <guild>`: `guild:<guild>:config` holds `debug_mode 1` and `writer_app_id`. `$V snap
  debug-on`.
- **Footer on a later reply.** Type `-settings debug`. The card reads "Debug footer (…) —
  … Current on (set here) · Default off …". Footer, two lines: "🐞 verify · <n> ms · shard
  0 · cpu <n>% · mem <n>% · lag <n.n> ms" and "tasks <n> · pool 4". No `trace` segment.
- **Snapshot with debug on.** Type `-dbg`. Description: "Debug mode is on for this server
  (saved here)." This server: `debug        on (saved here)`. Footer: "environment:
  verify", then "🐞 shard 0 · cpu <n>% · … · lag <n.n> ms" and "tasks <n> · pool 4".
- **Disable.** Once the card settles, type `-debug --disable`. Blue: "Debug mode is now off
  for this server. …". No footer. `$V state`: `debug_mode 0`.
- **Back to the host default.** `--disable` pins "off", so the config still differs from
  the start. Type `-settings debug reset`. Reply: "Debug footer here is back to the bot's
  default, which is off right now. …". `$V state`: `debug_mode` is gone; `writer_app_id`
  stays. `-debug` reads "(host default)" and "settings     none changed".
- **Archive snapshot** (under `$V up --archive`). Type `-debug`. It settles in ~2–3s.
  Config: `HISTORY_ARCHIVE_ENABLED` true. Postgres shows `cpu`/`mem` "n/a (no metrics
  source)", then SQL rows (`load`, `throughput`, `mem signal`, `storage`, `rows` "~<n>
  plays · 0 rejected", `conns`, `cache`). Checks: `outbox` reads "<n> buffered, draining",
  and `db password` reads "not the default".
- **Proof.** Screenshots: the first snapshot; the `--enable` reply and the `-settings
  debug` card with its 🐞 footer; the `--disable` reply; the archive Postgres block. Keep
  `snap-…-debug-before`, `snap-…-debug-on` and `$V snap debug-after` (after the reset).

## Gotchas

- Verify runs have no trace ids (`OTEL_SDK_DISABLED=true`): no `trace` segment, no
  `trace:` footer.
- Postgres metrics: record what shows, don't work around it. With the archive off the
  block is "off (archive disabled)". With it on, cpu/mem read "n/a (no metrics source)"
  because `DEBUG_PROMETHEUS_URL` is unset; that query names the live `discord-postgres`
  container, never `vmb-pg-<run id>`.
- Config prints `.env`'s `OBSERVABILITY_ENABLED` (vmb doesn't export it) and
  `POSTGRES_URL` "set" even with the archive off (`just run` derives a DSN). Telemetry is
  still off.
- One `-debug` per server at a time, toggles included. A second one while the card is live
  (up to 8s) gets orange "A `debug` request is already running in this server."
- Emoji render as images: assert on "shard 0", "tasks", "pool".
- Only embeds carry the footer; reaction-only acknowledgements have none.
- The Manage Server refusal is not drivable from the owner's account. Report it unverified.
